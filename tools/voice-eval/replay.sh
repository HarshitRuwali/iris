#!/usr/bin/env bash
# Replay a recorded take through the real iris-listen binary with nothing wired to act, so
# tools/voice-eval/score.py can judge the listener's events against a ground-truth script.
#
# Usage: tools/voice-eval/replay.sh [--help] <in.wav> <outdir>
#        tools/voice-eval/replay.sh --print-config
#
# The listener runs under `env -i` with the unit's settings (below) and with no ACK_WAV,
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
# The unit is the single source of the settings. They are read from the repository's copy
# of deploy/voice/iris-listen.service (override the file with IRIS_LISTEN_UNIT) by
# replay_config.py next to this script:
#   * every Environment=NAME=value line (%h is $HOME), except the ones listed below;
#   * the listener binary, the keyword spotter directory, the keywords file and the
#     Parakeet model directory named on the ExecStart line ($M is the unit's M=).
# So a new model or vocabulary, HOTWORDS_SCORE or any other tuning value in the unit is
# what the replay measures, with nothing copied here. `--print-config` prints every
# setting with where it came from (unit, environment or replay-only) and what is not
# passed, and needs neither a WAV nor the models.
#
# An environment variable of the same name overrides the unit's value, for the settings
# that are passed: IRIS_LISTEN_BIN, KWS_DIR, KEYWORDS_FILE, PARAKEET_DIR, VAD_MODEL,
# HOTWORDS_FILE, BPE_VOCAB, HOTWORDS_SCORE, DISPATCH_S and the rest. MODELS (default: the
# unit's M=) moves the model directory and every unit path under it.
#
# Deliberately not passed from the unit, so the replay stays off the live system:
#   M             only a shell variable of the ExecStart line
#   SRC           the microphone source (the audio comes from the WAV)
#   SAVE_DIR      wake samples would land in the live data directory
#   MISS_DIR      missed-wake clips would land in the live data directory
#   ACK_WAV       the acknowledgement sound would play
#   ACK_SINK      audio would play on the live speakers
#   SPOOL_DIR     replaced by <outdir>/spool
# and by name pattern, whatever a later unit adds: *_DIR *_WAV *_SINK *_CMD *_BIN *_ROOT
# CORPUS_* ENROLL_* COHORT_* (they write or act on the live machine). The replay sets
# WAKE_DEBUG=1, DUCK=0 and MIC_SILENT_S=0 itself, whatever the unit says.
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

here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
unit_file=${IRIS_LISTEN_UNIT:-$here/../../deploy/voice/iris-listen.service}

# config <outdir>: the resolved settings, one record per line: "set", NAME, VALUE, SOURCE or
# "skip", NAME, REASON, separated by U+001F (replay_config.py explains each).
config() {
  python3 -I "$here/replay_config.py" "$unit_file" "$@"
}

print_config() {
  local kind name value source
  echo "unit file: $unit_file"
  echo "settings passed to the listener (NAME=value (source)):"
  config | while IFS=$'\x1f' read -r kind name value source; do
    if [ "$kind" = set ]; then echo "  $name=$value ($source)"; fi
  done
  echo "unit variables not passed:"
  config | while IFS=$'\x1f' read -r kind name value source; do
    if [ "$kind" = skip ]; then echo "  $name: $value"; fi
  done
  return 0
}

case "${1:-}" in
  -h | --help)
    usage
    exit 0
    ;;
  --print-config)
    [ "$#" -eq 1 ] || {
      usage >&2
      exit 2
    }
    config >/dev/null || exit 2
    print_config
    exit 0
    ;;
esac
[ "$#" -eq 2 ] || {
  usage >&2
  exit 2
}
wav=$1
outdir=$2

declare -A cfg=()
while IFS=$'\x1f' read -r kind name value _; do
  if [ "$kind" = set ]; then cfg[$name]=$value; fi
done < <(config "$outdir") || exit 2
[ "${#cfg[@]}" -gt 0 ] || die "no settings read from $unit_file"

bin=${cfg[IRIS_LISTEN_BIN]}
kws_dir=${cfg[KWS_DIR]}
parakeet_dir=${cfg[PARAKEET_DIR]}
keywords=${cfg[KEYWORDS_FILE]}

[ -f "$wav" ] || die "no such WAV: $wav"
[ -x "$bin" ] || die "listener binary not found or not executable: $bin (set IRIS_LISTEN_BIN)"
for d in "$kws_dir" "$parakeet_dir"; do
  [ -d "$d" ] || die "model directory not found: $d (set MODELS, KWS_DIR or PARAKEET_DIR)"
done
for name in KEYWORDS_FILE VAD_MODEL HOTWORDS_FILE BPE_VOCAB; do
  f=${cfg[$name]:-}
  [ -z "$f" ] || [ -f "$f" ] || die "file not found: $f (set $name)"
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

# The listener's environment: the settings above, minus the ones that only locate the binary
# and the model directories (they are its arguments).
env_args=(PATH=/usr/bin:/bin "HOME=$HOME")
for name in "${!cfg[@]}"; do
  case "$name" in
    IRIS_LISTEN_BIN | KWS_DIR | KEYWORDS_FILE | PARAKEET_DIR) ;;
    *) env_args+=("$name=${cfg[$name]}") ;;
  esac
done

# Low priority: this competes with the live listener on the same machine.
sched=(nice -n 15)
if command -v ionice >/dev/null 2>&1; then
  sched=(ionice -c3 nice -n 15)
fi

umask 077
mkdir -p "$outdir/spool"
chmod 0700 "$outdir" "$outdir/spool"

echo "replay.sh: replaying $(basename "$wav") into $outdir" >&2
tail -c +45 "$wav" | "${sched[@]}" env -i "${env_args[@]}" \
  "$bin" "$kws_dir" "$keywords" "$parakeet_dir" \
  >"$outdir/events.log" 2>"$outdir/stderr.log"

echo "replay.sh: done: $(wc -l <"$outdir/events.log") event lines in $outdir/events.log" >&2
