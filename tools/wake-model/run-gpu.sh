#!/usr/bin/env bash
# Runs on the GPU host as root, as a transient unit so it outlives the SSH session:
#   sudo -n systemd-run --unit iris-wake-model-<job> --collect --setenv=W=... --setenv=JOB=... \
#     bash run-gpu.sh
# `gpu.py` starts it; read the README before running it by hand.
#
# JOB is one of
#   setup   builds the Python environment in a container (no GPU, the model server is left alone)
#   teach   teacher transcripts of a batch (needs the GPU)
#   features  audio to openWakeWord embeddings with augmentation (CPU only, the GPU is not taken)
#   train   trains and scores the heads (needs the GPU)
#
# The GPU is shared with the model server the voice loop's judge uses. For `teach` and `train` this
# script waits while any other job holds the GPU, then stops the model server for the run and
# always starts it again (an EXIT trap, also on TERM, failure or out-of-memory).
#
# Environment: W work dir (under sudo HOME may be root's, so it is passed), JOB, optional
# BATCH (a folder under $W/batches), ARGS (extra arguments for the job's script), CPU_ONLY=1 (run
# teach or train on the CPU without taking the GPU, for a smoke test),
# WAIT_MIN (minutes to wait for another job's GPU use, default 30).
# Expects in $W: the scripts of the job, requirements-gpu.lock, and for teach/train
# batches/$BATCH/. Writes $W/status-$JOB.json last: {"state": "ok"|"failed"|"busy", "rc": N,
# "llama": "<systemctl is-active>"}, and $W/log-$JOB.
set -uo pipefail
: "${W:?W is required}" "${JOB:?JOB is required}"
BATCH=${BATCH:-}
ARGS=${ARGS:-}
WAIT_MIN=${WAIT_MIN:-30}
LLAMA=${LLAMA_UNIT:-llama-server}
IMAGE=python:3.11
NAME=iris-wake-model-job-$JOB
mkdir -p "$W"
exec >>"$W/log-$JOB" 2>&1
log() { echo "$(date -u +%H:%M:%S) $*"; }

was_active=no
stopped=no
rc=1
state=failed

# shellcheck disable=SC2329  # runs from the EXIT trap
restore() {
  local used now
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
  now=$(systemctl is-active "$LLAMA")
  log "done rc=$rc llama=$now"
  if [ "$rc" -eq 0 ]; then state=ok; fi
  printf '{"state": "%s", "rc": %s, "llama": "%s"}\n' "$state" "$rc" "$now" >"$W/status-$JOB.json"
}
# A stop of the unit (TERM) must still run restore.
trap 'exit 143' TERM INT HUP
trap restore EXIT
rm -f "$W/status-$JOB.json"

# dock <args...>: the job container, the work dir mounted at /w, the environment at /venv.
# It runs in the background and the script waits for it, so a TERM (the unit being stopped)
# reaches the trap at once instead of after the container ends; the trap removes the container.
dock() {
  docker run --rm --name "$NAME" "$@" &
  wait $!
}

if [ "$JOB" = setup ]; then
  [ -f "$W/requirements-gpu.lock" ] || { log "missing requirements-gpu.lock"; exit 1; }
  log "building the environment"
  dock -e HOME=/tmp -e HF_HOME=/w/hf -e HF_HUB_DISABLE_XET=1 -v "$W:/w" -w /w "$IMAGE" bash -c '
    set -e
    pip install --quiet --no-cache-dir uv==0.11.30
    [ -x /w/venv/bin/python ] || uv venv --python 3.11 /w/venv
    uv pip install --python /w/venv/bin/python --no-cache -r /w/requirements-gpu.lock
    # the teacher model is fetched here, so the GPU is not held while it downloads
    /w/venv/bin/python -c "from huggingface_hub import snapshot_download as s; s(\"openai/whisper-large-v3\", allow_patterns=[\"*.json\", \"*.txt\", \"model.safetensors\"])"
  ' || { rc=$?; exit "$rc"; }
  rc=0
  exit 0
fi

[ -f "$W/venv/pyvenv.cfg" ] || { log "missing $W/venv (run the setup job first)"; exit 1; }
case "$JOB" in
  teach) script=teach.py ;;
  train) script=train.py ;;
  features) script=features.py ;;
  *) log "unknown JOB $JOB"; exit 2 ;;
esac
[ -f "$W/$script" ] || { log "missing $W/$script"; exit 1; }

if [ "$JOB" = features ] || [ "${CPU_ONLY:-}" = 1 ]; then
  # CPU only (a smoke test of train, or the features): the model server is left alone and the
  # GPU is not taken.
  log "run $script $ARGS"
  # shellcheck disable=SC2086  # ARGS is a plain word list
  dock -e HOME=/tmp -v "$W:/w" -w /w "$IMAGE" /w/venv/bin/python "/w/$script" ${BATCH:+--batch "/w/batches/$BATCH"} $ARGS
  rc=$?
  log "$JOB rc=$rc"
  exit "$rc"
fi

# Wait for the GPU: anything but the model server's own processes is somebody else's job.
others() {
  nvidia-smi --query-compute-apps=pid,process_name --format=csv,noheader 2>/dev/null |
    grep -vc -e llama-server -e '^$' || true
}
# The model server must be up too: it is down while another job has taken the GPU, and that job
# starts it again when it ends. Starting then would race its restore for the same memory.
waited=0
while [ "$(others)" -gt 0 ] || ! systemctl is-active --quiet "$LLAMA"; do
  if [ "$waited" -ge $((WAIT_MIN * 60)) ]; then
    log "the GPU is still busy with another job after ${WAIT_MIN} min, giving up without touching it"
    state=busy
    exit 3
  fi
  [ "$waited" -eq 0 ] && log "the GPU is in use by another job (or the model server is down), waiting"
  sleep 30
  waited=$((waited + 30))
done

systemctl is-active --quiet "$LLAMA" && was_active=yes
if [ "$was_active" = yes ]; then
  log "stopping $LLAMA"
  stopped=yes
  systemctl stop "$LLAMA"
  sleep 5
fi
nvidia-smi --query-gpu=memory.used --format=csv,noheader | sed 's/^/gpu /'
t0=$(date +%s)
log "run $script $ARGS"
# shellcheck disable=SC2086  # ARGS is a plain word list
dock --gpus all --shm-size 4g -e HF_HOME=/w/hf -e HF_HUB_DISABLE_XET=1 -e HOME=/tmp \
  -v "$W:/w" -w /w "$IMAGE" /w/venv/bin/python "/w/$script" ${BATCH:+--batch "/w/batches/$BATCH"} $ARGS
rc=$?
log "GPU part rc=$rc after $(( $(date +%s) - t0 )) s with the GPU taken"
exit "$rc"
