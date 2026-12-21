# shellcheck shell=bash disable=SC2034,SC2154  # fields and variables are shared with install.sh, which sources this file
# The Rust build of iris-judge, installed beside the Python one and switched off. Sourced by
# deploy/voice/install.sh; the format is in deploy/voice/components/README.md.
#
# iris-judge.service runs the Python judge (components/judge.sh) until the drop-in
# deploy/voice/iris-judge-rust.conf points it at this binary; see "The Rust judge" in
# docs/voice/wake-free.md.
summary="iris-judge-rs (the Rust build of the wake-free listening judge; installed, used only after a drop-in)"
cargo=(iris-judge)
files=(
  "0755 @target/release/iris-judge bin/iris-judge-rs"
)
# A new binary restarts the judge only where the drop-in makes the service run it.
if [ -f "$unit_dir/iris-judge.service.d/rust.conf" ]; then
  restart_if_active=(iris-judge.service)
fi

next_steps() {
  cat <<'NEXT'
  Rust judge (off until switched on; see "The Rust judge" in docs/voice/wake-free.md):
    iris-judge-rs bench  (the same benchmark as iris-judge bench)
NEXT
}
