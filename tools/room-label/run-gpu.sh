#!/usr/bin/env bash
# Runs on the GPU host as root (sudo -n systemd-run --unit iris-room-label-<batch> bash run-gpu.sh):
# checks the batch, downloads the two teacher models (no GPU needed), then stops llama-server,
# transcribes the batch with teach.py in a python:3.11 container, and always starts llama-server
# again. Nothing is installed on the host: the container uses the NeMo venv the asr-finetune
# work built (mounted read-only).
#
# Environment (systemd-run --setenv): W work dir (under sudo $HOME may be root's, so it is
# passed), BATCH batch name under $W/batches, VENV the NeMo venv (default $W/../iris-asr-ft/venv),
# GPU_BUDGET_S the most seconds the model may be stopped for (default 1200): a teacher still
# running then is killed, the run fails and the model is started again.
# Expects in $W: teach.py, textmetrics.py, batches/$BATCH/{manifest.jsonl,*.wav}.
# Writes $W/batches/$BATCH/{canary.jsonl,whisper.jsonl,out.jsonl,meta.json,log,status.json}. status.json is the last
# thing written: {"state": "ok"|"failed", "rc": N, "llama": "<systemctl is-active>"}.
set -uo pipefail
: "${W:?W is required}" "${BATCH:?BATCH is required}"
VENV=${VENV:-$W/../iris-asr-ft/venv}
B=$W/batches/$BATCH
LLAMA=${LLAMA_UNIT:-llama-server}
GPU_BUDGET_S=${GPU_BUDGET_S:-1200}
IMAGE=python:3.11
NAME=iris-room-label-job-$BATCH
mkdir -p "$B" "$W/hf"
exec >>"$B/log" 2>&1
log() { echo "$(date -u +%H:%M:%S) $*"; }

was_active=no
stopped=no
rc=1

# shellcheck disable=SC2329  # runs from the EXIT trap
restore() {
  local state
  docker rm -f "$NAME" >/dev/null 2>&1
  if [ "$stopped" = yes ] || ! systemctl is-active --quiet "$LLAMA"; then
    if [ "$was_active" = yes ]; then
      log "restoring $LLAMA"
      systemctl start "$LLAMA"
      for _ in $(seq 1 60); do
        used=$(nvidia-smi --query-gpu=memory.used --format=csv,noheader,nounits | head -1)
        [ "${used:-0}" -gt 15000 ] && { log "$LLAMA back (${used} MiB)"; break; }
        sleep 5
      done
    fi
  fi
  state=$(systemctl is-active "$LLAMA")
  log "done rc=$rc llama=$state"
  if [ "$rc" -eq 0 ]; then s=ok; else s=failed; fi
  printf '{"state": "%s", "rc": %s, "llama": "%s"}\n' "$s" "$rc" "$state" >"$B/status.json"
}
# A stop of the unit (TERM) must still run restore.
trap 'exit 143' TERM INT HUP
trap restore EXIT

for f in teach.py textmetrics.py "batches/$BATCH/manifest.jsonl"; do
  [ -f "$W/$f" ] || { log "missing $W/$f"; exit 1; }
done
[ -f "$VENV/pyvenv.cfg" ] || { log "missing NeMo venv $VENV"; exit 1; }
systemctl is-active --quiet "$LLAMA" && was_active=yes

limit=()  # set to (timeout N) around a GPU run; the EXIT trap removes a container left behind
job() {  # job <args...>: one teach.py call in the container; GPU only for `run`
  "${limit[@]}" docker run --rm --name "$NAME" --gpus all --shm-size 4g -e HF_HOME=/w/hf -e HF_HUB_DISABLE_XET=1 -e HOME=/tmp \
    -v "$W:/w" -v "$VENV:/venv:ro" -w /w "$IMAGE" /venv/bin/python /w/teach.py "$@"
}

# Everything that can fail without the GPU happens first, so the model is only stopped for the run.
log "check"
job check --batch "/w/batches/$BATCH" || exit 1
log "fetch models"
job fetch || exit 1

if [ "$was_active" = yes ]; then
  log "stopping $LLAMA"
  stopped=yes
  systemctl stop "$LLAMA"
  sleep 5
fi
nvidia-smi --query-gpu=memory.used --format=csv,noheader | sed 's/^/gpu /'
t0=$(date +%s)
rc=0
declare -A res
for t in canary whisper; do
  left=$(( GPU_BUDGET_S - ($(date +%s) - t0) ))
  [ "$left" -gt 0 ] || { log "GPU budget of ${GPU_BUDGET_S} s used up before $t"; rc=1; break; }
  log "run $t (${left} s of the GPU budget left)"
  limit=(timeout -k 15 "$left")  # TERM at the budget, KILL 15 s later
  res[$t]=$(job run --batch "/w/batches/$BATCH" --teacher "$t" --out "/w/batches/$BATCH/$t.jsonl" | tail -n 1) || { rc=1; log "$t failed or ran past the GPU budget"; break; }
  echo "${res[$t]}"
done
gpu_s=$(( $(date +%s) - t0 ))
log "GPU part rc=$rc after $gpu_s s with the GPU taken"
limit=()
if [ "$rc" -eq 0 ]; then
  res[merge]=$(job merge --batch "/w/batches/$BATCH" --out "/w/batches/$BATCH/out.jsonl" | tail -n 1) || rc=1
  echo "${res[merge]}"
fi
if [ "$rc" -eq 0 ]; then
  printf '{"canary": %s, "whisper": %s, "merge": %s, "gpu_s": %s}\n' \
    "${res[canary]}" "${res[whisper]}" "${res[merge]}" "$gpu_s" >"$B/meta.json"
fi
exit "$rc"
