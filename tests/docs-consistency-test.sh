#!/usr/bin/env bash
# A0-T6: docs must not drift from the repo.
# - every repo-relative path named in backticks in every tracked README and in docs/**/*.md
#   exists
# - every relative markdown link resolves, and its #fragment names a heading of the target
# - every script under tests/ or deploy/ named in a doc exists and is executable
# - every folder under services/ is deployed by a systemd unit or installed as a command (a library
#   folder that another service loads is deployed by that service's unit: see hosted_by)
# - every --flag shown with an installed command is one its parser defines (Python commands:
#   add_argument calls; Rust commands: the option table in services/<name>/src/cli.rs)
set -u
cd "$(dirname "$0")/.." || exit 1
fail=0
# Tracked top-level directories (not the dot-directories): a backticked path that starts
# with one of them is a repo-relative path.
top_dirs="$(git ls-files | awk -F/ 'NF > 1 && $1 !~ /^\./ {print $1}' | sort -u | paste -sd'|')"
# Retired folders: a stale path to one is still reported MISSING.
top_dirs="$top_dirs|bins|crates|python"
# Every tracked README, wherever it lives, plus every page under docs/ (docs/voice/ and docs/history/ included).
mapfile -t doc_files < <({ git ls-files -- README.md '*/README.md'; find docs -name '*.md'; } | sort -u)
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

# Every relative markdown link with a #fragment (and every in-page #fragment) resolves to a
# heading of the target page. Slugs follow GitHub: lower case, spaces to hyphens, punctuation
# dropped, a repeated heading gets -1, -2. The loop above checks the path and drops the fragment.
python3 -I - "${doc_files[@]}" <<'PY' || fail=1
import re
import sys
from pathlib import Path
from urllib.parse import unquote

link_re = re.compile(r"\]\(([^)\s]*)\)")
cache = {}


def slugs_of(path):
    if path in cache:
        return cache[path]
    found, seen, fenced = set(), {}, False
    for line in path.read_text(encoding="utf-8").splitlines():
        if re.match(r"^\s*(```|~~~)", line):
            fenced = not fenced
        m = None if fenced else re.match(r"^ {0,3}#{1,6}\s+(.*?)\s*#*\s*$", line)
        if not m:
            continue
        text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", m.group(1)).lower()
        slug = re.sub(r"[^\w\- ]", "", text).replace(" ", "-")
        n = seen.get(slug, 0)
        seen[slug] = n + 1
        found.add(slug if n == 0 else f"{slug}-{n}")
    cache[path] = found
    return found


bad = 0
for name in sys.argv[1:]:
    f = Path(name)
    if not f.is_file():
        continue
    fenced = False
    for number, line in enumerate(f.read_text(encoding="utf-8").splitlines(), 1):
        if re.match(r"^\s*(```|~~~)", line):
            fenced = not fenced
        if fenced:
            continue
        for target in link_re.findall(line):
            if "#" not in target or re.match(r"^[a-z][a-z0-9+.-]*:", target):
                continue
            path, frag = target.split("#", 1)
            if path and not path.endswith(".md"):
                continue  # an anchor into code is not a heading
            dest = f if not path else (f.parent / path)
            if not dest.is_file():
                continue  # a missing file is reported by the link check above
            if unquote(frag).lower() not in slugs_of(dest):
                print(f"BROKEN anchor in {name}:{number}: {target}")
                bad = 1
sys.exit(bad)
PY

# Scripts named in backticks must be executable.
for f in "${doc_files[@]}"; do
  [ -f "$f" ] || continue
  # shellcheck disable=SC2016
  grep -oE '`(tests|deploy)/[A-Za-z0-9_./-]+\.(sh|py)`' "$f" | tr -d '`' | sort -u | while read -r p; do
    if [ ! -x "$p" ]; then echo "NOT EXECUTABLE (named in $f): $p"; exit 1; fi
  done || fail=1
done

# Every --flag written after a script's path (up to a backtick, # or |) is in that script.
for f in "${doc_files[@]}"; do
  [ -f "$f" ] || continue
  grep -oE '(tests|deploy)/[A-Za-z0-9_./-]+\.(sh|py)[^`#|]*' "$f" | while read -r p rest; do
    [ -f "$p" ] || continue
    grep -oE '(^| )--[a-z][a-z0-9-]*' <<<"$rest" | while read -r flag; do
      grep -qF -- "$flag" "$p" || { echo "UNKNOWN FLAG $flag for $p (named in $f)"; exit 1; }
    done || exit 1
  done || fail=1
done

