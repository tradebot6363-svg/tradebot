#!/usr/bin/env bash
set -Eeuo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BACKEND="$ROOT/backend"
FRONTEND="$ROOT/frontend"

fail() { echo "[TradeBot] ERROR: $*" >&2; exit 1; }
command -v python3 >/dev/null 2>&1 || fail "Python 3 is required."
command -v node >/dev/null 2>&1 || fail "Node.js is required to build the dashboard."
command -v corepack >/dev/null 2>&1 || fail "Corepack is required (included with supported Node.js releases)."

PYTHON_BIN="python3"
if [[ ! -d "$BACKEND/.venv" ]]; then
  echo "[TradeBot] Creating backend virtual environment..."
  "$PYTHON_BIN" -m venv "$BACKEND/.venv"
fi
source "$BACKEND/.venv/bin/activate"
python -m pip install --upgrade pip
python -m pip install -e "$BACKEND[dev]"

cd "$FRONTEND"
corepack enable
if [[ ! -d node_modules ]]; then
  corepack pnpm install --frozen-lockfile
fi
corepack pnpm build

cd "$BACKEND"
if [[ ! -f .env && -f .env.example ]]; then
  cp .env.example .env
  echo "[TradeBot] Created backend/.env from example. Configure broker credentials before connecting."
fi
mkdir -p data data/ticks
export HOST="${HOST:-0.0.0.0}"
export PORT="${PORT:-8000}"
export DATABASE_URL="${DATABASE_URL:-sqlite+aiosqlite:///$BACKEND/data/tradebot.db}"

python - <<'PY'
import os
from pathlib import Path
url = os.environ["DATABASE_URL"]
if url.startswith("sqlite+aiosqlite:///"):
    path = url.removeprefix("sqlite+aiosqlite:///")
    if path and path != ":memory:":
        Path(path).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)
print("[TradeBot] Database:", url.split("?")[0])
PY

echo "[TradeBot] Starting API + trading engine in one process (PAPER mode is the safe default)."
exec python -m src.main
