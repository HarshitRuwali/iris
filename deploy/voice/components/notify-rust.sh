# shellcheck shell=bash disable=SC2034,SC2154  # fields and variables are shared with install.sh, which sources this file
# The Rust iris-notify, installed beside the Python one as iris-notify-rs. Nothing runs it until a
# unit is pointed at it (see services/iris-notify/README.md). Sourced by deploy/voice/install.sh; the
# format is in deploy/voice/components/README.md.
summary="iris-notify in Rust, as iris-notify-rs beside the Python one (no unit uses it)"
cargo=(iris-notify)
files=(
  "0755 @target/release/iris-notify bin/iris-notify-rs"
)
