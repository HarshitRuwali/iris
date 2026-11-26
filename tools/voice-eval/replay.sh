#!/usr/bin/env bash
# Replay a recorded take through the real iris-listen binary with nothing wired to act, so
# tools/voice-eval/score.py can judge the listener's events against a ground-truth script.
#
# Usage: tools/voice-eval/replay.sh [--help] <in.wav> <outdir>
#
# The listener runs under `env -i` with only the settings below, and with no ACK_WAV,
# ACK_SINK, SAVE_DIR or MISS_DIR: nothing plays, nothing is saved outside <outdir>, and the
# relay, the music and the microphone are not touched. stdin is the WAV minus its 44-byte
# header (s16le mono 16 kHz PCM). Needs no systemd unit and restarts nothing.
#
# Output (<outdir> is created mode 0700):
#   events.log   the listener's stdout, one event per line (WAKE_DEBUG=1 adds the text of
#                ignored utterances; t= is audio time)
#   stderr.log   the listener's stderr
#   spool/       one <ms>.json per session (text, origin, wake, intent)
#
# Paths come from the environment; the defaults match deploy/voice/iris-listen.service:
#   IRIS_LISTEN_BIN  listener binary             (~/.local/bin/iris-listen)
#   MODELS           speech model directory      (~/Developer/feasibility/models)
#   KWS_DIR          keyword spotter directory   ($MODELS/sherpa-onnx-kws-zipformer-zh-en-3M-2025-12-20)
#   PARAKEET_DIR     Parakeet model directory    ($MODELS/sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8)
#   VAD_MODEL        silero_vad.onnx             ($MODELS/silero_vad.onnx)
#   KEYWORDS_FILE    keyword spotter keywords    (~/.local/share/iris/keywords-iris.txt)
#   HOTWORDS_FILE    Parakeet hotwords           (~/.local/share/iris/hotwords-iris.txt)
#   BPE_VOCAB        Parakeet BPE vocabulary     (~/.local/share/iris/parakeet-tdt-0.6b-v3.bpe.vocab)
#   IRIS_LISTEN_UNIT installed unit compared with the copied values below
#                    (~/.config/systemd/user/iris-listen.service)
#
# Unit values copied by hand from deploy/voice/iris-listen.service (the Environment= lines):
#   WAKE_TEXT=1  KWS_MODE=shadow  DISPATCH_S=0.6  HEARD_MAX_WORDS=6  HEARD_MAX_S=4.0
# They are set once in the `unit_*` variables below. Before the replay starts, they are
# compared with the installed unit; a difference prints a warning and the replay still runs
# (with the copied values, so it no longer matches the live listener), so update the variables
# when the unit changes. Deliberately different from the unit: DUCK=0, MIC_SILENT_S=0, WAKE_DEBUG=1, and no
# ACK_WAV, ACK_SINK, SAVE_DIR, MISS_DIR or SRC.
#
# The listener runs at nice 15 and, when ionice exists, in the idle I/O class, because the
# replay competes with the live listener for this machine's CPU.
#
# Differences from the live listener, which show up in the score:
#   * No ACK_WAV: a bare wake ("Iris." then a pause) plays no acknowledgement, so the
#     bare-wake flow is not the live one.
#   * No relay: no follow window opens after a spoken reply, so a follow-up is never taken
#     as one, and the intents are only scored offline by score.py, never executed.
set -euo pipefail

usage() {
  sed -n '2,/^set -euo/p' "$0" | sed '$d' | sed 's/^# \{0,1\}//'
}

die() {
  echo "replay.sh: $*" >&2
  exit 2
}

case "${1:-}" in
  -h | --help)
    usage
    exit 0
    ;;
esac
[ "$#" -eq 2 ] || {
  usage >&2
  exit 2
}
wav=$1
outdir=$2

data=${XDG_DATA_HOME:-$HOME/.local/share}/iris
bin=${IRIS_LISTEN_BIN:-$HOME/.local/bin/iris-listen}
models=${MODELS:-$HOME/Developer/feasibility/models}
kws_dir=${KWS_DIR:-$models/sherpa-onnx-kws-zipformer-zh-en-3M-2025-12-20}
parakeet_dir=${PARAKEET_DIR:-$models/sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8}
vad_model=${VAD_MODEL:-$models/silero_vad.onnx}
keywords=${KEYWORDS_FILE:-$data/keywords-iris.txt}
hotwords=${HOTWORDS_FILE:-$data/hotwords-iris.txt}
bpe_vocab=${BPE_VOCAB:-$data/parakeet-tdt-0.6b-v3.bpe.vocab}
unit_file=${IRIS_LISTEN_UNIT:-$HOME/.config/systemd/user/iris-listen.service}

