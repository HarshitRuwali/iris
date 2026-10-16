#!/usr/bin/env bash
# Self-test for versioning-impact.sh against throwaway git repos: the single root
# package iris uses (below 1.0.0, never released, above 1.0.0, with each bump
# override), a config that also names a second package, and a table of titles
# and changed paths with the report each must produce. It also covers the
# argument handling, renames and file names that are not UTF-8, malformed
# configs (exit 2), and hostile text in the title and the config, none of which
# may reach the output as a workflow command.
#
# Run from anywhere: tests/versioning-impact-test.sh

# The backticks in the expected strings are literal Markdown, not substitutions.
# shellcheck disable=SC2016
set -u

here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
failures=0

# Keep the user's own git config (signing, hooks) out of the fixtures, and the
# runner's step summary file out of the script under test.
export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_SYSTEM=/dev/null
unset GITHUB_STEP_SUMMARY

fail() {
  echo "FAIL: $*" >&2
  failures=$((failures + 1))
}

has() { [[ $2 == *"$3"* ]] || fail "$1: expected '$3' in: $2"; }
lacks() { [[ $2 != *"$3"* ]] || fail "$1: did not expect '$3' in: $2"; }

# init_repo <dir> <manifest-json>   (the config is read from stdin)
init_repo() {
  local dir=$1
  mkdir -p "$dir/tests"
  cp "$here/versioning-impact.sh" "$dir/tests/"
  cat >"$dir/release-please-config.json"
  printf '%s\n' "$2" >"$dir/.release-please-manifest.json"
  echo base >"$dir/README.md"
  git -C "$dir" init -q -b main
  git -C "$dir" config user.email test@example.invalid
  git -C "$dir" config user.name test
  git -C "$dir" add -A
  git -C "$dir" commit -q -m base
}

# run_case <name> <title> <path>...
# Commits the paths on a branch off main of $repo, runs the report on it, and
# leaves status, out (stdout, the annotations) and sum (the step summary) behind.
run_case() {
  local name=$1 title=$2 file
  shift 2
  git -C "$repo" checkout -q -B pr main
  for file in "$@"; do
    mkdir -p "$repo/$(dirname "$file")"
    echo "$name" >>"$repo/$file"
  done
  git -C "$repo" add -A
  git -C "$repo" commit -q -m "case $name" --allow-empty
  report "$name" "$title"
}

# report <name> <title>: run the report on main..pr of $repo.
report() {
  : >"$tmp/summary"
  out=$(GITHUB_STEP_SUMMARY="$tmp/summary" "$repo/tests/versioning-impact.sh" \
    --title "$2" main pr 2>"$tmp/err")
  status=$?
  sum=$(<"$tmp/summary")
  [[ $status -eq 0 ]] || fail "$1: exit $status, stderr: $(<"$tmp/err")"
}

SECTIONS='"changelog-sections": [
        { "type": "feat", "section": "Features" },
        { "type": "fix", "section": "Bug Fixes" },
        { "type": "docs", "section": "Documentation" },
        { "type": "ci", "section": "CI", "hidden": true },
        { "type": "chore", "section": "Chores", "hidden": true }
      ]'

# root_config [extra package settings]: the iris shape, one package ".".
root_config() {
  cat <<EOF
{
  "packages": {
    ".": {
      "release-type": "simple",
      "initial-version": "0.1.0",
      "bump-minor-pre-major": true,
      "bump-patch-for-minor-pre-major": false,
      ${1:+$1,}
      $SECTIONS
    }
  }
}
EOF
}

# ------------------------------------------------ released, below 1.0.0
repo=$tmp/below
root_config | init_repo "$repo" '{ ".": "0.3.0" }'

run_case feat 'feat: add a thing' crates/a.txt
has feat "$sum" '| `repository` | minor |'
has feat "$sum" '| Scope | Release from this PR |'
# The report says what it cannot see.
has feat "$sum" 'reads only the title'
has feat "$sum" 'BEGIN_COMMIT_OVERRIDE'
lacks feat "$out" '::warning::'

run_case fix 'fix(fleet): repair it' deploy/b.txt
has fix "$sum" '| `repository` | patch |'

