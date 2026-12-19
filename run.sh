#!/usr/bin/env bash
# 本機啟動訂飲料中繼服務
set -euo pipefail
cd "$(dirname "$0")"
PORT="${PORT:-8000}"
: "${LINE_CHANNEL_SECRET:?請先設定環境變數 LINE_CHANNEL_SECRET}"
: "${LINE_CHANNEL_ACCESS_TOKEN:?請先設定環境變數 LINE_CHANNEL_ACCESS_TOKEN}"
: "${GROK_WEBHOOK_URL:?請先設定環境變數 GROK_WEBHOOK_URL}"
: "${RELAY_SIGNING_SECRET:?請先設定環境變數 RELAY_SIGNING_SECRET}"

[ -d .venv ] || { python3 -m venv .venv; .venv/bin/pip install -q -r requirements.txt; }

.venv/bin/uvicorn bot.app:app --host 0.0.0.0 --port "$PORT"
