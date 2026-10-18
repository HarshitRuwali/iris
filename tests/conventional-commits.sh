#!/usr/bin/env bash
# Conventional Commits check for PR titles and commit subjects (docs/releasing.md).
#   conventional-commits.sh --title "<subject>"      exit 0 if it matches, else 1
#   conventional-commits.sh --commits <base> <head>  warn about each non-merge commit in
#                                                    base..head that does not match; exits 0
#                                                    (2 if the range cannot be read)
# Anything else prints usage and exits 2. The warnings are GitHub Actions
# annotations (::warning::). They are advisory because older PRs carry commits
# written before the convention. A range that cannot be read is an error, not a
# pass: a check that did not run must not look like one that did.
set -u

TYPES='feat|fix|perf|refactor|docs|test|build|ci|chore|style|revert'
# type, optional lowercase scope, optional "!" for a breaking change, ": ", description.
PATTERN="^($TYPES)(\\([a-z0-9][a-z0-9._/-]*\\))?!?: [^ ].*"
# The revert button on GitHub writes: Revert "<original subject>"
REVERT_PREFIX='Revert "'

usage() {
  cat >&2 <<'USAGE'
usage: conventional-commits.sh --title "<subject>"
       conventional-commits.sh --commits <base> <head>
USAGE
  exit 2
}

# Control characters are dropped from every title and subject before it is
# matched or printed, so a carriage return cannot start a second workflow command.
clean() {
  printf '%s' "$1" | LC_ALL=C tr -d '\000-\037\177'
}

is_conventional() {
  [[ $1 =~ $PATTERN ]] || [[ $1 == "$REVERT_PREFIX"* ]]
}

check_title() {
  local title
  title="$(clean "$1")"
  if is_conventional "$title"; then
    return 0
  fi
  echo "Not a Conventional Commit: \"$title\". Expected: type(scope): description, where type is one of ${TYPES//|/, }, the scope is optional and lowercase, and \"!\" before the colon marks a breaking change. Example: fix(fleet): handle a missing key. See docs/releasing.md." >&2
  return 1
}

check_commits() {
  local base=$1 head=$2 shas sha subject checked=0 bad=0
  if ! shas="$(git rev-list --no-merges "$base..$head" 2>&1)"; then
    echo "cannot list commits in $(clean "$base..$head"), so none were checked: $(clean "${shas%%$'\n'*}")" >&2
    return 2
  fi
  while read -r sha; do
    [ -n "$sha" ] || continue
    subject="$(clean "$(git log -1 --format=%s "$sha")")"
    checked=$((checked + 1))
    if ! is_conventional "$subject"; then
      bad=$((bad + 1))
      # % must be escaped in a workflow command message.
      echo "::warning title=Not a Conventional Commit::${sha:0:7} \"${subject//%/%25}\" will not appear in the release notes unless the PR is squash-merged with a conventional title"
    fi
  done <<<"$shas"
  echo "checked $checked commits in $(clean "$base..$head"), $bad not conventional"
  return 0
}

[ $# -ge 1 ] || usage
case "$1" in
  --title)
    [ $# -eq 2 ] || usage
    check_title "$2"
    ;;
  --commits)
    [ $# -eq 3 ] || usage
    check_commits "$2" "$3"
    ;;
  *) usage ;;
esac