# Every --flag written after an installed Python command's name (iris-latency --since) is one
# its argument parser defines. The names and their sources come from the plan of
# `deploy/voice/install.sh --dry-run all` (the `install -m 0755 <script>.py <bin>/<name>` lines, which
# the drop-ins in deploy/voice/components/ produce), so a command installed later is covered.
# The flags are read from the add_argument( calls, not the whole file: a usage text that still
# names a removed flag must not satisfy the check.
install_home="$(mktemp -d)"
install_plan="$(env -u HERMES_HOME HOME="$install_home" bash deploy/voice/install.sh --dry-run all 2>&1)" || { echo "deploy/voice/install.sh --dry-run all failed"; fail=1; }
installed_py="s|^\+ install -m 0755 ([^ ]+\.py) $install_home/\.local/bin/([a-z0-9-]+)\$|\1 \2|p"
installed="$(printf '%s\n' "$install_plan" | sed -nE "$installed_py")"
while read -r src name; do
  [ -f "$src" ] || { echo "install.sh installs a missing script: $src"; fail=1; continue; }
  parser_flags="$(grep -A3 'add_argument(' "$src" | grep -oE '"--[a-z][a-z0-9-]*"' | tr -d '"')"
  for f in "${doc_files[@]}"; do
    [ -f "$f" ] || continue
    grep -oE "(^|[^a-z_/-])$name( [^\`#|]*)?" "$f" | while read -r rest; do
      grep -oE '(^| )--[a-z][a-z0-9-]*' <<<"$rest" | while read -r flag; do
        grep -qxF -- "$flag" <<<"$parser_flags" || { echo "UNKNOWN FLAG $flag for $name ($src, named in $f)"; exit 1; }
      done || exit 1
    done || fail=1
  done
done <<<"$installed"
[ -n "$installed" ] || { echo "found no installed Python commands in the plan of deploy/voice/install.sh --dry-run all"; fail=1; }

# The same for an installed Rust command whose crate has a command line of its own: every
# --flag written after its name in a doc is one of the long options in the string literals of
# services/<name>/src/cli.rs. The names come from the same plan (`install -m 0755
# <target>/release/<binary> <bin>/<name>`); a binary with no such cli.rs has no flags to check.
installed_rs_re="s|^\+ install -m 0755 [^ ]*/release/[a-z0-9-]+ $install_home/\.local/bin/([a-z0-9-]+)\$|\1|p"
installed_rs="$(printf '%s\n' "$install_plan" | sed -nE "$installed_rs_re")"
checked_rs=0
# The Hermes skills and the setup skills show the same commands, so they are checked too.
mapfile -t rs_doc_files < <(printf '%s\n' "${doc_files[@]}"; git ls-files -- 'hermes/skills/*/SKILL.md' 'skills/*/SKILL.md')
while read -r name; do
  [ -f "services/$name/src/cli.rs" ] || continue
  checked_rs=$((checked_rs + 1))
  parser_flags="$(grep -oE '"--[a-z][a-z0-9-]*"' "services/$name/src/cli.rs" | tr -d '"' | sort -u)"
  [ -n "$parser_flags" ] || { echo "services/$name/src/cli.rs has no long options"; fail=1; continue; }
  for f in "${rs_doc_files[@]}"; do
    [ -f "$f" ] || continue
    grep -oE "(^|[^a-z_/-])$name( [^\`#|]*)?" "$f" | while read -r rest; do
      grep -oE '(^| )--[a-z][a-z0-9-]*' <<<"$rest" | while read -r flag; do
        grep -qxF -- "$flag" <<<"$parser_flags" || { echo "UNKNOWN FLAG $flag for $name (services/$name/src/cli.rs, named in $f)"; exit 1; }
      done || exit 1
    done || fail=1
  done
done <<<"$installed_rs"
[ "$checked_rs" -gt 0 ] || { echo "found no installed Rust command with a cli.rs in the plan of deploy/voice/install.sh --dry-run all"; fail=1; }

# The two mail and calendar skills state one rule about Gmail, word for word: Gmail reads stay on
# iris-mail (its sensitive-mail guard is in code) until a guard runs over iris-google's output.
# shellcheck disable=SC2016  # the backticks are literal text
gmail_rule='Gmail reads stay on `iris-mail`, whose in-code sensitive-mail guard keeps codes, bank and medical mail from you; `iris-google` has no such guard yet, so its `gmail` commands are not used to answer mail questions until a guard runs over its output.'
for f in hermes/skills/iris-google/SKILL.md hermes/skills/iris-mail/SKILL.md; do
  tr '\n' ' ' <"$f" | tr -s ' ' | grep -qF -- "$gmail_rule" || { echo "$f does not state the Gmail rule: $gmail_rule"; fail=1; }
