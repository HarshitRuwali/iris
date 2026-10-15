#!/usr/bin/env bash
# A0-T6: docs must not drift from the repo.
# - every repo-relative path named in backticks in docs/*.md and README.md exists
# - every relative markdown link resolves
# - every script under tests/ named in a doc exists and is executable
# - A4-S3: every bin and python image has a Containerfile, a compose service and a
#   CI matrix entry; every compose variable is in compose.env.example and in the
#   deploy README table; every published port binds 127.0.0.1; every .sh named
#   in a doc is executable
set -u
cd "$(dirname "$0")/.." || exit 1
fail=0
for f in README.md deploy/README.md docs/*.md; do
  [ -f "$f" ] || continue
  # repo-relative paths in backticks: start with a known top-level dir and contain a slash or a dot
  # shellcheck disable=SC2016  # the backticks are the search pattern, not expansion
  grep -oE '`(policy|docs|tests|hermes|deploy|crates|bins|python)/[A-Za-z0-9_./-]+`' "$f" | tr -d '`' | sort -u | while read -r p; do
    p="${p%/}"
    if [ ! -e "$p" ]; then echo "MISSING path in $f: $p"; exit 1; fi
  done || fail=1
  grep -oE '\]\(([^)#:]+)(#[^)]*)?\)' "$f" | sed -E 's/^\]\(//; s/\)$//; s/#.*//' | grep -v '^$' | sort -u | while read -r l; do
    case "$l" in http*|mailto*) continue;; esac
    if [ ! -e "$(dirname "$f")/$l" ] && [ ! -e "$l" ]; then echo "BROKEN link in $f: $l"; exit 1; fi
  done || fail=1
done

# Scripts named in backticks must be executable.
for f in README.md deploy/README.md docs/*.md; do
  [ -f "$f" ] || continue
  # shellcheck disable=SC2016
  grep -oE '`(tests|deploy)/[A-Za-z0-9_./-]+\.sh`' "$f" | tr -d '`' | sort -u | while read -r p; do
    if [ ! -x "$p" ]; then echo "NOT EXECUTABLE (named in $f): $p"; exit 1; fi
  done || fail=1
done

# The voice-loop doc names every environment variable the listener and the relay document
# in their own source, and the runbook path that deploy/voice/install.sh writes. The install
# step is checked by what `install.sh --dry-run` would run (it needs no cargo or systemctl),
# not by a grep that its usage text alone would satisfy.
voice_doc=docs/voice-loop.md
# shellcheck disable=SC2016  # the backticks are the search pattern, not expansion
listen_vars="$(grep -oE '^//! \| `[A-Z_]+`' crates/iris-listen/src/main.rs | grep -oE '[A-Z_]+')"
relay_vars="$(sed -n '/^Environment variables/,/^Secrets/p' python/voice-relay/iris_voice_relay.py | grep -oE '^  [A-Z][A-Z_]+' | tr -d ' ')"
for v in $listen_vars $relay_vars; do
  grep -qF "\`$v\`" "$voice_doc" || { echo "MISSING from $voice_doc: $v"; fail=1; }
done
[ -n "$listen_vars" ] && [ -n "$relay_vars" ] || { echo "voice-loop check found no environment variables to compare"; fail=1; }
grep -qF '.hermes/docs/voice-loop.md' "$voice_doc" || { echo "MISSING runbook path .hermes/docs/voice-loop.md in $voice_doc"; fail=1; }
install_home="$(mktemp -d)"
install_plan="$(HOME="$install_home" bash deploy/voice/install.sh --dry-run 2>&1)" || { echo "deploy/voice/install.sh --dry-run failed"; fail=1; }
runbook_target="$install_home/.hermes/docs/voice-loop.md"
rm -rf "$install_home"
# The plan must copy docs/voice-loop.md, and the file it writes (or the mv that follows it)
# must end up at ~/.hermes/docs/voice-loop.md.
printf '%s\n' "$install_plan" | awk -v target="$runbook_target" '
  /^\+ install / && index($0, " docs/voice-loop.md ") { dest = $NF }
  /^\+ mv / { moved[$(NF - 1)] = $NF }
  END { exit !(dest != "" && (dest == target || moved[dest] == target)) }
' || { echo "deploy/voice/install.sh does not install docs/voice-loop.md to ~/.hermes/docs/voice-loop.md"; fail=1; }

# Images: one Containerfile, compose service and CI matrix entry per runtime component.
compose=deploy/compose.yaml
ci=.github/workflows/ci.yml
components=""
for d in bins/*/; do components="$components $(basename "$d")"; done
components="$components speaker-id"
for c in $components; do
  [ -f "deploy/images/$c/Containerfile" ] || { echo "MISSING deploy/images/$c/Containerfile"; fail=1; }
  grep -qE "^  $c:\$" "$compose" || { echo "MISSING compose service: $c"; fail=1; }
  grep -qF "deploy/images/$c/Containerfile" "$compose" || { echo "compose does not build $c from its Containerfile"; fail=1; }
  grep -E '^        bin: ' "$ci" | grep -qE "(\[| )${c}(,|\])" || { echo "MISSING from CI image matrix: $c"; fail=1; }
  # Every bin gets the strict size/static check; only the python image may opt out.
  if [ "$c" != speaker-id ] && grep -E 'python: true' "$ci" | grep -qF "bin: $c,"; then
    echo "CI matrix marks $c python: true, which skips the strict image check"; fail=1
  fi
