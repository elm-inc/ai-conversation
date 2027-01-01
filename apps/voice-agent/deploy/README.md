# AivisSpeech 議論デュオ — Railway デプロイ (ADR-0004)

技術者「澪」× 倫理学者「灯」が、与えられたテーマについて **AivisSpeech の声でリアルタイムに議論**し、
聴衆が Daily ルームに listen で join して聴ける構成。決定の理由は
[ADR-0004](../../../docs/adr/0004-aivis-engine-colocation-railway.md)。

## なぜこの構成か (要約)

- **Pipecat Cloud ではエンジンを同居できない**(ARM64 のみ・CPU のみ・単一プロセス、AivisSpeech は x86_64)。
- 設計 §11 は「worker とエンジンを同一リージョンに同居・WAN ゼロ」。→ **Railway に同居**させる。
- 単一コンテナ多重プロセスは脆い(レッドチーム指摘)。→ **同一プロジェクトの 2 サービス**(private network、`*.railway.internal`、リージョン内 ~ms)で実現する。

```
聴衆 ⇄ Daily ルーム ⇄ [worker: Pipecat run_live_duo (澪/灯)]
                              │  AIVIS_URL = http://aivis-engine.railway.internal:10101
                              ▼
                       [aivis-engine: 公式イメージ + volume(モデル)]
```

## 前提

- `railway` CLI ログイン済み / Railway プロジェクト作成権限
- secret: `ANTHROPIC_API_KEY` `DEEPGRAM_API_KEY` `DAILY_API_KEY` `ELEVENLABS_API_KEY`(フォールバック)
- **プランは RAM ≥4GB / ≥2 vCPU 推奨**(engine 1.5GB + モデル + 2 体ぶん STT/LLM/TTS、レッドチーム指摘)。Railway は GPU 無し → CPU TTFA 285–545ms(聴く用途では許容)。

## サービス 1: AivisSpeech Engine (公式イメージ + bind override)

公式イメージの CMD は `--host 0.0.0.0`(IPv4 のみ)で **Railway の private network(IPv6)から到達できない**。
そのため `Dockerfile.engine`(`FROM 公式イメージ` + `CMD … --host ::` の 2 行)でビルドして使う。

```bash
railway add --service aivis-engine
railway variables --service aivis-engine \
  --set "RAILWAY_DOCKERFILE_PATH=apps/voice-agent/deploy/Dockerfile.engine"
railway up --service aivis-engine        # リポジトリルートから
```

`Dockerfile.engine` は **まお(a59cb814)とコハク(22e8ed77)の AIVMX をビルド時に焼き込む**ので、
起動時の AivisHub ダウンロードもモデル volume も不要(cold-start が確定的に短い)。モデルを
増やすときは UUID を足す。モデル data dir は `…/AivisSpeech-Engine-Dev/Models`。

> エンジンは private network 限定で公開しない(設計 §12)。ドメインを付けず `*.railway.internal` でのみ到達させる。
> bind は `--host ::`(IPv6)。Railway の private network は IPv6 のため `0.0.0.0` だと worker から到達できない。

## サービス 2: 議論 worker (このディレクトリ)

```bash
# build context = リポジトリルート (src/aiconv 同梱のため)
railway add --service debate-worker
railway up --service debate-worker \
  --dockerfile apps/voice-agent/deploy/Dockerfile      # ルートで実行
# env: debate.env.example の中身を投入 (シークレットは別途 secret で)
railway variables --service debate-worker --set "TTS_ENGINE=aivis" \
  --set "AIVIS_URL=http://aivis-engine.railway.internal:10101" \
  --set "LIVE=1" --set "LIVE_MAX_S=300" ...   # 詳細は debate.env.example
```

`debate.env.example` の全 env を投入する(`PERSONA_PROMPT` / `DUO_PERSONA_B` / `DUO_THEME` /
`AIVIS_SPEAKER_AI` / `AIVIS_SPEAKER_YUU` / `ELEVENLABS_VOICE_ID`(必須)/ `DUO_VOICE_B` ほか)。

## 議論を開始する

worker は **オンデマンド制御サーバ**(コスト保護: 議論が走るのは start した時だけ、同時 1 本)。
**公開ドメインでは `DEBATE_TOKEN`(secret)を必ず設定**し、`/start` を認証する(未設定だと誰でも
課金を起こせる)。

