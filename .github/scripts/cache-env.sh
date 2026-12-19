#!/usr/bin/env bash
# Chooses the persistent cache directories of a job on the self-hosted runner and exports them
# for the later steps (GITHUB_ENV; plain `export` lines on stdout when GITHUB_ENV is unset).
#
#   cache-env.sh [<job>]     <job> names the job's own cargo target directory (default: none)
#
# Caches written by a pull_request run live under .../pr/..., every other run (push to master,
# manual run) under .../main/...: a pull request can never write what a master build reuses,
# and master jobs never read the pr trees. Layout, with ROOT = $CI_CACHE_ROOT (/srv/ci-cache):
#
#   ROOT/cargo/<scope>        CARGO_HOME (registry, git checkouts, cargo and rustup binaries)
#   ROOT/cargo/<scope>/rustup RUSTUP_HOME (the toolchain)
#   ROOT/target/<scope>/<runner>/<job>
#                             CARGO_TARGET_DIR (incremental builds), one per runner
#   ROOT/uv/<scope>/cache     UV_CACHE_DIR
#   ROOT/uv/<scope>/python    UV_PYTHON_INSTALL_DIR
#   ROOT/pre-commit/<scope>   PRE_COMMIT_HOME
#   ROOT/sherpa/<scope>       CI_SHERPA_DIR (see fetch-sherpa.sh)
#
# Runners on the same machine share every cache except the target directory: cargo locks a
# target directory only while it builds, so a second job building other sources into the same
# one could replace a test binary between another job's build and its run. <runner> is
# RUNNER_NAME, lower-cased, anything outside [a-z0-9-] replaced by '-' ("local" when unset).
#
# A target directory larger than CI_TARGET_MAX_GB (default 6) is removed before the build, so
# the disk of a long-lived runner cannot fill up; the next build starts cold.
set -euo pipefail

job=${1:-}
root=${CI_CACHE_ROOT:-/srv/ci-cache}
max_gb=${CI_TARGET_MAX_GB:-6}
runner=$(printf '%s' "${RUNNER_NAME:-local}" | tr '[:upper:]' '[:lower:]' | tr -c 'a-z0-9-' '-')
case "${GITHUB_EVENT_NAME:-}" in
  pull_request) scope="pr" ;;
  *) scope="main" ;;
esac

emit() {
  if [[ -n ${GITHUB_ENV:-} ]]; then
    printf '%s=%s\n' "$1" "$2" >>"$GITHUB_ENV"
  else
    printf 'export %s=%q\n' "$1" "$2"
  fi
}

cargo_home=$root/cargo/$scope
dirs=("$cargo_home/rustup" "$root/uv/$scope/cache" "$root/uv/$scope/python"
  "$root/pre-commit/$scope" "$root/sherpa/$scope")
if [[ -n $job ]]; then
  [[ $job =~ ^[a-z0-9-]+$ ]] || {
    echo "cache-env: bad job name '$job'" >&2
    exit 2
  }
  target=$root/target/$scope/$runner/$job
  dirs+=("$target")
fi
mkdir -p "${dirs[@]}"

emit CI_CACHE_SCOPE "$scope"
emit CARGO_HOME "$cargo_home"
emit RUSTUP_HOME "$cargo_home/rustup"
emit UV_CACHE_DIR "$root/uv/$scope/cache"
emit UV_PYTHON_INSTALL_DIR "$root/uv/$scope/python"
emit PRE_COMMIT_HOME "$root/pre-commit/$scope"
emit CI_SHERPA_DIR "$root/sherpa/$scope"
if [[ -n $job ]]; then
  emit CARGO_TARGET_DIR "$target"
  used_kb=$(du -sk "$target" | cut -f1)
  if ((used_kb > max_gb * 1024 * 1024)); then
    echo "cache-env: $target is $((used_kb / 1024 / 1024)) GB, over $max_gb GB: clearing it" >&2
    find "$target" -mindepth 1 -delete
  fi
fi
echo "cache-env: scope $scope${job:+, target $target}" >&2
