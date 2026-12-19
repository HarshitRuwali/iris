#!/usr/bin/env bash
# The helper scripts of the CI workflow (.github/scripts/): which jobs a change runs
# (changed-paths.sh), where a pull request and a master build keep their caches (cache-env.sh)
# and the sherpa-onnx library fetch (fetch-sherpa.sh, against a local archive). Runs against a
# throwaway git repository and cache root; needs git, tar and bzip2.
set -u
# Under GitHub Actions the scripts write to these files instead of stdout, and a write would
# leak this test's scratch paths into the rest of the job: run them as outside a workflow.
unset GITHUB_ENV GITHUB_OUTPUT GITHUB_PATH GITHUB_EVENT_NAME CI_CACHE_ROOT CI_CACHE_SCOPE \
  CARGO_HOME RUSTUP_HOME CARGO_TARGET_DIR UV_CACHE_DIR UV_PYTHON_INSTALL_DIR PRE_COMMIT_HOME \
  CI_SHERPA_DIR SHERPA_ONNX_LIB_DIR CI_TARGET_MAX_GB RUNNER_NAME
cd "$(dirname "$0")/.." || exit 1
repo=$PWD
fail=0
bad() { echo "FAIL: $*"; fail=1; }
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

# --- changed-paths.sh over a scratch history
g=$tmp/g
mkdir -p "$g"
git -C "$g" init -q -b master
git -C "$g" config user.email t@example.invalid
git -C "$g" config user.name t
git -C "$g" config commit.gpgsign false
commit_file() { # <path> : commit one new line in <path>, print the commit
  mkdir -p "$g/$(dirname "$1")"
  echo "$RANDOM" >>"$g/$1"
  git -C "$g" add -A
  git -C "$g" commit -q -m x
  git -C "$g" rev-parse HEAD
}
base=$(commit_file README.md)
out_of() { (cd "$g" && "$repo/.github/scripts/changed-paths.sh" "$@" | tr '\n' ' '); }
check() { # <label> <expected> <event> <base> <head>
  local got
  got=$(out_of "$3" "$4" "$5")
  [[ $got == "$2 " ]] || bad "changed-paths $1: expected '$2', got '$got'"
}
head=$(commit_file docs/notes.md)
check "docs only" "rust=false python=true" pull_request "$base" "$head"
check "a push of docs only still runs everything" "rust=true python=true" push "$base" "$head"
head=$(commit_file services/iris-listen/src/main.rs)
check "a rust source" "rust=true python=true" pull_request "$base" "$head"
head=$(commit_file Cargo.lock)
check "a lockfile after the rust source" "rust=true python=true" pull_request "$base" "$head"
solo=$(git -C "$g" rev-parse HEAD~1)
check "the lockfile alone" "rust=true python=false" pull_request "$solo" "$head"
check "an unreadable range runs everything" "rust=true python=true" pull_request "$base" deadbeef
check "no range runs everything" "rust=true python=true" pull_request "" ""

# --- cache-env.sh keeps the pull request and master trees apart
root=$tmp/cache
env_of() { # <event> <job> : the exported lines
  GITHUB_EVENT_NAME=$1 CI_CACHE_ROOT=$root "$repo/.github/scripts/cache-env.sh" "$2" 2>/dev/null
}
pr=$(env_of pull_request rust)
main=$(env_of push rust)
for var in CARGO_HOME RUSTUP_HOME CARGO_TARGET_DIR UV_CACHE_DIR UV_PYTHON_INSTALL_DIR PRE_COMMIT_HOME CI_SHERPA_DIR; do
  grep -q "^export $var=.*/pr" <<<"$pr" || bad "cache-env: $var is not under a pr/ tree for a pull request"
  grep -q "^export $var=.*/main" <<<"$main" || bad "cache-env: $var is not under a main/ tree for a push"
  grep -q "^export $var=.*/main" <<<"$pr" && bad "cache-env: $var of a pull request names a main/ tree"
done
grep -q "^export CARGO_TARGET_DIR=$root/target/pr/local/rust\$" <<<"$pr" || bad "cache-env: the pr target is not $root/target/pr/local/rust"
[[ -d $root/target/main/local/rust && -d $root/cargo/pr ]] || bad "cache-env: the cache directories were not created"
# each runner builds into a target directory of its own; every other cache is shared
one=$(RUNNER_NAME=gh-runner env_of pull_request rust)
two=$(RUNNER_NAME="GH Runner_2" env_of pull_request rust)
grep -q "^export CARGO_TARGET_DIR=$root/target/pr/gh-runner/rust\$" <<<"$one" || bad "cache-env: runner one's target is not its own: $one"
grep -q "^export CARGO_TARGET_DIR=$root/target/pr/gh-runner-2/rust\$" <<<"$two" || bad "cache-env: runner two's name is not made safe: $two"
[[ $(grep -v CARGO_TARGET_DIR <<<"$one") == $(grep -v CARGO_TARGET_DIR <<<"$two") ]] || bad "cache-env: runners do not share the other caches"
CI_CACHE_ROOT=$root "$repo/.github/scripts/cache-env.sh" 'bad job' >/dev/null 2>&1 && bad "cache-env: accepted a bad job name"
# a target over the limit is cleared
echo x >"$root/target/main/local/rust/file"
GITHUB_EVENT_NAME=push CI_CACHE_ROOT=$root CI_TARGET_MAX_GB=0 "$repo/.github/scripts/cache-env.sh" rust >/dev/null 2>&1
[[ ! -e $root/target/main/local/rust/file ]] || bad "cache-env: an oversized target was not cleared"

# --- fetch-sherpa.sh against a local archive
version=$(sed -nE 's/^sherpa-onnx = \{ version = "=([0-9.]+)".*/\1/p' services/iris-listen/Cargo.toml)
stem=sherpa-onnx-v$version-linux-x64-static-lib
mkdir -p "$tmp/a/$stem/lib"
echo lib >"$tmp/a/$stem/lib/libsherpa-onnx-c-api.a"
tar -C "$tmp/a" -cjf "$tmp/$stem.tar.bz2" "$stem"
sherpa_out=$(GITHUB_EVENT_NAME=push CI_SHERPA_DIR=$tmp/sherpa SHERPA_ARCHIVE_URL=file://$tmp/$stem.tar.bz2 \
  .github/scripts/fetch-sherpa.sh 2>/dev/null)
[[ $sherpa_out == "export SHERPA_ONNX_LIB_DIR=$tmp/sherpa/v$version/lib" ]] || bad "fetch-sherpa: printed '$sherpa_out'"
[[ -f $tmp/sherpa/v$version/lib/libsherpa-onnx-c-api.a ]] || bad "fetch-sherpa: the library is not in place"
# a second run reuses it: with the archive gone it must still succeed
rm "$tmp/$stem.tar.bz2"
CI_SHERPA_DIR=$tmp/sherpa SHERPA_ARCHIVE_URL=file://$tmp/$stem.tar.bz2 .github/scripts/fetch-sherpa.sh >/dev/null 2>&1 \
  || bad "fetch-sherpa: a cached library was downloaded again"

[[ $fail -eq 0 ]] && echo "ci-scripts-test: ok"
exit "$fail"
