#!/usr/bin/env bash
# Start the relay worker (front door). Keeps restarting if it crashes. Stop with: kill $(cat logs/worker.pid)
cd "$(dirname "$0")"
mkdir -p logs
echo $$ > logs/worker.pid
while true; do
  .venv/bin/python -m harness.relay >> logs/worker.out 2>&1
  echo "$(date -Is) worker exited ($?); restarting in 3 s" >> logs/worker.out
  sleep 3
done
