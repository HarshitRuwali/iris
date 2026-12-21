# shellcheck shell=bash disable=SC2034,SC2154  # fields and variables are shared with install.sh, which sources this file
# The music-time echo capture: the microphone and the speaker monitor recorded together while
# music plays, and the offline echo-cancel tools that score them. Sourced by deploy/voice/install.sh;
# the format is in deploy/voice/components/README.md.
summary="iris-echo-capture.service (mic + speaker monitor while music plays, installed, never enabled) and the offline echo-cancel tools"
dirs=("0700 data/echo-cancel" "0700 data/echo-capture")
files=(
  "0755 tools/echo-cancel/capture.py data/echo-cancel/capture.py"
  "0644 tools/echo-cancel/aec.py data/echo-cancel/aec.py"
  "0644 tools/echo-cancel/synth.py data/echo-cancel/synth.py"
  "0644 tools/echo-cancel/evaluate.py data/echo-cancel/evaluate.py"
  "0644 tools/asr-bench/bench.py data/echo-cancel/asr-bench/bench.py"
  "0644 deploy/voice/iris-echo-capture.service units/iris-echo-capture.service"
)
# Never enabled here, and stopped on purpose between collections: a restart touches it only when it runs.
restart_if_active=(iris-echo-capture.service)

next_steps() {
  cat <<'NEXT'
  Echo capture is installed, not enabled. See docs/voice/echo-cancel.md before enabling it:
    systemctl --user enable --now iris-echo-capture.service
    (pause: touch ~/.config/iris/corpus-paused; stop collecting: systemctl --user disable --now iris-echo-capture.service)
NEXT
}
