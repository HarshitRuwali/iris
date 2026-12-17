#!/usr/bin/env bash
# Installs the Rust toolchain of rust-toolchain.toml into the cached CARGO_HOME / RUSTUP_HOME
# (set by cache-env.sh) and puts it on PATH for the later steps. Safe to run on every job: an
# installed rustup is reused, and `rustup toolchain install` only downloads when the channel
# ("stable") has a newer release. Needs curl and a C toolchain on the runner.
set -euo pipefail
: "${CARGO_HOME:?run cache-env.sh first}" "${RUSTUP_HOME:?run cache-env.sh first}"
cd "$(dirname "$0")/../.."

export PATH="$CARGO_HOME/bin:$PATH"
if ! command -v rustup >/dev/null 2>&1; then
  init=$(mktemp)
  trap 'rm -f "$init"' EXIT
  curl --proto '=https' --tlsv1.2 -fsSL https://sh.rustup.rs -o "$init"
  sh "$init" -y --no-modify-path --profile minimal --default-toolchain none
fi
# No argument: install what rust-toolchain.toml names (channel and components).
rustup toolchain install --profile minimal --no-self-update
rustc --version
cargo --version
if [[ -n ${GITHUB_PATH:-} ]]; then
  echo "$CARGO_HOME/bin" >>"$GITHUB_PATH"
fi
