#!/usr/bin/env bash
# Downloads the speech models the voice loop reads, checks each against its sha256 and puts
# it in the model directory. A model that is already there is left alone, so the script can
# be run again at any time. The table of models is deploy/voice/models.tsv.
set -euo pipefail

usage() {
  cat <<'USAGE'
usage: deploy/voice/fetch-models.sh [--dry-run] [--dir DIR] [<model>... | voice | all]
       deploy/voice/fetch-models.sh --list

  voice      the models the listener and the speech server need (the default)
  all        those and the extra ones (speaker embeddings)
  <model>    one or more names from --list
  --dir DIR  the model directory (default: $M, else ~/.local/share/iris/models, which is
             what the units read)
  --dry-run  print what would be downloaded, download nothing
  --list     list the models with their size and whether each is installed
  --help     show this text

Needs curl, sha256sum and tar with bzip2. A download that does not match its sha256 is
deleted and the script stops with exit status 1.
USAGE
}

here="$(cd "$(dirname "$0")" && pwd)"
manifest="${IRIS_MODELS_MANIFEST:-$here/models.tsv}"
base="${IRIS_MODELS_URL:-https://github.com/k2-fsa/sherpa-onnx/releases/download}"
dir="${M:-$HOME/.local/share/iris/models}"
dry=false
list=false
wanted=()

while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) dry=true ;;
    --list) list=true ;;
    --dir)
      [ $# -ge 2 ] || { echo "fetch-models: --dir needs a directory" >&2; exit 2; }
      dir="$2"
      shift
      ;;
    --help | -h) usage; exit 0 ;;
    -*) echo "fetch-models: unknown option $1" >&2; usage >&2; exit 2 ;;
    *) wanted+=("$1") ;;
  esac
  shift
done
[ "${#wanted[@]}" -gt 0 ] || wanted=(voice)
[ -f "$manifest" ] || { echo "fetch-models: no model table at $manifest" >&2; exit 1; }

# The rows of the table, comments and blank lines dropped.
rows() { grep -vE '^(#|[[:space:]]*$)' "$manifest"; }

# True when the row named $1 with need $2 is selected by the arguments.
selected() {
  local name=$1 need=$2 want
  for want in "${wanted[@]}"; do
    case "$want" in
      all) return 0 ;;
      voice) [ "$need" = voice ] && return 0 ;;
      "$name") return 0 ;;
    esac
  done
  return 1
}

known="$(rows | cut -f1 | paste -sd' ')"
for want in "${wanted[@]}"; do
  case " voice all $known " in
    *" $want "*) ;;
    *) echo "fetch-models: unknown model '$want' (known: $known, voice, all)" >&2; exit 2 ;;
  esac
done

if $list; then
  while IFS=$'\t' read -r name need marker _kind _path _sha megabytes what; do
    state=missing
    [ -e "$dir/$marker" ] && state=installed
    printf '%-9s %-6s %4s MB  %-9s %s\n' "$name" "$need" "$megabytes" "$state" "$what"
  done < <(rows)
  exit 0
fi

for tool in curl sha256sum tar; do
  command -v "$tool" >/dev/null || { echo "fetch-models: $tool is not installed" >&2; exit 1; }
done

fetch() {
  local name=$1 marker=$2 kind=$3 path=$4 sha=$5 megabytes=$6
  local url="$base/$path" tmp
  case "$path" in
    https://*) url=$path ;;
    http://*)
      echo "fetch-models: $name: a full URL in the table must be https" >&2
      return 1
      ;;
  esac
  if [ -e "$dir/$marker" ]; then
    echo "present    $name ($dir/$marker)"
    return 0
  fi
  if $dry; then
    echo "would get  $name: $url ($megabytes MB) into $dir"
    return 0
  fi
  mkdir -p "$dir"
  tmp="$(mktemp "$dir/.fetch-$name.XXXXXX")"
  echo "getting    $name: $url ($megabytes MB)"
  if ! curl -fL --retry 3 --retry-delay 2 -o "$tmp" "$url"; then
    rm -f "$tmp"
    echo "fetch-models: the download of $name failed" >&2
    return 1
  fi
  if ! echo "$sha  $tmp" | sha256sum -c - >/dev/null 2>&1; then
    rm -f "$tmp"
    echo "fetch-models: $name does not match its sha256; nothing was installed" >&2
    return 1
  fi
  case "$kind" in
    tar)
      tar -xjf "$tmp" -C "$dir"
      rm -f "$tmp"
      [ -e "$dir/$marker" ] || { echo "fetch-models: $name unpacked without $marker" >&2; return 1; }
      ;;
    file)
      chmod 0644 "$tmp"
      mv "$tmp" "$dir/$marker"
      ;;
    *)
      rm -f "$tmp"
      echo "fetch-models: $name has the unknown kind '$kind'" >&2
      return 1
      ;;
  esac
  echo "installed  $name ($dir/$marker)"
}

while IFS=$'\t' read -r name need marker kind path sha megabytes _what; do
  selected "$name" "$need" || continue
  fetch "$name" "$marker" "$kind" "$path" "$sha" "$megabytes"
done < <(rows)
