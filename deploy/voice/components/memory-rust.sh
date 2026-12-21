# shellcheck shell=bash disable=SC2034,SC2154  # fields and variables are shared with install.sh, which sources this file
# The Rust iris-memory, installed beside the Python one as iris-memory-rs. Nothing runs it until a
# unit is pointed at it (see services/iris-memory/README.md). Sourced by deploy/voice/install.sh; the
# format is in deploy/voice/components/README.md.
summary="iris-memory in Rust, as iris-memory-rs beside the Python one (no unit uses it)"
cargo=(iris-memory)
files=(
  "0755 @target/release/iris-memory bin/iris-memory-rs"
)
