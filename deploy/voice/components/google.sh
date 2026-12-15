# shellcheck shell=bash disable=SC2034,SC2154  # fields and variables are shared with install.sh, which sources this file
# Gmail and Google Calendar through Google's hosted MCP servers. Sourced by deploy/voice/install.sh; the
# format is in deploy/voice/components/README.md.
summary="iris-google (Gmail and Calendar through Google's hosted MCP servers, read-only plus event creation)"
cargo=(iris-google)
files=(
  "0755 @target/release/iris-google bin/iris-google"
)

# Nothing is enabled or started here, and no credential is installed: each account is set up by hand,
# and the command creates its own private directory under ~/.config/iris-google at the first sign-in.
next_steps() {
  cat <<'NEXT'
  Google (once per account; the numbered steps are in services/iris-google/README.md):
    iris-google auth --account personal --listen PORT      (read token; PORT is forwarded with ssh -L)
    iris-google check --account personal                   (scopes, then one call to each server)
    iris-google auth --account personal --write --listen PORT   (only if events or tasks should be created)
NEXT
}