done

# The voice docs (docs/voice/) name every environment variable the listener and the relay
# document in their own source, and the runbook path that deploy/voice/install.sh writes. The
# install step is checked by what `install.sh --dry-run` would run (it needs no cargo or
# systemctl), not by a grep that its usage text alone would satisfy. Each check reads the
# page that owns the fact; `voice_docs` (every page) is for facts that live in several.
vd=docs/voice
voice_docs=("$vd"/*.md "$vd"/config/*.md)
# shellcheck disable=SC2016  # the backticks are the search pattern, not expansion
listen_vars="$(grep -oE '^//! \| `[A-Z_]+`' services/iris-listen/src/main.rs | grep -oE '[A-Z_]+')"
relay_vars="$(sed -n '/^Environment variables/,/^Secrets/p' services/iris-voice-relay/iris_voice_relay.py | grep -oE '^  [A-Z][A-Z_]+' | tr -d ' ')"
for v in $listen_vars; do
  grep -qF "\`$v\`" "$vd/config/iris-listen.md" || { echo "MISSING from $vd/config/iris-listen.md: $v"; fail=1; }
done
for v in $relay_vars; do
  grep -qF "\`$v\`" "$vd/config/iris-voice-relay.md" || { echo "MISSING from $vd/config/iris-voice-relay.md: $v"; fail=1; }
done
[ -n "$listen_vars" ] && [ -n "$relay_vars" ] || { echo "voice docs check found no environment variables to compare"; fail=1; }
# make-clips.sh plans one progress/<kind>.wav per line of progress.txt: the clip is named for the
# kind (the relay looks for it by that name), not for the text. --dry-run renders nothing.
clips_plan="$(IRIS_DATA_DIR=/nonexistent-iris-data bash deploy/voice/make-clips.sh --dry-run /bin/true /nonexistent 2>&1)" || { echo "deploy/voice/make-clips.sh --dry-run failed"; fail=1; }
while IFS='|' read -r kind _; do
  [ -n "$kind" ] || continue
  grep -qF "/progress/$kind.wav" <<<"$clips_plan" || { echo "make-clips.sh --dry-run does not plan progress/$kind.wav"; fail=1; }
done <services/iris-voice-relay/phrases/progress.txt
# Every phrase file the relay owns is named by make-clips.sh --help and in the clips row of the doc.
for phrase_file in services/iris-voice-relay/phrases/*.txt; do
  name="$(basename "$phrase_file")"
  bash deploy/voice/make-clips.sh --help | grep -qF -- "$name" || { echo "MISSING from deploy/voice/make-clips.sh --help: $name"; fail=1; }
  grep -qF -- "phrases/$name" "$vd/pieces.md" || { echo "MISSING from $vd/pieces.md: phrases/$name"; fail=1; }
done
grep -qF '.hermes/docs/voice-loop.md' "$vd/install.md" || { echo "MISSING runbook path .hermes/docs/voice-loop.md in $vd/install.md"; fail=1; }
runbook_target="$install_home/.hermes/docs/voice-loop.md"
# The plan must generate the runbook (the docs/voice/ pages joined, see components/runbook.sh) at
# ~/.hermes/docs/voice-loop.md.
printf '%s\n' "$install_plan" | grep -qF "+ generate $runbook_target (voice_docs_joined)" \
  || { echo "deploy/voice/install.sh does not install the docs/voice/ pages to ~/.hermes/docs/voice-loop.md"; fail=1; }
# The Hermes skills: every file in every folder under hermes/skills/ except the tests is
# installed to ~/.hermes/skills/<skill>/ (a skill or a file added later is covered by the glob).
for f in hermes/skills/*/*; do
  skill="${f#hermes/skills/}"
  skill="${skill%%/*}"
  name="${f##*/}"
  case "$name" in test_*.py | __pycache__) continue ;; esac
  # A skill that belongs to a Hermes job (hermes/jobs/<skill>/) is installed by that job's
  # own installer, not by the voice install.
  [ -e "hermes/jobs/$skill/install.sh" ] && continue
  printf '%s\n' "$install_plan" | grep -qF " $f $install_home/.hermes/skills/$skill/$name" \
    || { echo "deploy/voice/install.sh does not install $f to ~/.hermes/skills/$skill/$name"; fail=1; }
done

