#!/usr/bin/env bash
# A0-T6: docs must not drift from the repo.
# - every repo-relative path named in backticks in every tracked README and in docs/*.md
#   exists
# - every relative markdown link resolves
# - every script under tests/ or deploy/ named in a doc exists and is executable
# - A4-S3: every image folder has a Containerfile, a compose service, a CI matrix entry
#   and a source folder in services/ or training/; every folder under services/ is
#   deployed (an image or a systemd unit); every compose variable is in
#   compose.env.example and in the containers README table; every published port binds
#   127.0.0.1
set -u
cd "$(dirname "$0")/.." || exit 1
fail=0
# Tracked top-level directories (not the dot-directories): a backticked path that starts
# with one of them is a repo-relative path.
top_dirs="$(git ls-files | awk -F/ 'NF > 1 && $1 !~ /^\./ {print $1}' | sort -u | paste -sd'|')"
# Retired folders: a stale path to one is still reported MISSING.
top_dirs="$top_dirs|bins|crates|python"
# Every tracked README, wherever it lives, plus the docs.
mapfile -t doc_files < <({ git ls-files -- README.md '*/README.md'; printf '%s\n' docs/*.md; } | sort -u)
for f in "${doc_files[@]}"; do
  [ -f "$f" ] || continue
  # repo-relative paths in backticks: start with a tracked top-level dir and contain a slash or a dot
  grep -oE "\`($top_dirs)/[A-Za-z0-9_./-]+\`" "$f" | tr -d '`' | sort -u | while read -r p; do
    p="${p%/}"
    if [ ! -e "$p" ]; then echo "MISSING path in $f: $p"; exit 1; fi
  done || fail=1
  grep -oE '\]\(([^)#:]+)(#[^)]*)?\)' "$f" | sed -E 's/^\]\(//; s/\)$//; s/#.*//' | grep -v '^$' | sort -u | while read -r l; do
    case "$l" in http*|mailto*) continue;; esac
    if [ ! -e "$(dirname "$f")/$l" ] && [ ! -e "$l" ]; then echo "BROKEN link in $f: $l"; exit 1; fi
  done || fail=1
done

# Scripts named in backticks must be executable.
for f in "${doc_files[@]}"; do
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
listen_vars="$(grep -oE '^//! \| `[A-Z_]+`' services/iris-listen/src/main.rs | grep -oE '[A-Z_]+')"
relay_vars="$(sed -n '/^Environment variables/,/^Secrets/p' services/iris-voice-relay/iris_voice_relay.py | grep -oE '^  [A-Z][A-Z_]+' | tr -d ' ')"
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

# Wake detection: the spotter download, the data files the unit reads and the defaults the
# runbook repeats are the ones in install.sh, the unit and lib.rs.
unit=deploy/voice/iris-listen.service
lib=services/iris-listen/src/lib.rs
kws_name="$(grep -o 'sherpa-onnx-kws-[A-Za-z0-9._-]*' "$unit" | head -1)"
kws_sha="$(sed -n 's/^kws_sha256="\([0-9a-f]\{64\}\)"$/\1/p' deploy/voice/install.sh)"
if [ -z "$kws_name" ] || [ -z "$kws_sha" ]; then
  echo "found no spotter model name in $unit or no kws_sha256 in deploy/voice/install.sh"; fail=1
else
  grep -qF "$kws_sha" "$voice_doc" || { echo "$voice_doc does not give the spotter sha256 that install.sh prints"; fail=1; }
  grep -qF "kws-models/$kws_name.tar.bz2" "$voice_doc" || { echo "$voice_doc does not download the spotter the unit names ($kws_name)"; fail=1; }
  # shellcheck disable=SC2016  # the $ are literal: they are in the script's text
  for text in "kws_dir=\${KWS_DIR:-\$M/$kws_name}" "(default \$M/$kws_name)"; do
    grep -qF -- "$text" deploy/voice/smoke-test.sh || { echo "smoke-test.sh does not default to the spotter the unit names: $text"; fail=1; }
  done
fi
mapfile -t unit_data_files < <(grep -oE '%h/\.local/share/iris/[A-Za-z0-9._-]+\.(txt|vocab)' "$unit" | sed 's|.*/||' | sort -u)
[ "${#unit_data_files[@]}" -gt 0 ] || { echo "found no data files read by $unit"; fail=1; }
for f in "${unit_data_files[@]}"; do
  [ -f "services/iris-listen/data/$f" ] || { echo "$unit reads $f but services/iris-listen/data/$f does not exist"; fail=1; continue; }
  printf '%s\n' "$install_plan" | grep -qF "+ install -m 0644 services/iris-listen/data/$f $install_home/.local/share/iris/$f" \
    || { echo "deploy/voice/install.sh does not install $f to ~/.local/share/iris/ where $unit reads it"; fail=1; }
done
hotwords_score="$(sed -n 's/^pub const HOTWORDS_SCORE: f32 = \(.*\);$/\1/p' "$lib")"
kws_stem="$(sed -n 's/^pub const KWS_STEM: &str = "\(.*\)";$/\1/p' "$lib")"
kws_lead="$(sed -n 's/^pub const KWS_LEAD_S: f64 = \(.*\);$/\1/p' "$lib")"
kws_tail="$(sed -n 's/^pub const KWS_TAIL_S: f64 = \(.*\);$/\1/p' "$lib")"
kws_mode="$(sed -n 's/^Environment=KWS_MODE=\(.*\)$/\1/p' "$unit")"
for want in "| \`HOTWORDS_SCORE\` | \`$hotwords_score\` |" "| \`KWS_STEM\` | \`$kws_stem\` |" \
  "between $kws_lead s before the start of its audio and $kws_tail s after its end" "the unit sets \`$kws_mode\`"; do
  grep -qF -- "$want" "$voice_doc" || { echo "MISSING from $voice_doc (a default in $lib or $unit): $want"; fail=1; }
done
grep -qF "| \`KWS_STEM\` | \`$kws_stem\` |" services/iris-listen/src/main.rs || { echo "main.rs header does not give the KWS_STEM default $kws_stem"; fail=1; }
grep -qF "| \`HOTWORDS_SCORE\` | \`$hotwords_score\` |" services/iris-listen/src/main.rs || { echo "main.rs header does not give the HOTWORDS_SCORE default $hotwords_score"; fail=1; }

# Images: one Containerfile, compose service, CI matrix entry and source folder per image.
compose=deploy/containers/compose.yaml
images=deploy/containers/images
ci=.github/workflows/ci.yml
for dir in "$images"/*/; do
  [ -d "$dir" ] || continue
  c="$(basename "$dir")"
  [ -f "$images/$c/Containerfile" ] || { echo "MISSING $images/$c/Containerfile"; fail=1; }
  grep -qE "^  $c:\$" "$compose" || { echo "MISSING compose service: $c"; fail=1; }
  grep -qF "$images/$c/Containerfile" "$compose" || { echo "compose does not build $c from its Containerfile"; fail=1; }
  grep -E '^        bin: ' "$ci" | grep -qE "(\[| )${c}(,|\])" || { echo "MISSING from CI image matrix: $c"; fail=1; }
  if [ -d "services/$c" ]; then
    src=services
  elif [ -d "training/$c" ]; then
    src=training
  else
    echo "image $c has no source folder services/$c or training/$c"; fail=1; continue
  fi
  # Every image built from services/ gets the strict size/static check; only an image
  # built from training/ may opt out.
  if [ "$src" != training ] && grep -E 'python: true' "$ci" | grep -qF "bin: $c,"; then
    echo "CI matrix marks $c python: true, which skips the strict image check"; fail=1
  fi
done
# Every program under services/ is deployed: as an image or as a systemd unit.
for dir in services/*/; do
  [ -d "$dir" ] || continue
  c="$(basename "$dir")"
  [ -d "$images/$c" ] || compgen -G "deploy/*/$c.service" >/dev/null \
    || { echo "services/$c is not deployed: no image folder $images/$c and no unit deploy/*/$c.service"; fail=1; }
done
# Every program under training/ is an image: it has a Containerfile (the loop above
# then requires its compose service and CI matrix entry).
for dir in training/*/; do
  [ -d "$dir" ] || continue
  c="$(basename "$dir")"
  [ -f "$images/$c/Containerfile" ] || { echo "training/$c has no image: MISSING $images/$c/Containerfile"; fail=1; }
done

# Every compose variable is documented in the env example and the containers README.
# shellcheck disable=SC2016  # the pattern is literal
for v in $(grep -oE '\$\{[A-Z_]+' "$compose" | tr -d '${' | sort -u); do
  grep -qE "^$v=" deploy/containers/compose.env.example || { echo "MISSING from compose.env.example: $v"; fail=1; }
  grep -qF "\`$v\`" deploy/containers/README.md || { echo "MISSING from deploy/containers/README.md: $v"; fail=1; }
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
  grep -qxF "$pair" deploy/containers/compose.env.example || { echo "compose default differs from compose.env.example: $pair"; fail=1; }
done

# Variables the irisd binary reads must be documented.
mapfile -t irisd_vars < <(grep -ohE 'IRISD_[A-Z_]+' services/irisd/src/main.rs | sort -u)
for v in "${irisd_vars[@]}"; do
  grep -qF "\`$v\`" deploy/containers/README.md || { echo "MISSING from deploy/containers/README.md: $v"; fail=1; }
  grep -qF "$v" deploy/containers/compose.env.example || { echo "MISSING from compose.env.example: $v"; fail=1; }
done
exit $fail
