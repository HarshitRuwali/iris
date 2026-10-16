#!/usr/bin/env bash
# A4-T4: a Rust image must be under 30 MB, its binary must be static, and the
# container must start and exit 0.
# Usage: deploy/containers/images/check-image.sh IMAGE BINARY
#   e.g. deploy/containers/images/check-image.sh iris/irisd:dev irisd
# Needs docker and ldd on the machine running it (the CI runner has both).
set -euo pipefail

image="${1:?usage: check-image.sh IMAGE BINARY}"
bin="${2:?usage: check-image.sh IMAGE BINARY}"
max_bytes=30000000

size="$(docker image inspect --format '{{.Size}}' "$image")"
echo "$image size: $size bytes (limit $max_bytes)"
if [ "$size" -ge "$max_bytes" ]; then
  echo "FAIL: $image is $size bytes, limit is $max_bytes" >&2
  exit 1
fi

workdir="$(mktemp -d)"
cid="$(docker create "$image")"
trap 'docker rm -f "$cid" >/dev/null; rm -rf "$workdir"' EXIT
docker cp "$cid:/$bin" "$workdir/$bin"
ldd_out="$(ldd "$workdir/$bin" 2>&1 || true)"
echo "ldd $bin: $ldd_out"
if ! grep -qE 'statically linked|not a dynamic executable' <<<"$ldd_out"; then
  echo "FAIL: $bin in $image is not statically linked" >&2
  exit 1
fi

docker run --rm "$image"
echo "OK: $image"