# Wake detection: the spotter download, the data files the unit reads and the defaults the
# runbook repeats are the ones in install.sh, the unit and lib.rs.
unit=deploy/voice/iris-listen.service
lib=services/iris-listen/src/lib.rs
kws_name="$(grep -o 'sherpa-onnx-kws-[A-Za-z0-9._-]*' "$unit" | head -1)"
kws_sha="$(sed -n 's/^kws_sha256="\([0-9a-f]\{64\}\)"$/\1/p' deploy/voice/components/listen.sh)"
if [ -z "$kws_name" ] || [ -z "$kws_sha" ]; then
  echo "found no spotter model name in $unit or no kws_sha256 in deploy/voice/components/listen.sh"; fail=1
else
  grep -qF "$kws_sha" "$vd/wake.md" || { echo "$vd/wake.md does not give the spotter sha256 that install.sh prints"; fail=1; }
  grep -qF "kws-models/$kws_name.tar.bz2" "$vd/wake.md" || { echo "$vd/wake.md does not download the spotter the unit names ($kws_name)"; fail=1; }
  # shellcheck disable=SC2016  # the $ are literal: they are in the script's text
  for text in "kws_dir=\${KWS_DIR:-\$M/$kws_name}" "(default \$M/$kws_name)"; do
    grep -qF -- "$text" deploy/voice/smoke-test.sh || { echo "smoke-test.sh does not default to the spotter the unit names: $text"; fail=1; }
  done
fi
# The recogniser: the model the unit loads, its download and sha256 in install.sh, the rollback
# and the vocabulary generator the runbook names are the ones the unit, install.sh and the script have.
asr_name="$(grep '^ExecStart=' "$unit" | grep -o 'sherpa-onnx-nemo-parakeet-[A-Za-z0-9._-]*' | tail -1)"
asr_sha="$(sed -n 's/^asr_sha256="\([0-9a-f]\{64\}\)"$/\1/p' deploy/voice/components/listen.sh)"
if [ -z "$asr_name" ] || [ -z "$asr_sha" ]; then
  echo "found no recogniser model name in $unit or no asr_sha256 in deploy/voice/components/listen.sh"; fail=1
else
  grep -qF "$asr_sha" "$vd/wake.md" || { echo "$vd/wake.md does not give the recogniser sha256 that install.sh prints"; fail=1; }
  grep -qF "asr-models/$asr_name.tar.bz2" "$vd/wake.md" || { echo "$vd/wake.md does not download the recogniser the unit names ($asr_name)"; fail=1; }
  grep -qF "\$M/$asr_name" deploy/voice/smoke-test.sh || grep -qF "$asr_name" deploy/voice/smoke-test.sh \
    || { echo "smoke-test.sh does not default to the recogniser the unit names ($asr_name)"; fail=1; }
fi
bpe_vocab="$(sed -n 's|^Environment=BPE_VOCAB=%h/.local/share/iris/||p' "$unit")"
grep -qF "\`$bpe_vocab\`" "$vd/wake.md" || { echo "$vd/wake.md does not name the vocabulary the unit sets BPE_VOCAB to ($bpe_vocab)"; fail=1; }
grep -qF "$bpe_vocab" deploy/voice/smoke-test.sh || { echo "smoke-test.sh does not use the vocabulary the unit sets ($bpe_vocab)"; fail=1; }
for flag in --tokens --out --check; do
  grep -qF -- "\"$flag\"" deploy/voice/make-unified-bpe-vocab.py || { echo "make-unified-bpe-vocab.py has no $flag"; fail=1; }
  grep -qF -- "$flag" "$vd/wake.md" || { echo "MISSING from $vd/wake.md: the vocabulary script's $flag"; fail=1; }
done
grep -qF "retry=1" services/iris-listen/src/main.rs || { echo "main.rs does not log retry=1"; fail=1; }
grep -qF "retry=1" "$vd/wake.md" || { echo "MISSING from $vd/wake.md: the retry=1 log field"; fail=1; }
grep -qF "RETRY_PAD_S" "$vd/wake.md" || { echo "MISSING from $vd/wake.md: RETRY_PAD_S"; fail=1; }
# the alias table: installed beside iris_intents.py, read by it, named in the runbook
[ -f services/iris-voice-relay/aliases.json ] || { echo "services/iris-voice-relay/aliases.json does not exist"; fail=1; }
printf '%s\n' "$install_plan" | grep -qF "+ install -m 0644 services/iris-voice-relay/aliases.json $install_home/.local/bin/aliases.json" \
  || { echo "deploy/voice/install.sh does not install aliases.json beside iris_intents.py"; fail=1; }
