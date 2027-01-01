"""Railway デプロイ用エントリポイント — AivisSpeech 議論デュオの起動役 (ADR-0004)。

worker サービスのメインプロセス。Daily ルームを REST で作り、`bot.run_live_duo` を回す
(議論ペルソナ・話者・テーマは env で注入済み: deploy/debate.env.example)。聴衆はログに出る
ルーム URL を listen で開く。コスト境界は `bot.LIVE_MAX_S` (env, 既定 300s) が各議論を打ち切る。

起動前に AivisSpeech Engine (`AIVIS_URL`, 別サービス or 同居) の疎通を待つ。未起動でも
bot 側が ElevenLabs にフォールバックするが、本番は AivisSpeech を待ってから始める。

モード:
- 既定: HTTP 制御サーバ。`GET /` で状態、`POST /start` で 1 議論を起動しルーム URL を返す
  (同時実行は 1 本に制限)。コンテナは起動したまま、議論はオンデマンドでのみ走る。
- `RUN_ONCE=1`: 起動時に 1 議論だけ回して exit (Railway cron/job 用)。

依存: bot.py (同ディレクトリ階層), aiohttp (pipecat 依存に含まれる)。
"""

from __future__ import annotations

import asyncio
import html
import json
import os
import time
import urllib.error
import urllib.request

from aiohttp import web
from loguru import logger

import bot

PORT = int(os.getenv("PORT") or "8080")  # Railway は PORT を注入する
ENGINE_WAIT_S = float(os.getenv("ENGINE_WAIT_S") or "120")  # 起動時のエンジン待ち上限

# ブラウザ用 UI。URL を開く → テーマを確認 → 「議論を開始」で POST /start → Daily 埋め込みで聴く。
# 認証トークンは URL の ?key=<DEBATE_TOKEN> から JS が読み、/start に付ける (HTML には焼かない)。
_PAGE = """<!doctype html>
<html lang="ja"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>AI討論 — 技術者 × 倫理学者</title>
<style>
 :root{--ink:#1f1b16;--paper:#f3ede1;--accent:#a6432a;--line:#d8cfbe;--mute:#6b6256;}
 *{box-sizing:border-box;} body{margin:0;background:var(--paper);color:var(--ink);line-height:1.75;
   font-family:system-ui,-apple-system,"Hiragino Kaku Gothic ProN","Noto Sans JP",sans-serif;}
 .wrap{max-width:720px;margin:0 auto;padding:48px 20px 80px;}
 h1{font-family:Georgia,"Yu Mincho",serif;font-weight:700;font-size:1.9rem;margin:0 0 .25em;letter-spacing:.02em;}
 .sub{color:var(--mute);margin:0 0 2em;}
 label{display:block;font-size:.85rem;color:var(--mute);margin:0 0 .4em;}
 input[type=text]{width:100%;padding:.7em .9em;font-size:1rem;border:1px solid var(--line);
   background:#fbf8f1;border-radius:2px;color:var(--ink);}
 button{margin-top:1.4em;padding:.85em 1.9em;font-size:1.05rem;font-weight:600;cursor:pointer;
   background:var(--accent);color:#fff;border:none;border-radius:2px;}
 button:disabled{opacity:.5;cursor:default;}
 .status{margin-top:1.3em;min-height:1.4em;font-size:.95rem;color:var(--mute);}
 .err{color:var(--accent);} .stage{margin-top:1.8em;display:none;}
 .stage iframe{width:100%;height:520px;border:1px solid var(--line);border-radius:4px;background:#000;}
 a{color:var(--accent);}
</style></head><body><div class="wrap">
 <h1>AI討論デモ</h1>
 <p class="sub">技術者「澪」と倫理学者「灯」が、与えたテーマで即興討論します。AivisSpeech 音声・Daily 配信。</p>
 <label for="theme">テーマ</label>
 <input id="theme" type="text" value="__THEME__">
 <button id="start">議論を開始</button>
 <div class="status" id="status"></div>
 <div class="stage" id="stage">
   <iframe id="call" allow="microphone; autoplay; camera" src="about:blank"></iframe>
   <p><a id="roomlink" href="#" target="_blank" rel="noopener">別タブで開く</a></p>
 </div>
</div><script>
 var key=new URLSearchParams(location.search).get('key')||'';
 var btn=document.getElementById('start'),st=document.getElementById('status'),stage=document.getElementById('stage');
 btn.addEventListener('click',async function(){
   btn.disabled=true; st.className='status'; st.textContent='議論ルームを準備中…';
   try{
     var theme=document.getElementById('theme').value.trim();
     var url='/start'+(theme?('?theme='+encodeURIComponent(theme)):'');
     var res=await fetch(url,{method:'POST',headers:key?{'X-Debate-Token':key}:{}});
     var data=await res.json();
     if(!res.ok){throw new Error(data.error||('HTTP '+res.status));}
     st.textContent='議論が始まりました。下のプレイヤーで参加（Join）すると聴けます。';
     document.getElementById('call').src=data.room;
     document.getElementById('roomlink').href=data.room;
     stage.style.display='block';
   }catch(e){
     st.className='status err';
     st.textContent='エラー: '+e.message+(/unauthorized/.test(e.message)?'（URL の ?key= を確認）':'');
     btn.disabled=false;
   }
 });
</script></body></html>"""


