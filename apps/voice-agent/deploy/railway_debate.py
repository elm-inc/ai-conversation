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

    async def index(_req: web.Request) -> web.Response:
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
