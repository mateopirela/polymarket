#!/usr/bin/env bash
# Start the read-only dashboard on 127.0.0.1:8787 (idempotent). Needs .env present.
cd /blaxel/workspace/polymarket/polymarket-bot || exit 1
pgrep -f "dashboard.py" >/dev/null && exit 0
set -a; . ./.env; set +a
nohup .venv/bin/python dashboard.py >> dashboard.log 2>&1 &
