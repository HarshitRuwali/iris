#!/usr/bin/env bash
# End-to-end check of iris-listen with the real models: renders spoken requests with the
# Kokoro TTS binary, pipes them through the listener with the same settings as the unit
# (transcript wake, Silero VAD, DISPATCH_S), and checks what reaches the spool.
#
# The unit tests cover the pure decisions in lib.rs; this covers the wiring in main.rs
# (a session that is heard but never spooled, a pause that splits a request, the end of a long
# request after its follow window ran out, a media command with no wake word, background
# speech that must not wake or chain the follow window, hotword boosting loading, the keyword
# spotter hearing the name, and a name wake surviving KWS_MODE=enforce). It writes only to a
# temporary directory, never to the live spool, and plays nothing.
set -euo pipefail

usage() {
  cat <<'USAGE'
usage: deploy/voice/smoke-test.sh <tts-bin> <kokoro-model-dir> [<iris-listen-bin>]
       deploy/voice/smoke-test.sh --help

  <tts-bin>           Kokoro TTS binary, called as: <tts-bin> <model-dir> <out.wav> 21 2 "<text>"
  <kokoro-model-dir>  Kokoro model directory (for example ~/Developer/feasibility/models/kokoro-int8-multi-lang-v1_0)
  <iris-listen-bin>   listener to test (default ~/.local/bin/iris-listen)

Reads the speech models from $M (default ~/Developer/feasibility/models), including silero_vad.onnx and
Parakeet Unified ($ASR_DIR, default $M/sherpa-onnx-nemo-parakeet-unified-en-0.6b-int8-non-streaming), with
the hotwords and BPE vocabulary committed in services/iris-listen/data/ (the unit's settings). The keyword spotter is $KWS_DIR (default $M/sherpa-onnx-kws-zipformer-zh-en-3M-2025-12-20)
with the keywords in $KEYWORDS (default keywords-iris.txt in services/iris-listen/data/). To test the old
gigaspeech spotter, whose keywords are BPE pieces, set all three: KWS_DIR to its directory,
KWS_STEM=epoch-12-avg-2-chunk-16-left-64 and KEYWORDS to a BPE keywords file.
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
M=${M:-$HOME/Developer/feasibility/models}
data=$(cd "$(dirname "$0")/../.." && pwd)/services/iris-listen/data
kws_dir=${KWS_DIR:-$M/sherpa-onnx-kws-zipformer-zh-en-3M-2025-12-20}
asr_dir=${ASR_DIR:-$M/sherpa-onnx-nemo-parakeet-unified-en-0.6b-int8-non-streaming}
keywords=${KEYWORDS:-$data/keywords-iris.txt}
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

# room.raw: one second of faint white noise (about -54 dBFS, far below the capture trigger),
# the lead-in of the cases that need the keyword spotter to see a room, not digital silence
ffmpeg -nostdin -loglevel error -f lavfi -i "anoisesrc=color=white:amplitude=0.002:duration=1:seed=7" \
  -ar 16000 -ac 1 -f s16le "$work/room.raw"

# listen_to <case> [VAR=value...]: run the listener on $work/<case>.in; events in <case>.log,
# spool in <case>/. The settings are those of iris-listen.service; a VAR=value argument
# overrides one of them for that case only.
listen_to() {
  local name=$1
  shift
  mkdir -p "$work/$name"
  env WAKE_TEXT=1 VAD_MODEL="$M/silero_vad.onnx" DISPATCH_S=1.0 HEARD_MAX_WORDS=6 HEARD_MAX_S=4.0 \
    HOTWORDS_FILE="$data/hotwords-iris.txt" BPE_VOCAB="$data/parakeet-unified-en-0.6b.bpe.vocab" \
    KWS_MODE=shadow SPOOL_DIR="$work/$name" "$@" \
    "$listen" "$kws_dir" "$keywords" \
    "$asr_dir" <"$work/$name.in" >"$work/$name.log" 2>/dev/null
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
say kws "Iris. What time is it?"
say alice "Alice, what time is it?"
say first "Iris, turn off the desk lamp."
say second "And the fan too."
say stop "Stop the song."
say tv "She was supposed to talk about her own picking box at the meeting."
say friday "Friday, what time is it?"
say friday_mid "See you Friday, the report is due then."
say long1 "Iris, send Barker a note that the meeting moved"
say long2 "and that the budget sheet is ready."

# 1. a wake with a command is spooled once, as origin wake, after he stops talking
{ silence 1; cat "$work/wake.raw"; silence 4; } >"$work/wake.in"
listen_to wake
check wake "one session spooled with the command" \
  test "$(sessions wake)" -eq 1
check wake "the session text holds the command" grep -qi "time is it" <(spooled wake)
check wake "the session origin is wake" grep -q '"origin":"wake"' <(spooled wake)
# hotword boosting loaded (greedy decoding would log "HOTWORDS off")
check wake "hotword boosting is on" grep -q '^HOTWORDS on ' "$work/wake.log"

# 1b. KWS_MODE=enforce changes nothing for a name wake
cp "$work/wake.in" "$work/wake_enforce.in"
listen_to wake_enforce KWS_MODE=enforce
check wake_enforce "the name wake still spools one session" test "$(sessions wake_enforce)" -eq 1
check wake_enforce "the session origin is wake" grep -q '"origin":"wake"' <(spooled wake_enforce)
check wake_enforce "no wake was set aside" test -z "$(grep ' ENFORCE ' "$work/wake_enforce.log")"

# 1c. the keyword spotter hears the spoken name: a KWS hit is logged and shadow mode records
# the name wake with kws=yes. The spotter is trained on real recordings and misses a word that
# follows digital silence, so this case starts with a second of faint room noise, not zeros.
{ cat "$work/room.raw"; cat "$work/kws.raw"; silence 4; } >"$work/kws.in"
listen_to kws
check kws "the keyword spotter logs a KWS hit" grep -q ' KWS keyword=' "$work/kws.log"
check kws "shadow mode logs the name wake with a hit" grep -q 'SHADOW name wake kws=yes' "$work/kws.log"
check kws "the name wake still spools one session" test "$(sessions kws)" -eq 1

# 1d. a sound-alike ("Alice") is a weak wake and the spotter does not hear it: shadow mode
# still wakes on it and says kws=no; enforce sets it aside and nothing is spooled
{ cat "$work/room.raw"; cat "$work/alice.raw"; silence 4; } >"$work/alice.in"
cp "$work/alice.in" "$work/alice_enforce.in"
listen_to alice
check alice "shadow mode still wakes on the sound-alike" test "$(sessions alice)" -eq 1
check alice "shadow mode logs a weak wake with no hit" grep -q 'SHADOW weak wake kws=no' "$work/alice.log"
listen_to alice_enforce KWS_MODE=enforce
check alice_enforce "enforce spools nothing" test "$(sessions alice_enforce)" -eq 0
check alice_enforce "enforce logs the weak wake it set aside" grep -q 'ENFORCE weak wake dropped kws=no' "$work/alice_enforce.log"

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

# 4. a short media command needs no wake word: spooled at once, alone, as origin heard
{ silence 1; cat "$work/stop.raw"; silence 4; } >"$work/heard.in"
listen_to heard
check heard "one session spooled" \
  test "$(sessions heard)" -eq 1
check heard "the session origin is heard" grep -q '"origin":"heard"' <(spooled heard)
check heard "the session text holds the command" grep -qi "song" <(spooled heard)
check heard "the HEARD event is logged" grep -q 'HEARD .*origin=heard' "$work/heard.log"

# 5. TV-like speech with no wake word and no media command is dropped
{ silence 1; cat "$work/tv.raw"; silence 4; } >"$work/tv.in"
listen_to tv
check tv "nothing spooled" test "$(sessions tv)" -eq 0

# 6. Friday wakes her like Iris, but only at the start of what he says
{ silence 1; cat "$work/friday.raw"; silence 4; } >"$work/friday.in"
listen_to friday
check friday "one session spooled" test "$(sessions friday)" -eq 1
check friday "the session origin is wake" grep -q '"origin":"wake"' <(spooled friday)
check friday "the session text holds the command" grep -qi "time" <(spooled friday)

# 6a. the spotter has no Friday keyword, so this name wake has no hit: enforce must not mind
cp "$work/friday.in" "$work/friday_enforce.in"
listen_to friday_enforce KWS_MODE=enforce
check friday_enforce "the Friday wake still spools one session" test "$(sessions friday_enforce)" -eq 1
check friday_enforce "the session origin is wake" grep -q '"origin":"wake"' <(spooled friday_enforce)

# 6b. "Friday" inside a sentence is an everyday word: no wake, and not a media command
{ silence 1; cat "$work/friday_mid.raw"; silence 4; } >"$work/friday_mid.in"
listen_to friday_mid
check friday_mid "nothing spooled" test "$(sessions friday_mid)" -eq 0

# 7. a follow-up does not extend the follow window (FOLLOW_S 8 s from the wake): the wake
# opens it, "And the fan too." 5 s later is a follow session, and the TV-like sentence
# 4 s after that is more than 8 s after the wake, so it is dropped. With the window chained
# on follow-ups it would be spooled as a second follow session. The follow session is
# written out 1.0 s after "And the fan too." ends, well before the TV sentence starts, so
# the TV sentence has no open session to join either.
{ silence 1; cat "$work/wake.raw"; silence 5; cat "$work/second.raw"; silence 4; cat "$work/tv.raw"; silence 4; } >"$work/chain.in"
listen_to chain
check chain "two sessions: the wake and its follow-up" test "$(sessions chain)" -eq 2
check chain "the follow-up is spooled as follow" grep -q '"origin":"follow"' <(spooled chain)
check chain "the late background speech is not spooled" test -z "$(spooled chain | grep -i picking)"

# 8. a long request in two phrases with a short pause is one session, origin wake
{ silence 1; cat "$work/long1.raw"; silence 1; cat "$work/long2.raw"; silence 4; } >"$work/long.in"
listen_to long
check long "one session for both phrases" test "$(sessions long)" -eq 1
check long "the session origin is wake" grep -q '"origin":"wake"' <(spooled long)
check long "the session holds the last phrase" grep -qi "budget" <(spooled long)

# 9. the same request when the second phrase starts after the follow window has ended: the
# wake session is still open (DISPATCH_S not yet over), so the phrase still joins it. FOLLOW_S
# 0.5 s and DISPATCH_S 4 s make the order certain: the first phrase ends, 3 s of silence
# follow (the second phrase starts about 2.4 s after the first ended, 1.9 s after the window
# ended, 1.6 s before the dispatch), then 6 s of silence let the session leave.
{ silence 1; cat "$work/long1.raw"; silence 3; cat "$work/long2.raw"; silence 6; } >"$work/late.in"
listen_to late FOLLOW_S=0.5 DISPATCH_S=4.0
check late "one session for both phrases" test "$(sessions late)" -eq 1
check late "the session origin is wake" grep -q '"origin":"wake"' <(spooled late)
check late "the session holds the last phrase" grep -qi "budget" <(spooled late)

if [ "$fails" -eq 0 ]; then
  echo "smoke test passed"
else
  echo "smoke test: $fails check(s) failed"
  exit 1
fi
