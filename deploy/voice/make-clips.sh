#!/usr/bin/env bash
# Regenerate the spoken clips Iris plays: short acknowledgements after a bare wake
# phrase (ack/), "on it" clips while Hermes works (working/) and one clip per kind of
# work, played when a run starts a tool of that kind (progress/).
#
# Each clip is rendered with the Kokoro text-to-speech binary, trimmed of leading and
# trailing silence with ffmpeg, and written to a temporary directory next to the target.
# The old clips are replaced only after every clip has rendered.
set -euo pipefail

usage() {
  cat <<'USAGE'
usage: deploy/voice/make-clips.sh [--dry-run] <tts-bin> <kokoro-model-dir>
       deploy/voice/make-clips.sh --help

  <tts-bin>           Kokoro TTS binary, called as: <tts-bin> <model-dir> <out.wav> 21 4 "<text>"
  <kokoro-model-dir>  Kokoro model directory (for example ~/Developer/feasibility/models/kokoro-multi-lang-v1_0)
  --dry-run           print the plan and every command, render nothing

The phrases are the lines of services/iris-voice-relay/phrases/ack.txt, working.txt and
progress.txt. ack.txt and working.txt hold one phrase per line; progress.txt holds one
"kind|Spoken text." line per kind of work, and its clip is named for the kind.
Writes ack/*.wav, working/*.wav and progress/<kind>.wav under $IRIS_DATA_DIR (default
~/.local/share/iris). Needs ffmpeg on PATH.
USAGE
}

dry=0
args=()
for arg in "$@"; do
  case "$arg" in
    --dry-run) dry=1 ;;
    -h | --help)
      usage
      exit 0
      ;;
    -*)
      echo "unknown option: $arg" >&2
      usage >&2
      exit 2
      ;;
    *) args+=("$arg") ;;
  esac
done
if [ "${#args[@]}" -ne 2 ]; then
  usage >&2
  exit 2
fi
tts="${args[0]}"
model="${args[1]}"
data="${IRIS_DATA_DIR:-$HOME/.local/share/iris}"

# The phrases belong to the relay (one per line): services/iris-voice-relay/phrases/.
phrases="$(cd "$(dirname "$(readlink -f "$0")")/../.." && pwd)/services/iris-voice-relay/phrases"
# Blank and whitespace-only lines are skipped and a trailing CR is dropped; the relay test
# reads the phrase files by the same rule.
read_phrases() {
  local kind="$1" line
  texts=()
  [ -s "$phrases/$kind.txt" ] || {
    echo "missing or empty phrase file: $phrases/$kind.txt" >&2
    exit 1
  }
  while IFS= read -r line || [ -n "$line" ]; do
    line="${line%$'\r'}"
    [[ "$line" =~ [^[:space:]] ]] && texts+=("$line")
  done <"$phrases/$kind.txt"
  [ "${#texts[@]}" -gt 0 ] || {
    echo "missing or empty phrase file: $phrases/$kind.txt" >&2
    exit 1
  }
}
read_phrases ack
ack_texts=("${texts[@]}")
read_phrases working
working_texts=("${texts[@]}")
# progress.txt lines are kind|text: the kind (lowercase letters and underscores) names the
# clip, the text is spoken. Same blank-line rule as above; anything else is an error.
read_phrases progress
progress_kinds=()
progress_texts=()
for line in "${texts[@]}"; do
  kind="${line%%|*}"
  text="${line#*|}"
  [[ "$kind" =~ ^[a-z_]+$ && "$line" == *"|"* && "$text" != *"|"* && "$text" =~ [^[:space:]] ]] || {
    echo "bad line in $phrases/progress.txt (want kind|Spoken text.): $line" >&2
    exit 1
  }
  progress_kinds+=("$kind")
  progress_texts+=("$text")
done
trim="silenceremove=start_periods=1:start_threshold=-45dB,areverse,silenceremove=start_periods=1:start_threshold=-45dB,areverse"

# Print the command in --dry-run, run it otherwise.
run() {
  if [ "$dry" -eq 1 ]; then
    echo "+ $*"
  else
    "$@"
  fi
}

# "What's up?" -> "whats-up": the clip's file name.
slug() {
  printf '%s' "$1" | tr '[:upper:]' '[:lower:]' | tr -d "'" | tr -cs 'a-z0-9' '-' | sed 's/^-//; s/-$//'
}

# render <dir> <text> <tmp-dir> [name]: speak the text, then trim the silence around it.
# The clip is <tmp-dir>/<dir>/<name>.wav; the name defaults to the slug of the text.
render() {
  local kind="$1" text="$2" tmp="$3" out raw
  out="$tmp/$kind/${4:-$(slug "$text")}.wav"
  raw="$tmp/raw.wav"
  run "$tts" "$model" "$raw" 21 4 "$text" || fail "$text"
  run ffmpeg -y -loglevel error -i "$raw" -af "$trim" -c:a pcm_s16le \
    -fflags +bitexact -flags:a +bitexact "$out" || fail "$text"
}

# Stop without touching the existing clips.
fail() {
  echo "failed to render \"$1\"; the existing clips were left in place" >&2
  exit 1
}

# swap <new-dir> <target-dir>: replace the target with the new directory.
swap() {
  run rm -rf "$2.old"
  if [ -d "$2" ]; then
    run mv "$2" "$2.old"
  fi
  run mv "$1" "$2"
  run rm -rf "$2.old"
}

if [ "$dry" -eq 0 ]; then
  command -v ffmpeg >/dev/null 2>&1 || {
    echo "missing required command: ffmpeg" >&2
    exit 1
  }
  [ -x "$tts" ] || {
    echo "not executable: $tts" >&2
    exit 1
  }
  [ -d "$model" ] || {
    echo "not a directory: $model" >&2
    exit 1
  }
  mkdir -p "$data"
  tmp="$(mktemp -d "$data/.clips.XXXXXX")"
  trap 'rm -rf "$tmp"' EXIT
else
  tmp="$data/.clips.XXXXXX"
fi

run mkdir -p "$tmp/ack" "$tmp/working" "$tmp/progress"
for text in "${ack_texts[@]}"; do
  render ack "$text" "$tmp"
done
for text in "${working_texts[@]}"; do
  render working "$text" "$tmp"
done
for i in "${!progress_kinds[@]}"; do
  render progress "${progress_texts[$i]}" "$tmp" "${progress_kinds[$i]}"
done

# Every clip rendered (set -e stops the script otherwise): swap all three sets in.
swap "$tmp/ack" "$data/ack"
swap "$tmp/working" "$data/working"
swap "$tmp/progress" "$data/progress"
run sync
echo "Clips written to $data/ack, $data/working and $data/progress."