run_case breaking 'feat(api)!: drop the route' crates/a.txt
has breaking "$sum" '| `repository` | minor (breaking, below 1.0.0) |'

# The one version covers every file: a docs change at the root releases a patch.
run_case root-docs 'docs: wording' README.md
has root-docs "$sum" '| `repository` | patch |'

run_case hidden 'ci: tweak' .github/x.yml
has hidden "$sum" '| `repository` | none (type `ci` is hidden) |'
has hidden "$out" "::warning::This PR uses the hidden type 'ci', so nothing is released"

run_case hidden-but-breaking 'chore!: drop it' crates/a.txt
has hidden-but-breaking "$sum" '| `repository` | minor (breaking, below 1.0.0) |'
lacks hidden-but-breaking "$out" '::warning::'

run_case not-conventional 'Add stuff' crates/a.txt
has not-conventional "$sum" '| `repository` | none (the title is not a conventional commit) |'
has not-conventional "$out" 'not a conventional commit'

# A lower-case type nobody configured is not called "hidden".
run_case unknown-type 'wip: x' crates/a.txt
has unknown-type "$out" "The type 'wip' is not one of"
lacks unknown-type "$out" 'hidden type'

run_case bare-revert 'Revert "feat: x"' crates/a.txt
has bare-revert "$out" "Retitle it 'revert: <subject>'"

# A scope is only compared with package names, and "." is not a scope.
run_case free-scope 'feat(hermes): x' crates/a.txt
lacks free-scope "$out" '::warning::'

# No commit at all: nothing to release.
git -C "$repo" checkout -q -B pr main
report no-commits 'feat: x'
has no-commits "$sum" 'This PR has no commits, so it releases nothing'

# release-please hands the root package every commit, an empty one included, so a
# commit with no changed file still releases.
run_case empty-commit 'feat: x'
has empty-commit "$sum" '| `repository` | minor |'

# release-please reads a renamed file by its new path only; with one package
# a rename still counts once.
mkdir -p "$repo/crates" && seq 1 40 >"$repo/crates/big.txt"
git -C "$repo" add -A && git -C "$repo" commit -q -m "add big" && git -C "$repo" branch -f main HEAD
git -C "$repo" checkout -q -B pr main
mkdir -p "$repo/deploy" && git -C "$repo" mv crates/big.txt deploy/big.txt && git -C "$repo" commit -q -m "case rename"
report rename 'fix: move the file'
has rename "$sum" '| `repository` | patch |'

# A file name that is not UTF-8 (skipped where the filesystem refuses it).
if touch "$tmp/probe"$'\xff' 2>/dev/null; then
  run_case non-utf8-name 'fix: x' crates/bad$'\xff'name
  has non-utf8-name "$sum" '| `repository` | patch |'
fi

# A title is text from whoever opened the PR: a second line must not become a
# workflow command.
run_case title-newline $'feat: x\n::error::boom' crates/a.txt
lacks title-newline "$out" '::error::'
lacks title-newline "$sum" '::error::'

# Without GITHUB_STEP_SUMMARY the report goes to stdout.
direct=$(env -u GITHUB_STEP_SUMMARY "$repo/tests/versioning-impact.sh" --title 'feat: x' main pr 2>&1)
has stdout-fallback "$direct" '### Versioning impact'

# Argument handling: each of these must exit 2.
script="$repo/tests/versioning-impact.sh"
expect_exit_2() {
  local label=$1
  shift
  "$script" "$@" >/dev/null 2>&1
  local code=$?
  [[ $code -eq 2 ]] || fail "$label: exit $code, want 2"
}
expect_exit_2 'no arguments'
expect_exit_2 'missing head' --title 'feat: x' main
expect_exit_2 'wrong flag' --subject 'feat: x' main pr
expect_exit_2 'unknown base' --title 'feat: x' no-such-ref pr
expect_exit_2 'base that looks like a flag' --title 'feat: x' --stat pr

# exclude-paths is not modelled: the report says so.
repo=$tmp/excluding
root_config '"exclude-paths": ["docs"]' | init_repo "$repo" '{ ".": "0.3.0" }'
run_case exclude-paths 'feat: x' crates/a.txt
has exclude-paths "$out" 'set exclude-paths, which this report does not model'