```bash
# 既定テーマで開始 (DEBATE_TOKEN で認証)
curl -X POST "https://<worker-domain>/start" -H "X-Debate-Token: $DEBATE_TOKEN"
# テーマ上書き
curl -X POST "https://<worker-domain>/start?theme=原発は脱炭素の解か" -H "X-Debate-Token: $DEBATE_TOKEN"
# → {"room": "https://...daily.co/xxxx"} が返る。この URL を聴衆が開く。
```

`LIVE_MAX_S`(既定 300s)で各議論は自動終了する。`RUN_ONCE=1` を設定すると起動時に 1 議論だけ回して
exit(Railway cron で定期配信する用途)。

## コスト / 安全

- 議論中のみ LLM(Anthropic)・STT(Deepgram, 時間課金)・Daily(参加分)・Railway CPU が課金。
  **`LIVE_MAX_S` が各セッションを打ち切る**ので暴走しない。デモ後は worker をスリープ/停止する。
- ロールバック: `TTS_ENGINE=elevenlabs` に変えて再デプロイ → 全 ElevenLabs(エンジン不要)。
- **モデル(コハク/まお)の商用ライセンスは公開/商用前に要確認**(設計 §15・ADR-0004 の open)。内部デモは可。

## ローカルでの動作確認 (Railway 前)

```bash
# 1) AivisSpeech Engine を起動 (既存のローカル :10101 でよい)
# 2) worker イメージをビルドして単体起動
docker build -f apps/voice-agent/deploy/Dockerfile -t ai-conversation-debate .
docker run --rm --network host \
  --env-file apps/voice-agent/deploy/debate.env \
  -e AIVIS_URL=http://127.0.0.1:10101 \
  -e ANTHROPIC_API_KEY=... -e DEEPGRAM_API_KEY=... -e DAILY_API_KEY=... -e ELEVENLABS_API_KEY=... \
  -p 8080:8080 ai-conversation-debate
curl -X POST localhost:8080/start
```

## GPU で低レイテンシ化 (engine を Runpod に移設 — 可逆)

Railway は CPU のみで、AivisSpeech は発話全体を合成してから返すため長文ほど遅い(実測 TTFA 2–5s)。
**engine だけを GPU ホスト(Runpod)に出す**と TTFA ~100–200ms になる(ADR-0004 の移設パス)。
worker は Railway のまま、`AIVIS_URL` を Runpod の公開 URL へ向け替えるだけ(戻すのも env だけ=可逆)。

**好都合**: AivisHub の既定モデル集合が **まお+コハク** なので、公式 GPU イメージを起動するだけで両話者が揃う(カスタムイメージ不要)。

1. Runpod でアカウント作成 → **Deploy a Pod**:
   - GPU: **RTX A4000 / 3090**($0.17–0.22/hr。小モデルなので十分)
   - Container Image: `ghcr.io/aivis-project/aivisspeech-engine:nvidia-latest`
   - **Expose HTTP Ports: `10101`**
   - (任意) Volume を `/home/user/.local/share/AivisSpeech-Engine-Dev` にマウント(モデル永続化=再起動の DL を回避)
2. 起動後、初回はモデル DL で数分。公開 URL `https://<pod-id>-10101.proxy.runpod.net` が割り当てられる。
   - 疎通確認: `curl https://<pod-id>-10101.proxy.runpod.net/version` → `"latest"`
3. Railway worker を向け替え:
   ```bash
   railway variables --service debate-worker \
     --set "AIVIS_URL=https://<pod-id>-10101.proxy.runpod.net"
   ```
   worker が再起動 → 以降は GPU engine で合成。`TTS_ENGINE=aivis` のまま。

**注意:**
- Runpod proxy URL は**公開・無認証**(推測困難だが)。デモ用途向き。**使わない時は pod を停止**して課金(従量)と露出を止める。
- Runpod proxy は 100s timeout(GPU 合成は十分速いので問題なし)。
- 戻すとき: `AIVIS_URL=http://aivis-engine.railway.internal:10101` に戻すだけ。
- さらに詰めるなら worker も Runpod に同居(案 B、WAN ゼロ・engine private)。