def _create_room(api_key: str, exp_min: int = 30) -> str:
    """Daily REST で一時ルームを作り URL を返す (両ボットが同室 join する)。"""
    body = json.dumps(
        {"properties": {"exp": int(time.time()) + exp_min * 60, "eject_at_room_exp": True}}
    ).encode()
    req = urllib.request.Request(
        "https://api.daily.co/v1/rooms",
        data=body,
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        method="POST",
    )
    return str(json.loads(urllib.request.urlopen(req, timeout=30).read())["url"])


def _engine_ok(url: str) -> bool:
    try:
        with urllib.request.urlopen(f"{url.rstrip('/')}/version", timeout=3) as r:
            r.read()
        return True
    except (urllib.error.URLError, OSError):
        return False


async def _await_engine() -> None:
    """AivisSpeech Engine の疎通を待つ (TTS_ENGINE=aivis のときのみ)。"""
    if (os.getenv("TTS_ENGINE") or "").lower() != "aivis":
        return
    url = os.getenv("AIVIS_URL") or "http://127.0.0.1:10101"
    deadline = time.monotonic() + ENGINE_WAIT_S
    while time.monotonic() < deadline:
        if await asyncio.to_thread(_engine_ok, url):
            logger.info("[debate] AivisSpeech Engine 疎通 OK ({})", url)
            return
        logger.info("[debate] AivisSpeech Engine 起動待ち... ({})", url)
        await asyncio.sleep(3)
    logger.warning("[debate] エンジン未疎通のまま続行 (ElevenLabs フォールバックに倒れる): {}", url)


async def _run_one_debate(theme: str) -> str:
    """ルームを作って 1 議論を回す。作成したルーム URL を返す (発話はこの後に始まる)。"""
    daily_key = os.environ["DAILY_API_KEY"]
    room = await asyncio.to_thread(_create_room, daily_key)
    ai_token = await asyncio.to_thread(bot._mint_daily_token, room, daily_key)
    logger.info("\n[debate] 聴衆はここで聴けます (listen で join):\n  {}\n", room)
    await bot.run_live_duo(room, ai_token or "", theme)
    logger.info("[debate] 終了: {}", room)
    return room


def _make_app() -> web.Application:
    """オンデマンド制御サーバ。同時に走る議論は 1 本に制限する (CPU/コスト保護)。

    `DEBATE_TOKEN` が設定されていれば `/start` は X-Debate-Token ヘッダ or `?token=` で認証する
    (未設定なら無認証 — 起動時に警告。公開ドメインでは必ず設定する)。
    """
    token = os.getenv("DEBATE_TOKEN") or ""
    # 単一フラグを同期セットして check-then-act の競合を防ぐ (event loop は単一スレッド)。
    state = {"running": False}

    async def index(req: web.Request) -> web.Response:
        # ブラウザ (Accept: text/html) には UI、それ以外 (curl 等) には JSON ステータスを返す。
        if "text/html" in (req.headers.get("Accept") or ""):
            page = _PAGE.replace("__THEME__", html.escape(os.getenv("DUO_THEME") or "", quote=True))
            return web.Response(text=page, content_type="text/html")
        return web.json_response(
            {"status": "running" if state["running"] else "idle",
             "theme": os.getenv("DUO_THEME") or "(未設定)",
             "hint": "POST /start で議論を開始 (?theme= で上書き、DEBATE_TOKEN 設定時は認証要)"}
        )

    async def start(req: web.Request) -> web.Response:
        if token:
            given = req.headers.get("X-Debate-Token") or req.query.get("token") or ""
            if given != token:
                return web.json_response({"error": "unauthorized"}, status=401)
        if state["running"]:
            return web.json_response({"error": "議論が既に進行中"}, status=409)
        state["running"] = True  # ← await の前に同期セット (二重起動を防ぐ)
        theme = req.query.get("theme") or os.getenv("DUO_THEME") or ""
        daily_key = os.environ["DAILY_API_KEY"]
        try:
            room = await asyncio.to_thread(_create_room, daily_key)
        except Exception:
            state["running"] = False
            raise

        async def _run_in_room() -> None:
            try:
                ai_token = await asyncio.to_thread(bot._mint_daily_token, room, daily_key)
                logger.info("[debate] 開始 room={} theme={}", room, theme or "(既定)")
                await bot.run_live_duo(room, ai_token or "", theme)
            except Exception as e:  # noqa: BLE001 — 1 議論の失敗で常駐を落とさない
                logger.error("[debate] 失敗: {}: {}", type(e).__name__, e)
            finally:
                state["running"] = False

        asyncio.create_task(_run_in_room())
        return web.json_response({"room": room, "theme": theme or os.getenv("DUO_THEME") or ""})

    app = web.Application()
    app.add_routes([web.get("/", index), web.post("/start", start)])
    return app


async def main() -> None:
    for k in ("DAILY_API_KEY", "ANTHROPIC_API_KEY"):
        if not os.getenv(k):
            raise SystemExit(f"{k} が未設定")
    if not (os.getenv("DEBATE_TOKEN") or os.getenv("RUN_ONCE")):
        logger.warning("[debate] DEBATE_TOKEN 未設定 — /start が無認証。公開ドメインでは必ず設定する")
    await _await_engine()

    if (os.getenv("RUN_ONCE") or "0") not in ("0", "", "false"):
        await _run_one_debate(os.getenv("DUO_THEME") or "")
        return

    app = _make_app()
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    logger.info("[debate] 制御サーバ listening on :{} (POST /start で議論開始)", PORT)
    await asyncio.Event().wait()  # 常駐


if __name__ == "__main__":
    asyncio.run(main())
