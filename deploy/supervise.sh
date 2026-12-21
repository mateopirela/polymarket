#!/usr/bin/env bash
# Restart-forever supervisor for the bot. Refuses to run without a complete .env.
cd /blaxel/workspace/polymarket/polymarket-bot || exit 1
[ -f .env ] || { echo "$(date -u +%T) no .env, not starting" >> bot.log; exit 1; }
set -a; . ./.env; set +a
for v in CONFIRM_LIVE MAX_TOTAL_LOSS_USD MAX_DAILY_LOSS_USD HTTPS_PROXY; do
  [ -n "${!v}" ] || { echo "$(date -u +%T) $v missing in .env, not starting" >> bot.log; exit 1; }
done
[ "$CONFIRM_LIVE" = yes ] || { echo "$(date -u +%T) CONFIRM_LIVE != yes" >> bot.log; exit 1; }
delay=10
while true; do
  start=$(date +%s)
  .venv/bin/python bot.py --live >> bot.log 2>&1
  echo "$(date -u +%T) bot exited rc=$?, restarting in ${delay}s" >> bot.log
  sleep "$delay"
  # back off if it dies fast, reset if it ran a while
  if [ $(( $(date +%s) - start )) -lt 60 ]; then delay=$(( delay*2 > 300 ? 300 : delay*2 )); else delay=10; fi
done