grep -qF 'aliases.json' services/iris-voice-relay/iris_intents.py || { echo "iris_intents.py does not read aliases.json"; fail=1; }
grep -qF '(fast-path.md#spoken-word-aliases)' "$vd/pieces.md" || { echo "$vd/pieces.md does not link the Spoken-word aliases section"; fail=1; }
grep -qF '## Spoken-word aliases' "$vd/fast-path.md" || { echo "$vd/fast-path.md lacks the Spoken-word aliases section"; fail=1; }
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
  grep -qF -- "$want" "${voice_docs[@]}" || { echo "MISSING from $vd/ (a default in $lib or $unit): $want"; fail=1; }
done
grep -qF "| \`KWS_STEM\` | \`$kws_stem\` |" services/iris-listen/src/main.rs || { echo "main.rs header does not give the KWS_STEM default $kws_stem"; fail=1; }
grep -qF "| \`HOTWORDS_SCORE\` | \`$hotwords_score\` |" services/iris-listen/src/main.rs || { echo "main.rs header does not give the HOTWORDS_SCORE default $hotwords_score"; fail=1; }

# Early close: the spool json keys, the journal events and the defaults that docs/voice/
# and the main.rs header name are the ones lib.rs and main.rs write and read.
main=services/iris-listen/src/main.rs
for key in early intent; do
  # lib.rs writes the key (spool_body, with escaped quotes in the format string)
  grep -qF -- "\\\"$key\\\":" "$lib" || { echo "$lib does not write the \"$key\" spool key"; fail=1; }
  grep -qF -- "\"$key\"" "$vd/data-flow.md" || { echo "MISSING from $vd/data-flow.md: the \"$key\" spool key"; fail=1; }
  grep -qF -- "\`$key\`:" "$main" || { echo "main.rs header does not document the $key spool key"; fail=1; }
done
for event in 'EARLY intent=' 'EARLY unconfirmed'; do
  grep -qF -- "$event" "$main" || { echo "main.rs does not log: $event"; fail=1; }
  grep -qF -- "$event" "$vd/data-flow.md" || { echo "MISSING from $vd/data-flow.md: the journal event $event"; fail=1; }
done
for pair in POLL_S:EARLY_POLL_S CONFIRM_S:EARLY_CONFIRM_S MAX_S:EARLY_MAX_S; do
  const="${pair%%:*}"
  var="${pair#*:}"
  val="$(sed -n "s/^    pub const $const: f64 = \(.*\);\$/\1/p" "$lib")"
  [ -n "$val" ] || { echo "found no $const default in $lib"; fail=1; continue; }
  for file in "$vd/config/iris-listen.md" "$main"; do
    grep -qF -- "| \`$var\` | \`$val\` |" "$file" || { echo "MISSING from $file (a default in $lib): | \`$var\` | \`$val\` |"; fail=1; }
  done
done

# Every program under services/ is deployed: by a systemd unit, or, for a command with no unit,
# as a command a drop-in of deploy/voice/components/ installs (a `bin/<name>` destination). A
# folder that is a library another service loads (not a program of its own) is named in
# hosted_by with the service that loads it: that service's unit must exist and the install plan
# must copy the folder.
declare -A hosted_by=([iris-brain]=iris-voice-relay)
for dir in services/*/; do
  [ -d "$dir" ] || continue
  c="$(basename "$dir")"
  if [ -n "${hosted_by[$c]:-}" ]; then
    compgen -G "deploy/*/${hosted_by[$c]}.service" >/dev/null \
      || { echo "services/$c is loaded by ${hosted_by[$c]}, which has no unit deploy/*/${hosted_by[$c]}.service"; fail=1; }
    printf '%s\n' "$install_plan" | grep -qF "services/$c/" \
      || { echo "services/$c is loaded by ${hosted_by[$c]} but deploy/voice/install.sh does not install it"; fail=1; }
    continue
  fi
  compgen -G "deploy/*/$c.service" >/dev/null && continue
  grep -qE " bin/$c\"" deploy/voice/components/*.sh \
    || { echo "services/$c is not deployed: no unit deploy/*/$c.service and no drop-in installing bin/$c"; fail=1; }
done