# ------------------------------------------------------- never released
repo=$tmp/first
root_config | init_repo "$repo" '{}'
run_case first-release 'feat: start' crates/a.txt
has first-release "$sum" '| `repository` | first release at 0.1.0 |'
run_case first-release-hidden 'ci: start' .github/x.yml
has first-release-hidden "$sum" '| `repository` | none (type `ci` is hidden) |'

# ------------------------------------------------------ above 1.0.0
repo=$tmp/above
root_config | init_repo "$repo" '{ ".": "1.2.0" }'
run_case above-breaking 'feat(api)!: drop the route' crates/a.txt
has above-breaking "$sum" '| `repository` | major |'
run_case above-feat 'feat: add a thing' crates/a.txt
has above-feat "$sum" '| `repository` | minor |'

# ------------------------------------------------- bump setting overrides
repo=$tmp/patch-for-feat
root_config '"bump-patch-for-minor-pre-major": true' | init_repo "$repo" '{ ".": "0.4.0" }'  # the later key wins
run_case patch-for-feat 'feat: x' crates/a.txt
has patch-for-feat "$sum" '| `repository` | patch (feat, below 1.0.0) |'

repo=$tmp/major-pre-1
root_config | sed 's/"bump-minor-pre-major": true/"bump-minor-pre-major": false/' | init_repo "$repo" '{ ".": "0.2.0" }'
run_case major-pre-1 'feat!: x' crates/a.txt
has major-pre-1 "$sum" '| `repository` | major |'

# ------------------------- settings at the top level, none on the package
repo=$tmp/toplevel
cat <<'EOF' | init_repo "$repo" '{ ".": "0.4.0" }'
{
  "initial-version": "0.5.0",
  "bump-minor-pre-major": true,
  "bump-patch-for-minor-pre-major": true,
  "changelog-sections": [
    { "type": "feat", "section": "Features" },
    { "type": "fix", "section": "Bug Fixes" },
    { "type": "ci", "section": "CI", "hidden": true }
  ],
  "packages": { ".": { "release-type": "simple" } }
}
EOF
run_case toplevel-patch-for-feat 'feat: x' crates/a.txt
has toplevel-patch-for-feat "$sum" '| `repository` | patch (feat, below 1.0.0) |'
run_case toplevel-hidden 'ci: x' crates/a.txt
has toplevel-hidden "$sum" '| `repository` | none (type `ci` is hidden) |'
repo=$tmp/toplevel-first
cat <<'EOF' | init_repo "$repo" '{}'
{
  "initial-version": "0.5.0",
  "changelog-sections": [{ "type": "feat", "section": "Features" }],
  "packages": { ".": { "release-type": "simple" } }
}
EOF
run_case toplevel-first-release 'feat: x' crates/a.txt
has toplevel-first-release "$sum" '| `repository` | first release at 0.5.0 |'

# -------------------------------------- a config that also names a package
repo=$tmp/mixed
mkdir -p "$repo/tools" "$repo/crates"
seq 1 40 >"$repo/tools/big.txt"
cat <<EOF | init_repo "$repo" '{ ".": "0.3.0", "tools": "0.1.0" }'
{
  "packages": {
    ".": { "release-type": "simple", "initial-version": "0.1.0", "bump-minor-pre-major": true, $SECTIONS },
    "tools": { "release-type": "simple", "initial-version": "0.1.0", "bump-minor-pre-major": true, $SECTIONS }
  }
}
EOF
# The root package gets every commit, so a change inside a named package's
# directory releases both.
run_case mixed-named-only 'fix(tools): x' tools/t.txt
has mixed-named-only "$sum" '| `tools` | patch |'
has mixed-named-only "$sum" '| `repository` | patch |'
run_case mixed-root-only 'fix: x' crates/a.txt
has mixed-root-only "$sum" '| `repository` | patch |'
lacks mixed-root-only "$sum" 'tools'
run_case mixed-both 'feat: x' crates/a.txt tools/t.txt
has mixed-both "$sum" '| `tools` | minor |'
has mixed-both "$sum" '| `repository` | minor |'
# A rename counts for its new path only: moving a file out of tools/ does not
# touch tools.
git -C "$repo" checkout -q -B pr main
mkdir -p "$repo/crates" && git -C "$repo" mv tools/big.txt crates/big.txt && git -C "$repo" commit -q -m "case rename"
report mixed-rename 'fix: move the file'
has mixed-rename "$sum" '| `repository` | patch |'
lacks mixed-rename "$sum" 'tools'
run_case mixed-scope-mismatch 'feat(tools): x' crates/a.txt
has mixed-scope-mismatch "$out" "title scope 'tools' names a module this PR does not touch"

