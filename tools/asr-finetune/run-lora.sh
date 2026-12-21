#!/usr/bin/env bash
# GPU window for the adapter fine-tune (ft.py lora). Runs on the GPU host as root:
#   sudo systemd-run --unit iris-asr-ft-lora -p RuntimeMaxSec=6900 --setenv=W=... --setenv=RUN=... bash run-lora.sh
# Takes the GPU lock (/tmp/iris-gpu.lock), stops llama-server, scores the base model on the held-out
# parts, trains each config, scores every checkpoint on the same parts, and starts llama-server again
# on every exit path (then waits for it to answer). The window is bounded by RuntimeMaxSec (under 2 h).
# Exporting the checkpoints and the real bench run afterwards, on CPU, without the GPU.
#
# Expects in $W: ft.py, lora.py, textmetrics.py (tools/textmetrics.py), venv/ (uv), model/<base>.nemo and
# data/$STAGE_NAME (farfield.py). Results in $W/out/$RUN: base.json, <config>-s<step>.pt/.json, log.
# CONFIGS: one line per config, "name lr steps layers rank kd", saved every SAVE_EVERY steps.
set -uo pipefail
W=${W:-$HOME/build/iris-asr-ft}
RUN=${RUN:-lora1}
STAGE_NAME=${STAGE_NAME:-ft4}
SAVE_EVERY=${SAVE_EVERY:-100}
PARTS=${PARTS:-room-dev,corpus-dev}
OUT=$W/out/$RUN
STAGE=/w/data/$STAGE_NAME
mkdir -p "$OUT"
exec >>"$OUT/log" 2>&1
log() { echo "$(date -u +%H:%M:%S) $*"; }

for f in ft.py lora.py textmetrics.py; do
  [ -f "$W/$f" ] || { log "missing $W/$f"; exit 1; }
done

exec 9>/tmp/iris-gpu.lock
flock 9
log "gpu lock taken"

restore() {
  docker rm -f iris-asr-ft-job >/dev/null 2>&1
  log "restoring llama-server"
  systemctl start llama-server
  for _ in $(seq 1 60); do
    if curl -fsS -m 3 http://127.0.0.1:8080/health >/dev/null 2>&1; then log "llama-server answers"; break; fi
    sleep 5
  done
  curl -fsS -m 3 http://127.0.0.1:8080/health >/dev/null 2>&1 || log "WARNING llama-server does not answer /health"
  nvidia-smi --query-gpu=memory.used --format=csv,noheader | sed 's/^/gpu /'
  log "done"
}
trap restore EXIT

job() {  # job <name> <args...>: one ft.py call in the container, on the GPU
  local name=$1; shift
  log "start $name"
  docker run --rm --name iris-asr-ft-job --gpus all --shm-size 4g -v "$W:/w" -w /w python:3.11 \
    /w/venv/bin/python /w/ft.py "$@" || { log "FAILED $name"; return 1; }
  log "end $name"
}

log "stopping llama-server"
systemctl stop llama-server
sleep 5
nvidia-smi --query-gpu=memory.used --format=csv,noheader | sed 's/^/gpu /'

BASE=/w/model/parakeet-unified-en-0.6b.nemo
job base eval --model "$BASE" --stage "$STAGE" --parts "$PARTS" --out "/w/out/$RUN/base.json" || exit 1

CONFIGS="${CONFIGS:-a 1e-4 600 12 8 1.0}"
while read -r name lr steps layers rank kd; do
  job "train-$name" lora --model "$BASE" --stage "$STAGE" --out "/w/out/$RUN/$name" \
    --lr "$lr" --steps "$steps" --layers "$layers" --rank "$rank" --kd "$kd" --save-every "$SAVE_EVERY" || continue
  for ck in "$OUT/$name"-s*.pt; do
    [ -f "$ck" ] || continue
    tag=$(basename "$ck" .pt)
    job "eval-$tag" eval --model "$BASE" --delta "/w/out/$RUN/$tag.pt" --stage "$STAGE" --parts "$PARTS" \
      --out "/w/out/$RUN/$tag.json" || continue
  done
done <<<"$CONFIGS"
log "training finished"
