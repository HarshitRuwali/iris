# shellcheck shell=bash disable=SC2034,SC2154  # fields and variables are shared with install.sh, which sources this file
# iris-room-label, the nightly teacher labelling of the room clips on the GPU host, and its
# units. Sourced by deploy/voice/install.sh; the format is in deploy/voice/components/README.md.
#
# The labels (data/room-labels/labels.jsonl) are data, not part of the install: nothing here
# overwrites them.
summary="iris-room-label (nightly canary + whisper transcripts of the room clips on the GPU host), its service and timer (installed, never enabled)"
dirs=("0700 data/room-label" "0700 data/room-labels")
files=(
  "0644 tools/room-label/label.py data/room-label/label.py"
  "0644 tools/room-label/teach.py data/room-label/teach.py"
  "0755 tools/room-label/run-gpu.sh data/room-label/run-gpu.sh"
  "0644 tools/textmetrics.py data/room-label/textmetrics.py"
  "0644 deploy/voice/iris-room-label.service units/iris-room-label.service"
  "0644 deploy/voice/iris-room-label.timer units/iris-room-label.timer"
)

next_steps() {
  cat <<'NEXT'
  Nightly room labelling (see tools/room-label/README.md):
    echo 'ROOM_LABEL_GPU_HOST=<gpu host>' >> ~/.config/iris/env
    echo 'ROOM_LABEL_VIA=<jump host, when the GPU host needs one>' >> ~/.config/iris/env
    systemctl --user enable --now iris-room-label.timer
    (pause a night: touch ~/.config/iris/room-label-paused)
NEXT
}