# Copied by hand from deploy/voice/iris-listen.service (see the header).
unit_wake_text=1
unit_kws_mode=shadow
unit_dispatch_s=0.6
unit_heard_max_words=6
unit_heard_max_s=4.0

[ -f "$wav" ] || die "no such WAV: $wav"
[ -x "$bin" ] || die "listener binary not found or not executable: $bin (set IRIS_LISTEN_BIN)"
for d in "$kws_dir" "$parakeet_dir"; do
  [ -d "$d" ] || die "model directory not found: $d (set MODELS, KWS_DIR or PARAKEET_DIR)"
done
for f in "$vad_model" "$keywords" "$hotwords" "$bpe_vocab"; do
  [ -f "$f" ] || die "file not found: $f (set VAD_MODEL, KEYWORDS_FILE, HOTWORDS_FILE or BPE_VOCAB)"
done

# The WAV must be 16 kHz mono 16-bit PCM with a plain 44-byte header; the listener reads raw
# samples and would otherwise decode garbage without saying so.
[ "$(head -c 4 "$wav")" = RIFF ] || die "not a RIFF WAV: $wav"
fmt=$(python3 -I - "$wav" <<'PY'
import struct
import sys

with open(sys.argv[1], "rb") as f:
    h = f.read(44)
_, _, _, _, _, fmt, ch, rate, _, _, bits = struct.unpack("<4sI4s4sIHHIIHH", h[:36])
data = h[36:40]
print(f"{fmt} {ch} {rate} {bits} {data.decode('latin-1')}")
PY
)
[ "$fmt" = "1 1 16000 16 data" ] ||
  die "WAV must be PCM mono 16000 Hz 16-bit with a 44-byte header (got: fmt channels rate bits chunk = $fmt)"

# Warn (never fail) when a value copied from the unit differs from the installed unit.
warn_unit_drift() {
  local pair key want have
  if [ ! -r "$unit_file" ]; then
    echo "replay.sh: warning: installed unit not found, so the copied unit values were not checked: $unit_file" >&2
    return 0
  fi
  for pair in "WAKE_TEXT=$unit_wake_text" "KWS_MODE=$unit_kws_mode" "DISPATCH_S=$unit_dispatch_s" \
    "HEARD_MAX_WORDS=$unit_heard_max_words" "HEARD_MAX_S=$unit_heard_max_s"; do
    key=${pair%%=*}
    want=${pair#*=}
    have=$(sed -nE "s/^Environment=\"?$key=([^\"]*)\"?\$/\1/p" "$unit_file" | head -n 1)
    if [ -z "$have" ]; then
      echo "replay.sh: warning: $key is not set in $unit_file; replay uses $want" >&2
    elif [ "$have" != "$want" ]; then
      echo "replay.sh: warning: $key is $have in $unit_file but replay.sh uses $want; update unit_* in replay.sh" >&2
    fi
  done
}
warn_unit_drift

# Low priority: this competes with the live listener on the same machine.
sched=(nice -n 15)
if command -v ionice >/dev/null 2>&1; then
  sched=(ionice -c3 nice -n 15)
fi

umask 077
mkdir -p "$outdir/spool"
chmod 0700 "$outdir" "$outdir/spool"

echo "replay.sh: replaying $(basename "$wav") into $outdir" >&2
tail -c +45 "$wav" | "${sched[@]}" env -i \
  PATH=/usr/bin:/bin \
  HOME="$HOME" \
  WAKE_TEXT="$unit_wake_text" WAKE_DEBUG=1 \
  SPOOL_DIR="$outdir/spool" \
  DUCK=0 MIC_SILENT_S=0 KWS_MODE="$unit_kws_mode" \
  VAD_MODEL="$vad_model" HOTWORDS_FILE="$hotwords" BPE_VOCAB="$bpe_vocab" \
  DISPATCH_S="$unit_dispatch_s" HEARD_MAX_WORDS="$unit_heard_max_words" HEARD_MAX_S="$unit_heard_max_s" \
  "$bin" "$kws_dir" "$keywords" "$parakeet_dir" \
  >"$outdir/events.log" 2>"$outdir/stderr.log"

echo "replay.sh: done: $(wc -l <"$outdir/events.log") event lines in $outdir/events.log" >&2
