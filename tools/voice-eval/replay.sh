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

umask 077
mkdir -p "$outdir/spool"
chmod 0700 "$outdir" "$outdir/spool"

echo "replay.sh: replaying $(basename "$wav") into $outdir" >&2
tail -c +45 "$wav" | env -i \
  PATH=/usr/bin:/bin \
  HOME="$HOME" \
  WAKE_TEXT=1 WAKE_DEBUG=1 \
  SPOOL_DIR="$outdir/spool" \
  DUCK=0 MIC_SILENT_S=0 KWS_MODE=shadow \
  VAD_MODEL="$vad_model" HOTWORDS_FILE="$hotwords" BPE_VOCAB="$bpe_vocab" \
  DISPATCH_S=0.6 HEARD_MAX_WORDS=6 HEARD_MAX_S=4.0 \
  "$bin" "$kws_dir" "$keywords" "$parakeet_dir" \
  >"$outdir/events.log" 2>"$outdir/stderr.log"

echo "replay.sh: done: $(wc -l <"$outdir/events.log") event lines in $outdir/events.log" >&2
