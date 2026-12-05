#!/usr/bin/env bash
# A0-S4 / A0-T2: run ON THE IRIS BOX. Read-only. Every check that runs must print ok.
# Usage: IRIS_CHECK_A2A_URL=... tests/hosts/reachability.sh
#   Each endpoint comes from an environment variable with no default, as a base URL without a
#   trailing slash. A check whose variable is unset is reported as skipped. Exit 0 only if at
#   least one of these checks ran and every check that ran passed.
#   IRIS_CHECK_A2A_URL     worker A2A agent (GET /.well-known/agent.json)
#   IRIS_CHECK_QUEUE_URL   model queue proxy (GET /_proxy/status)
#   IRIS_CHECK_MEMORY_URL  memory API (GET /health)
#   IRIS_CHECK_MATRIX_URL  Matrix homeserver (GET /_matrix/client/versions)
#   IRIS_CHECK_T3_URL      T3 Code ingress (GET /)
#   The Anthropic egress check always runs and does not count toward "at least one".
set -u
fail=0
ran=0
check() { # name, expected-regex, command...
  local name="$1" want="$2"; shift 2
  local out; out="$("$@" 2>&1)"
  if printf '%s' "$out" | grep -qE "$want"; then echo "ok    $name"; else echo "FAIL  $name :: ${out:0:160}"; fail=1; fi
}
skip() { echo "skip  $1 ($2 is not set)"; }
# name, variable name, expected-regex, path, curl options...
endpoint() {
  local name="$1" var="$2" want="$3" path="$4"; shift 4
  local base="${!var:-}"
  if [ -z "$base" ]; then skip "$name" "$var"; return; fi
  ran=$((ran + 1))
  check "$name" "$want" curl -s "$@" "${base%/}$path"
}
endpoint "worker A2A agent card" IRIS_CHECK_A2A_URL    '"name"|agent'    /.well-known/agent.json --max-time 5
endpoint "queue proxy status"    IRIS_CHECK_QUEUE_URL  '"active"'        /_proxy/status          --max-time 5
endpoint "memory API health"     IRIS_CHECK_MEMORY_URL '1024'            /health                 --max-time 5
endpoint "matrix client versions" IRIS_CHECK_MATRIX_URL '"versions"'     /_matrix/client/versions --max-time 8
endpoint "T3 ingress"            IRIS_CHECK_T3_URL     '^(200|30[0-9])$' /                       --max-time 8 -o /dev/null -w '%{http_code}'
check "anthropic egress"           '^[0-9]{3}$'            curl -s --max-time 8 -o /dev/null -w '%{http_code}' https://api.anthropic.com/
if [ "$ran" -eq 0 ]; then echo "FAIL  nothing was checked: set at least one IRIS_CHECK_*_URL (see the header)"; exit 1; fi
exit $fail
