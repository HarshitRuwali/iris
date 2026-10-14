#!/usr/bin/env bash
# End-to-end check of iris-listen with the real models: renders spoken requests with the
# Kokoro TTS binary, pipes them through the listener with the same settings as the unit
# (transcript wake, Silero VAD, DISPATCH_S), and checks what reaches the spool.
#
# The unit tests cover the pure decisions in lib.rs; this covers the wiring in main.rs
# (a session that is heard but never spooled, a pause that splits a request). It writes
# only to a temporary directory, never to the live spool, and plays nothing.
set -euo pipefail

usage() {
  cat <<'USAGE'
usage: deploy/voice/smoke-test.sh <tts-bin> <kokoro-model-dir> [<iris-listen-bin>]
       deploy/voice/smoke-test.sh --help

  <tts-bin>           Kokoro TTS binary, called as: <tts-bin> <model-dir> <out.wav> 21 2 "<text>"
  <kokoro-model-dir>  Kokoro model directory (for example ~/feasibility/models/kokoro-int8-multi-lang-v1_0)
  <iris-listen-bin>   listener to test (default ~/.local/bin/iris-listen)

Reads the speech models from $M (default ~/feasibility/models), including silero_vad.onnx.
Needs ffmpeg on PATH. Exits 0 when every case passes, 1 otherwise.
USAGE
}

case "${1:-}" in
  -h | --help)
    usage
    exit 0
    ;;
esac
if [ $# -lt 2 ] || [ $# -gt 3 ]; then
  usage >&2
  exit 2
fi
tts=$1
kokoro=$2
listen=${3:-$HOME/.local/bin/iris-listen}
M=${M:-$HOME/feasibility/models}
keywords=$(dirname "$0")/keywords-iris.txt
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
fails=0

# say <name> <text>: render <text> to $work/<name>.raw (16 kHz mono s16)
say() {
  "$tts" "$kokoro" "$work/$1.wav" 21 2 "$2" >/dev/null 2>&1
  ffmpeg -nostdin -loglevel error -i "$work/$1.wav" -ar 16000 -ac 1 -f s16le "$work/$1.raw"
}

# silence <seconds>: that much digital silence on stdout
silence() { head -c $(($1 * 32000)) /dev/zero; }

# listen_to <case>: run the listener on $work/<case>.in; events in <case>.log, spool in <case>/
listen_to() {
  mkdir -p "$work/$1"
  WAKE_TEXT=1 VAD_MODEL="$M/silero_vad.onnx" DISPATCH_S=1.5 SPOOL_DIR="$work/$1" \
    "$listen" "$M/sherpa-onnx-kws-zipformer-gigaspeech-3.3M-2024-01-01" "$keywords" \
    "$M/sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8" <"$work/$1.in" >"$work/$1.log" 2>/dev/null
}

# check <case> <description> <command...>: report one result
check() {
  local name=$1 what=$2
  shift 2
  if "$@"; then
    echo "PASS $name: $what"
  else
    echo "FAIL $name: $what"
    sed 's/^/    /' "$work/$name.log"
    fails=$((fails + 1))
  fi
}

spooled() { cat "$work/$1"/*.json 2>/dev/null; }

# sessions <case>: how many sessions were spooled
sessions() { find "$work/$1" -name '*.json' | wc -l; }

say wake "Iris, what time is it?"
say first "Iris, turn off the desk lamp."
say second "And the fan too."

# 1. a wake with a command is spooled once, as origin wake, after he stops talking
{ silence 1; cat "$work/wake.raw"; silence 4; } >"$work/wake.in"
listen_to wake
check wake "one session spooled with the command" \
  test "$(sessions wake)" -eq 1
check wake "the session text holds the command" grep -qi "time is it" <(spooled wake)
check wake "the session origin is wake" grep -q '"origin":"wake"' <(spooled wake)

# 2. a short pause inside a request does not split it into two sessions
{ silence 1; cat "$work/first.raw"; silence 1; cat "$work/second.raw"; silence 4; } >"$work/pause.in"
listen_to pause
check pause "one session for both halves" \
  test "$(sessions pause)" -eq 1
check pause "the session holds the second half" grep -qi "fan" <(spooled pause)

# 3. noise without speech is dropped before it is transcribed
ffmpeg -nostdin -loglevel error -f lavfi -i "anoisesrc=color=pink:amplitude=0.3:duration=3" \
  -ar 16000 -ac 1 -f s16le "$work/noise.in"
listen_to noise
check noise "dropped as no speech" grep -q "ignored (no speech)" "$work/noise.log"
check noise "nothing spooled" test -z "$(spooled noise)"

if [ "$fails" -eq 0 ]; then
  echo "smoke test passed"
else
  echo "smoke test: $fails check(s) failed"
  exit 1
fi
