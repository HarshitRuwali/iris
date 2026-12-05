#!/usr/bin/env bash
# Runs on the GPU host as root (sudo systemd-run --unit iris-asr-ft-<run> bash run-gpu.sh): stops
# llama-server to free the GPU, scores the base model, trains and scores each config, picks one,
# scores it once on read-v1, exports it to sherpa-onnx int8, and always starts llama-server again.
# Expects in $W: ft.py and textmetrics.py (tools/textmetrics.py: ft.py imports it from its own
# folder), export_onnx.py (sherpa-onnx, pinned), venv/ (uv), model/<base>.nemo and
# data/stage-1 (prep.py). Results in $W/out/$RUN: base.json, <config>.pt/.json, choice.txt,
# read-v1-*.json, export-<config>/, log. W (default $HOME/build/iris-asr-ft; under sudo
# $HOME may be root's, so pass W), RUN and CONFIGS can be set in the environment.
set -uo pipefail
W=${W:-$HOME/build/iris-asr-ft}
RUN=${RUN:-run1}
OUT=$W/out/$RUN
STAGE=/w/data/stage-1
mkdir -p "$OUT"
exec >>"$OUT/log" 2>&1
log() { echo "$(date -u +%H:%M:%S) $*"; }

# Before llama-server is stopped: a missing file would fail every job after the GPU is taken.
for f in ft.py textmetrics.py; do
  [ -f "$W/$f" ] || { log "missing $W/$f (copy tools/asr-finetune/* and tools/textmetrics.py into $W)"; exit 1; }
done

restore() {
  docker rm -f iris-asr-ft-job >/dev/null 2>&1
  log "restoring llama-server"
  systemctl start llama-server
  for _ in $(seq 1 60); do
    used=$(nvidia-smi --query-gpu=memory.used --format=csv,noheader,nounits | head -1)
    [ "${used:-0}" -gt 15000 ] && { log "llama-server back (${used} MiB)"; break; }
    sleep 5
  done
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
job base eval --model "$BASE" --stage "$STAGE" --parts dev,bench --out "/w/out/$RUN/base.json" || exit 1

# name lr steps layers. Each config trains its weight change, then is scored in a new process.
CONFIGS="${CONFIGS:-a 1e-5 150 8
b 3e-5 150 8
c 1e-5 300 16}"
while read -r name lr steps layers; do
  job "train-$name" train --model "$BASE" --stage "$STAGE" --out "/w/out/$RUN/$name.pt" \
    --lr "$lr" --steps "$steps" --train-layers "$layers" || continue
  job "eval-$name" eval --model "$BASE" --delta "/w/out/$RUN/$name.pt" --stage "$STAGE" --parts dev,bench \
    --out "/w/out/$RUN/$name.json" || continue
done <<<"$CONFIGS"
log "training finished; choosing"
# The choice: lowest dev WER, below base, among configs whose bench WER is at most 0.5 points above base.
CHOICE=$(docker run --rm -v "$W:/w" python:3.11 python3 -I -c '
import json, pathlib, sys
o = pathlib.Path(sys.argv[1])
base = json.loads((o / "base.json").read_text())
best = None
for p in sorted(o.glob("[a-z].json")):
    r = json.loads(p.read_text())
    if r["bench"]["wer"]["all"] > base["bench"]["wer"]["all"] + 0.5:
        continue
    if r["dev"]["wer"]["all"] < base["dev"]["wer"]["all"] and (best is None or r["dev"]["wer"]["all"] < best[1]):
        best = (p.stem, r["dev"]["wer"]["all"])
print(best[0] if best else "none")
' "/w/out/$RUN")
log "choice: $CHOICE"
echo "$CHOICE" >"$OUT/choice.txt"
job read-v1-base eval --model "$BASE" --stage "$STAGE" --parts read-v1 --out "/w/out/$RUN/read-v1-base.json"
if [ "$CHOICE" != none ]; then
  job "read-v1-$CHOICE" eval --model "$BASE" --delta "/w/out/$RUN/$CHOICE.pt" --stage "$STAGE" --parts read-v1 \
    --out "/w/out/$RUN/read-v1-$CHOICE.json"
  # The export's fp32 intermediates (about 5 GB) stay in memory; only the int8 model reaches the disk.
  mkdir -p "$OUT/export-$CHOICE"
  log "export"
  docker run --rm --name iris-asr-ft-job --tmpfs /exp:size=9g -v "$W:/w" python:3.11 bash -c "
    /w/venv/bin/python /w/ft.py export --model $BASE --delta /w/out/$RUN/$CHOICE.pt \
      --export-script /w/export_onnx.py --out-dir /exp &&
    cp /exp/encoder.int8.onnx /exp/decoder.int8.onnx /exp/joiner.int8.onnx /exp/tokens.txt /w/out/$RUN/export-$CHOICE/" \
    >"$OUT/export.log" 2>&1
  if [ -s "$OUT/export-$CHOICE/encoder.int8.onnx" ]; then log "exported"; else log "FAILED export"; fi
fi