# ------------------------------------------------- malformed config: exit 2
bad_config() { # <label> <config-json>
  local dir=$tmp/bad-$1
  printf '%s\n' "$2" | init_repo "$dir" '{}'
  git -C "$dir" checkout -q -b pr
  echo x >"$dir/x.txt"
  git -C "$dir" add -A
  git -C "$dir" commit -q -m pr
  (cd "$dir" && tests/versioning-impact.sh --title 'feat: x' main pr >/dev/null 2>"$tmp/err")
  local code=$?
  [[ $code -eq 2 ]] || fail "malformed config ($1): exit $code, want 2"
  [[ -s $tmp/err && $(<"$tmp/err") != *Traceback* ]] || fail "malformed config ($1): no clean error message: $(<"$tmp/err")"
}
bad_config array '[]'
bad_config package-not-object '{ "packages": { ".": "x" }, "changelog-sections": [{ "type": "feat" }] }'
bad_config sections-not-list '{ "packages": { ".": {} }, "changelog-sections": 5 }'
bad_config section-type-not-string '{ "packages": { ".": {} }, "changelog-sections": [{ "type": ["feat"] }] }'
bad_config no-sections '{ "packages": { ".": {} } }'
# The runner also parses the legacy ##[command] form, on stderr as well.
bad_config legacy-command '{ "packages": { "##[error]injected": {} } }'
lacks legacy-command "$(<"$tmp/err")" '##['

# --------------------------------------------- hostile values in the config
# Versions, section types and package names are text from the PR too; a newline
# in one must not start a workflow command in the output or the summary.
repo=$tmp/hostile
mkdir -p "$repo/ev::error::boom"
init_repo "$repo" '{}' <<'EOF'
{
  "packages": {
    ".": {
      "initial-version": "9.9.9\n::error::boom",
      "changelog-sections": [
        { "type": "feat" },
        { "type": "ci", "hidden": true },
        { "type": "zz\n::error::boom" }
      ]
    },
    "ev::error::boom": {
      "initial-version": "0.1.0",
      "changelog-sections": [{ "type": "feat" }, { "type": "ci", "hidden": true }, { "type": "zz\n::error::boom" }]
    }
  }
}
EOF

no_commands() { # <label>: only ::warning:: on stdout, no command in the summary
  local label=$1 line
  while IFS= read -r line; do
    [[ -z $line || $line == ::warning::* ]] || fail "$label: stray output line: $line"
  done <<<"$out"
  while IFS= read -r line; do
    [[ $line != ::* ]] || fail "$label: a summary line starts a command: $line"
  done <<<"$sum"
  lacks "$label" "$out" '::error::'
}

run_case hostile-hidden 'ci: x' crates/a.txt 'ev::error::boom/f.txt'
no_commands hostile-hidden
has hostile-hidden "$out" '::warning::'

run_case hostile-first-release 'feat: x' crates/a.txt
no_commands hostile-first-release
has hostile-first-release "$sum" 'first release at 9.9.9'

# Markup in a config value must not reach the summary as markup (a table cell
# break, a code span, HTML, a link).
repo=$tmp/markup
init_repo "$repo" '{}' <<'EOF'
{ "packages": { ".": { "initial-version": "9.9.9 | `x` <b>y</b> [l](http://u)", "changelog-sections": [{ "type": "feat" }] } } }
EOF
run_case markup 'feat: x' crates/a.txt
has markup "$sum" 'first release at 9.9.9'
lacks markup "$sum" '<b>'
lacks markup "$sum" '[l](http'
lacks markup "$sum" '`x`'

if [[ $failures -ne 0 ]]; then
  echo "versioning-impact-test: $failures failure(s)" >&2
  exit 1
fi
echo "versioning-impact-test: ok"
