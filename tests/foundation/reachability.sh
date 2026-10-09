#!/usr/bin/env bash
# A0-S4 / A0-T2: run ON THE IRIS BOX. Read-only. Every check must print ok.
# Usage: tests/foundation/reachability.sh   (exit 0 only if all six pass)
set -u
fail=0
check() { # name, expected-regex, command...
  local name="$1" want="$2"; shift 2
  local out; out="$("$@" 2>&1)"
  if printf '%s' "$out" | grep -qE "$want"; then echo "ok    $name"; else echo "FAIL  $name :: ${out:0:160}"; fail=1; fi
}
check "ubuntu-dev A2A agent card"   '"name"|agent'          curl -s --max-time 5 http://100.88.214.113:9900/.well-known/agent.json
check "queue proxy status"         '"active"'              curl -s --max-time 5 http://100.88.214.113:8099/_proxy/status
check "memory API health"          '1024'                  curl -s --max-time 5 http://100.114.215.78:8080/health
check "matrix client versions"     '"versions"'            curl -s --max-time 8 https://matrix.sp00fexpl01t.rocks/_matrix/client/versions
check "T3 ingress"                 '^(200|30[0-9])$'       curl -s --max-time 8 -o /dev/null -w '%{http_code}' https://ubuntu-dev.tail23173d.ts.net/
check "anthropic egress"           '^[0-9]{3}$'            curl -s --max-time 8 -o /dev/null -w '%{http_code}' https://api.anthropic.com/
exit $fail
