#!/usr/bin/env bash
# Puts the prebuilt sherpa-onnx static library where the build finds it, and exports
# SHERPA_ONNX_LIB_DIR for the later steps. The library is downloaded once per version into
# $CI_SHERPA_DIR/v<version> (default ~/.cache/sherpa-onnx, which the workflow caches); later
# jobs reuse it. Without SHERPA_ONNX_LIB_DIR the sherpa-onnx-sys build script downloads the
# same archive (about 157 MB) into its target directory.
#
# The version is the one pinned in services/iris-listen/Cargo.toml and
# services/iris-tts/Cargo.toml (both must agree). SHERPA_ARCHIVE_URL overrides the download
# location (how this script is tested).
set -euo pipefail
CI_SHERPA_DIR=${CI_SHERPA_DIR:-$HOME/.cache/sherpa-onnx}
cd "$(dirname "$0")/../.."

versions=$(sed -nE 's/^sherpa-onnx = \{ version = "=([0-9.]+)".*/\1/p' \
  services/iris-listen/Cargo.toml services/iris-tts/Cargo.toml | sort -u)
if [[ -z $versions || $versions == *$'\n'* ]]; then
  echo "fetch-sherpa: services/iris-listen and services/iris-tts must pin one sherpa-onnx version, found: ${versions:-none}" >&2
  exit 1
fi
version=$versions
stem=sherpa-onnx-v$version-linux-x64-static-lib
url=${SHERPA_ARCHIVE_URL:-https://github.com/k2-fsa/sherpa-onnx/releases/download/v$version/$stem.tar.bz2}
dest=$CI_SHERPA_DIR/v$version

if [[ ! -d $dest/lib ]]; then
  echo "fetch-sherpa: downloading $url" >&2
  mkdir -p "$CI_SHERPA_DIR"
  tmp=$(mktemp -d "$CI_SHERPA_DIR/.tmp.XXXXXX")
  trap 'rm -rf "$tmp"' EXIT
  curl --proto '=https,file' --tlsv1.2 -fsSL "$url" -o "$tmp/lib.tar.bz2"
  python3 -I - "$tmp/lib.tar.bz2" "$tmp" "$stem" <<'PY'
import sys
import tarfile

archive, out, stem = sys.argv[1:4]
with tarfile.open(archive, "r:bz2") as tar:
    members = [m for m in tar.getmembers() if m.name == stem or m.name.startswith(stem + "/")]
    if not any(m.name == stem + "/lib" for m in members):
        sys.exit(f"fetch-sherpa: {stem}/lib is not in the archive")
    tar.extractall(out, members=members, filter="data")
PY
  # Moved into place whole, so a job that stopped half way never leaves a partial library.
  rm -rf "$dest"
  mv "$tmp/$stem" "$dest"
fi
if [[ -n ${GITHUB_ENV:-} ]]; then
  echo "SHERPA_ONNX_LIB_DIR=$dest/lib" >>"$GITHUB_ENV"
else
  echo "export SHERPA_ONNX_LIB_DIR=$dest/lib"
fi
echo "fetch-sherpa: sherpa-onnx $version at $dest/lib" >&2
