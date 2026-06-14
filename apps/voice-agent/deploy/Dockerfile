# 議論デュオ worker イメージ (x86_64, Railway 用 — ADR-0004)。
# AivisSpeech Engine は別サービス (公式イメージ) で動かし、本 worker は AIVIS_URL 経由で叩く。
# build context = リポジトリルート (src/aiconv を同梱するため)。
#   docker build -f apps/voice-agent/deploy/Dockerfile -t ai-conversation-debate .
FROM python:3.12-slim

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PYTHONUNBUFFERED=1

RUN pip install --no-cache-dir uv

WORKDIR /app

# 依存を voice-agent のロックファイルから解決 (pipecat[anthropic,daily,deepgram,elevenlabs,...])
COPY apps/voice-agent/pyproject.toml apps/voice-agent/uv.lock ./
RUN uv sync --locked --no-install-project --no-dev

# aiconv (L0 正規化 / VoicevoxClient) を同梱 — aivis_tts が import する。
# /app 直下に置くことで `import aiconv` がそのまま通る (aivis_tts の sys.path hack に依存しない)。
COPY src/aiconv ./aiconv

# worker 本体 + AivisSpeech アダプタ + エントリポイント
COPY apps/voice-agent/bot.py apps/voice-agent/aivis_tts.py ./
COPY apps/voice-agent/deploy/railway_debate.py ./

# uv の venv を PATH に通して python を直接使えるようにする
ENV PATH="/app/.venv/bin:${PATH}"

# 制御サーバ (既定)。RUN_ONCE=1 なら 1 議論で exit。
CMD ["python", "railway_debate.py"]
