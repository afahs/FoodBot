#!/usr/bin/env bash
set -euo pipefail

PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CONFIG_PATH="${FOODBOT_CONFIG_PATH:-$PROJECT_ROOT/config/config.json}"

cd "$PROJECT_ROOT"
exec "$PROJECT_ROOT/.venv/bin/python" -m foodbot.cli --config "$CONFIG_PATH" run-bot
