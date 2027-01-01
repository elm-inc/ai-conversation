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

# リポジトリの相対レイアウトを再現して配置する。aivis_tts.py は
# `Path(__file__).parents[2]/src` を sys.path に足して aiconv を import する設計
# (apps/voice-agent/aivis_tts.py → repo ルートの src/ 前提)。この階層を保たないと
# parents[2] が IndexError になるため、src/ と apps/voice-agent/ を同じ深さで置く。
COPY src/aiconv ./src/aiconv
COPY apps/voice-agent/bot.py apps/voice-agent/aivis_tts.py ./apps/voice-agent/
COPY apps/voice-agent/deploy/railway_debate.py ./apps/voice-agent/

# uv の venv を PATH に通して python を直接使えるようにする。
# PYTHONPATH に src/ を足し、aiconv を import 順に依存せず確実に解決させる
# (aivis_tts の parents[2] hack は上記レイアウトで動くが、これを冗長な保険にする)。
ENV PATH="/app/.venv/bin:${PATH}" \
    PYTHONPATH="/app/src"

# worker 本体の階層で実行 (import bot / aivis_tts / railway_debate)
WORKDIR /app/apps/voice-agent

# 制御サーバ (既定)。RUN_ONCE=1 なら 1 議論で exit。
CMD ["python", "railway_debate.py"]
