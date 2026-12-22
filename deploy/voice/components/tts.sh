# shellcheck shell=bash disable=SC2034,SC2154  # fields and variables are shared with install.sh, which sources this file
# The speech server. Sourced by deploy/voice/install.sh; the format is in deploy/voice/components/README.md.
summary="iris-tts binary (the Kokoro speech server) and iris-tts.service"
cargo=(iris-tts)
files=(
  "0755 @target/release/iris-tts bin/iris-tts"
  "0644 deploy/voice/iris-tts.service units/iris-tts.service"
  # Read only when IRIS_TTS_WARM names it (off by default).
  "0644 services/iris-tts/warm.txt data/tts-warm.txt"
)
restart=(iris-tts.service)

# The unit's Environment=IRIS_TTS_MODEL line is the one place the Kokoro model directory is
# written; iris-tts exits at start without it and systemd keeps retrying, so say so before
# anything is installed or restarted.
pre() {
  local tts_model
  tts_model="$(sed -n "s|^Environment=IRIS_TTS_MODEL=%h|$HOME|p" deploy/voice/iris-tts.service)"
  if [ -n "$tts_model" ] && [ ! -d "$tts_model" ]; then
    echo "warning: $tts_model is missing; iris-tts will not start without the Kokoro model."
    echo "  (or point the unit at another copy: systemctl --user edit iris-tts)"
    echo
  fi
}

next_steps() {
  cat <<'NEXT'
  iris-tts keeps the Kokoro model loaded (Environment=IRIS_TTS_MODEL in
  iris-tts.service); override with: systemctl --user edit iris-tts
  Start it (once): systemctl --user enable --now iris-tts
NEXT
}