# iris-claude-runs: every environment variable its settings read is in its README table and
# named in its unit; every flag its docs show with the command is one its parser defines; the
# install plan copies the service, the launcher and the unit; and the relay names the switch.
cr=services/iris-claude-runs
cr_vars="$(grep -oE '(_path|_number|_choice|environ\.get)\("[A-Z][A-Z_0-9]+"' "$cr/iris_claude_runs/config.py" | grep -oE '[A-Z][A-Z_0-9]+' | sort -u)"
[ -n "$cr_vars" ] || { echo "found no environment variables in $cr/iris_claude_runs/config.py"; fail=1; }
for v in $cr_vars; do
  grep -qF "\`$v\`" "$cr/README.md" || { echo "MISSING from $cr/README.md: $v"; fail=1; }
  grep -qw -- "$v" deploy/claude-runs/iris-claude-runs.service || { echo "MISSING from deploy/claude-runs/iris-claude-runs.service: $v"; fail=1; }
done
cr_flags="$(grep -oE '"--[a-z][a-z-]*"' "$cr/iris_claude_runs/main.py" | tr -d '"' | sort -u)"
for f in "$cr/README.md" "$cr/CONTRACT.md" docs/voice/*.md; do
  grep -oE 'iris-claude-runs --[a-z][a-z-]*' "$f" | awk '{print $2}' | sort -u | while read -r flag; do
    grep -qxF -- "$flag" <<<"$cr_flags" || { echo "UNKNOWN FLAG $flag for iris-claude-runs (named in $f)"; exit 1; }
  done || fail=1
done
cr_home="$(mktemp -d)"
cr_plan="$(HOME="$cr_home" bash deploy/claude-runs/install.sh --dry-run 2>&1)" || { echo "deploy/claude-runs/install.sh --dry-run failed"; fail=1; }
for want in "install -m 0755 $PWD/deploy/claude-runs/iris-claude-runs $cr_home/.local/bin/iris-claude-runs" \
  "install -m 0644 $PWD/deploy/claude-runs/iris-claude-runs.service $cr_home/.config/systemd/user/iris-claude-runs.service" \
  "--require-hashes" "cp -r $PWD/$cr/iris_claude_runs"; do
  grep -qF -- "$want" <<<"$cr_plan" || { echo "deploy/claude-runs/install.sh --dry-run does not plan: $want"; fail=1; }
done
rm -rf "$cr_home"
grep -qF 'IRIS_AGENT' services/iris-voice-relay/iris_voice_relay.py || { echo "the relay does not name IRIS_AGENT"; fail=1; }
grep -qF 'IRIS_AGENT=claude' "$cr/README.md" || { echo "MISSING from $cr/README.md: IRIS_AGENT=claude"; fail=1; }

# iris-app: its README names every setting and option, its unit every setting, and the README and
# the installer publish it the same way.
ap=services/iris-app
for v in $(grep -ohE '"IRIS_APP_[A-Z_]+"' "$ap"/iris_app/*.py | tr -d '"' | sort -u); do
  grep -qF "| \`$v\` |" "$ap/README.md" || { echo "MISSING from $ap/README.md: $v"; fail=1; }
  grep -qw -- "$v" deploy/app/iris-app.service || { echo "MISSING from deploy/app/iris-app.service: $v"; fail=1; }
done
for flag in $(grep -oE '"--[a-z]+"' "$ap/iris_app/main.py" | tr -d '"' | sort -u); do
  grep -qF "| \`iris-app $flag" "$ap/README.md" || { echo "MISSING from $ap/README.md: iris-app $flag"; fail=1; }
done
ap_serve="$(grep -oE 'tailscale serve --bg [^`]*:[0-9]+' deploy/app/install.sh)"
grep -qF -- "${ap_serve:-none}" "$ap/README.md" || { echo "$ap/README.md and deploy/app/install.sh publish differently"; fail=1; }
ap_port="$(sed -n 's/^DEFAULT_PORT = //p' "$ap/iris_app/main.py")"
grep -qF "127.0.0.1:$ap_port" <<<"$ap_serve" || { echo "deploy/app/install.sh does not publish port $ap_port"; fail=1; }

# hermes-autoupdate: the README, the units, the installer and the script agree.
ha=deploy/fleet/hermes-autoupdate
ha_script=$ha/hermes-autoupdate
ha_readme=$ha/README.md
ha_flags="$(grep -E '^ +(-h \| )?--[a-z][a-z-]*' "$ha_script" | grep -oE '\-\-[a-z][a-z-]*' | sort -u)"
# Flags shown with the command in the README are flags its parser accepts.
for pair in "hermes-autoupdate $ha_script" "install.sh $ha/install.sh"; do
  cmd="${pair%% *}"
  src="${pair#* }"
  src_flags="$(grep -oE '\-\-[a-z][a-z-]*' "$src" | sort -u)"
  shown="$(grep -E "(^|[ /\`])$cmd( |$)" "$ha_readme" | grep -oE '\-\-[a-z][a-z-]*' | sort -u)"
  [ -n "$shown" ] || { echo "$ha_readme shows no flags with $cmd, so the flag check covers nothing"; fail=1; }
  for flag in $shown; do
    if ! grep -qxF -- "$flag" <<<"$src_flags"; then echo "$ha_readme shows $cmd $flag, which $src does not accept"; fail=1; fi
  done
done
# Repo paths in the README's command blocks (the backtick check above misses indented blocks).
mapfile -t ha_paths < <(grep -oE '(deploy|tests|docs)/[A-Za-z0-9_./-]*[A-Za-z0-9_]' "$ha_readme" | sort -u)
for p in "${ha_paths[@]}"; do
  [ -e "$p" ] || { echo "MISSING path in $ha_readme: $p"; fail=1; }
done
# --help lists every flag the parser accepts.
help_text="$("$ha_script" --help 2>&1)"
for flag in $ha_flags; do
  grep -qF -- "$flag" <<<"$help_text" || { echo "hermes-autoupdate --help does not list $flag"; fail=1; }
done
# Every check name the script registers is documented, and every environment override.
mapfile -t ha_checks < <(grep -E '^CHECKS_(COMMON|WORKER|BOX)=' "$ha_script" | sed 's/^[^=]*="//; s/"$//' | tr ' ' '\n')
for name in "${ha_checks[@]}"; do
  grep -qF "\`$name\`" "$ha_readme" || { echo "$ha_readme does not document check: $name"; fail=1; }
  grep -qE "^check_${name//-/_}\(\)" "$ha_script" || { echo "$ha_script has no function for check: $name"; fail=1; }
done
mapfile -t ha_vars < <(grep -ohE 'HERMES_AUTOUPDATE_[A-Z_]+' "$ha_script" "$ha/hermes-autoupdate@.service" | sort -u)
for v in "${ha_vars[@]}"; do
  grep -qF "\`$v\`" "$ha_readme" || { echo "$ha_readme does not document: $v"; fail=1; }
done
# shellcheck disable=SC2016  # the backticks are the search pattern
mapfile -t ha_doc_vars < <(grep -oE '`HERMES_AUTOUPDATE_[A-Z_]+`' "$ha_readme" | tr -d '`' | sort -u)
for v in "${ha_doc_vars[@]}"; do
  grep -qF "$v" "$ha_script" "$ha/hermes-autoupdate@.service" || { echo "$ha_readme documents a variable nothing reads: $v"; fail=1; }
done
# Units: each timer starts the service instance of its own role, at the time the README states.
for timer in "$ha"/hermes-autoupdate-*.timer; do
  role="$(basename "$timer" .timer)"
  role="${role#hermes-autoupdate-}"
  grep -qxF "Unit=hermes-autoupdate@$role.service" "$timer" || { echo "$timer does not start hermes-autoupdate@$role.service"; fail=1; }
  grep -qF -- "--role %i" "$ha/hermes-autoupdate@.service" || { echo "service template does not pass --role %i"; fail=1; }
  grep -qE "^\| .* \| \`$role\` \| \`hermes-autoupdate-$role.timer\` \| " "$ha_readme" || { echo "$ha_readme has no table row for role $role and its timer"; fail=1; }
  at="$(sed -nE 's/^OnCalendar=\*-\*-\* ([0-9]{2}:[0-9]{2}):00$/\1/p' "$timer")"
  [ -n "$at" ] || { echo "$timer: OnCalendar is not '*-*-* HH:MM:00' (local time, no zone)"; fail=1; continue; }
  grep -qE "\`hermes-autoupdate-$role.timer\` \| $at \|" "$ha_readme" || { echo "$ha_readme does not state $at for $role"; fail=1; }
  grep -qE '^Persistent=true$' "$timer" || { echo "$timer is not Persistent=true"; fail=1; }
  grep -qE '^RandomizedDelaySec=' "$timer" || { echo "$timer has no RandomizedDelaySec"; fail=1; }
  grep -E 'ROLE == ' "$ha_script" | grep -qF "== $role" || { echo "$ha_script does not accept role $role"; fail=1; }
done
# The installer places every file of the directory, and the docs name each of them.
for file in "$ha"/*; do
  name="$(basename "$file")"
  # shellcheck disable=SC2016  # the installer spells the timer with a literal $role
  case "$name" in
    README.md | install.sh) continue ;;
    hermes-autoupdate-*.timer) pattern='hermes-autoupdate-$role.timer' ;;
    *) pattern="$name" ;;
  esac
  grep -qF -- "$pattern" "$ha/install.sh" || { echo "$ha/install.sh does not install $name"; fail=1; }
  grep -qF -- "$name" "$ha_readme" || grep -qF -- "${name%%@*}" "$ha_readme" || { echo "$ha_readme does not mention $name"; fail=1; }
done
# The rollback commands printed in the failure report are the ones the README gives.
for cmd in 'hermes pm install' 'hermes import --force' 'switch --detach' 'disable --now'; do
  grep -qF -- "$cmd" "$ha_script" || { echo "$ha_script rollback text lacks: $cmd"; fail=1; }
  grep -qF -- "$cmd" "$ha_readme" || { echo "$ha_readme rollback section lacks: $cmd"; fail=1; }
done
# The fleet README points at it.
grep -qF 'hermes-autoupdate/README.md' deploy/fleet/README.md || { echo "deploy/fleet/README.md does not link hermes-autoupdate/README.md"; fail=1; }

# Every Hermes plugin folder is copied by the install plan (a plugin added later is covered by the
# drop-in's glob); enabling one stays manual.
for d in hermes/plugins/*/; do
  n="$(basename "$d")"
  printf '%s\n' "$install_plan" | grep -qF " hermes/plugins/$n/plugin.yaml $install_home/.hermes/plugins/$n/plugin.yaml" \
    || { echo "deploy/voice/install.sh does not install hermes/plugins/$n to ~/.hermes/plugins/$n"; fail=1; }