done

# Every compose variable is documented in the env example and the deploy README.
# shellcheck disable=SC2016  # the pattern is literal
for v in $(grep -oE '\$\{[A-Z_]+' "$compose" | tr -d '${' | sort -u); do
  grep -qE "^$v=" deploy/compose.env.example || { echo "MISSING from compose.env.example: $v"; fail=1; }
  grep -qF "\`$v\`" deploy/README.md || { echo "MISSING from deploy/README.md: $v"; fail=1; }
done

# Published ports bind loopback only: every list item under a `ports:` key.
bad_ports="$(awk '/^ +ports:/ {inp=1; next} inp && /^ +- / {print; next} {inp=0}' "$compose" | grep -vE '127\.0\.0\.1:' || true)"
if [ -n "$bad_ports" ]; then
  echo "compose publishes a port not bound to 127.0.0.1: $bad_ports"; fail=1
fi

# No host networking; flow-style ports lists must also bind loopback.
if grep -qE '^\s*network_mode:\s*"?host' "$compose"; then
  echo "compose uses network_mode: host"; fail=1
fi
bad_flow="$(grep -E '^\s+ports:\s*\[.+\]' "$compose" | grep -vE '127\.0\.0\.1:' || true)"
if [ -n "$bad_flow" ]; then
  echo "compose flow-style ports not bound to 127.0.0.1: $bad_flow"; fail=1
fi

# Defaults written in compose must match compose.env.example.
# shellcheck disable=SC2016  # the pattern is literal
for pair in $(grep -oE '\$\{[A-Z_]+:-[^}]*\}' "$compose" | tr -d '${}' | sed 's/:-/=/' | sort -u); do
  grep -qxF "$pair" deploy/compose.env.example || { echo "compose default differs from compose.env.example: $pair"; fail=1; }
done

# Variables the irisd binary reads must be documented.
mapfile -t irisd_vars < <(grep -ohE 'IRISD_[A-Z_]+' bins/irisd/src/main.rs | sort -u)
for v in "${irisd_vars[@]}"; do
  grep -qF "\`$v\`" deploy/README.md || { echo "MISSING from deploy/README.md: $v"; fail=1; }
  grep -qF "$v" deploy/compose.env.example || { echo "MISSING from compose.env.example: $v"; fail=1; }
done
exit $fail
