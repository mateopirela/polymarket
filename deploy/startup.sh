#!/usr/bin/env bash
# Run at sandbox start/resume. Registers the supervisor as a keepAlive process (also keeps sandbox awake). Idempotent.
pgrep -f deploy/supervise.sh >/dev/null && exit 0
curl -s -m 5 -X POST http://localhost:8080/process -H 'Content-Type: application/json' \
  -d '{"name":"polymarket-bot","command":"/blaxel/workspace/polymarket/deploy/supervise.sh","keepAlive":true,"timeout":0}'