done

# A command shown as `deploy/voice/install.sh ...` in a doc names components that exist (or all)
# and is never the old bare call (that installed everything; it is `install.sh all` now).
mapfile -t install_components < <(bash deploy/voice/install.sh --list | awk '{print $1}')
[ "${#install_components[@]}" -gt 0 ] || { echo "deploy/voice/install.sh --list printed no components"; fail=1; }
for f in "${doc_files[@]}"; do
  [ -f "$f" ] || continue
  # shellcheck disable=SC2016  # the backticks are the search pattern
  grep -oE '`deploy/voice/install\.sh[^`]*`' "$f" | tr -d '`' | while read -r _ rest; do
    named=0
    for w in $rest; do
      case "$w" in
        --list | --check | --help | -h | all) named=1 ;;
        -*) ;;
        *)
          printf '%s\n' "${install_components[@]}" | grep -qxF -- "$w" || { echo "UNKNOWN COMPONENT $w for install.sh (named in $f)"; exit 1; }
          named=1
          ;;
      esac
    done
    [ "$named" -eq 1 ] || { echo "install.sh shown without a component in $f (the old bare call is install.sh all)"; exit 1; }
  done || fail=1
done
rm -rf "$install_home"

# A retired installer stays as a stub that names its replacement and exits non-zero; the command
# lines it prints must still be real: each `deploy/voice/install.sh <component>` names a component.
stub=deploy/hermes/install-t3-digest.sh
stub_out="$(bash "$stub" 2>&1)" && { echo "$stub exits 0, a retired entry point must fail"; fail=1; }
stub_names="$(grep -oE 'deploy/voice/install\.sh( --dry-run)? [a-z0-9-]+' <<<"$stub_out" | awk '{print $NF}')"
[ -n "$stub_names" ] || { echo "$stub names no replacement component"; fail=1; }
for c in $stub_names; do
  printf '%s\n' "${install_components[@]}" | grep -qxF -- "$c" || { echo "$stub names a component that does not exist: $c"; fail=1; }
done

# The Hermes gateway is restarted only gracefully: `systemctl --user reload hermes-gateway` (its
# ExecReload lets running chat, cron and API turns finish). A plain restart cuts a running turn off,
# so no doc, skill, hint or script may advise it for a running gateway. The rollback steps that stop
# the gateway first and then start it again are the one exception (the line after a stop).
while IFS=: read -r f n _; do
  prev="$(sed -n "$((n - 5)),$((n - 1))p" "$f")"
  grep -q 'systemctl --user stop hermes-gateway' <<<"$prev" && continue
  echo "$f:$n advises 'systemctl --user restart hermes-gateway'; use 'systemctl --user reload hermes-gateway'"
  fail=1
done < <(git ls-files -z -- '*.md' '*.py' '*.sh' '*.rs' '*.service' | xargs -0 grep -n 'systemctl --user restart hermes-gateway' | grep -v '^CHANGELOG.md:')

exit $fail
