#!/usr/bin/env bash
# Sign Hermes in to T3 Code's MCP endpoint without a browser. Runs `hermes mcp login`,
# approves its OAuth request with a one-time pairing token from `t3 auth pairing create`
# through T3's decision route, and delivers the redirect to Hermes's local callback. T3 keeps
# the sign-in for 30 days; run this again when it lapses (the gateway logs "failed initial
# authentication" for the server) or after `t3 auth session revoke`. Needs `hermes` and `t3`
# on PATH, python3, curl, and the T3 server running. Nothing secret is printed: the pairing
# token and the redirect (which carries the code) stay in a private temp dir that is removed.
# See docs/hermes-t3code.md.
#
# Usage: t3-mcp-login.sh [--server NAME] [--access LEVEL] [--t3-url URL] [--dry-run]
#   --server NAME   the mcp_servers entry in ~/.hermes/config.yaml (default: t3code)
#   --access LEVEL  what threads started by Hermes may do: read-only, approval-required,
#                   auto-accept-edits, auto or full-access (default: auto)
#   --t3-url URL    the T3 server (default: the entry's url without /mcp, else
#                   http://100.71.146.71:3773)
#   --dry-run       print the steps; mint nothing, sign in to nothing
set -euo pipefail

server="t3code"
access="auto"
t3_url=""
dry=0
while [ $# -gt 0 ]; do
  case "$1" in
    --server) server="$2"; shift 2 ;;
    --access) access="$2"; shift 2 ;;
    --t3-url) t3_url="$2"; shift 2 ;;
    --dry-run) dry=1; shift ;;
    -h | --help) sed -n '2,17p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done
case "$access" in
  read-only | approval-required | auto-accept-edits | auto | full-access) ;;
  *) echo "bad --access: $access" >&2; exit 2 ;;
esac

config="${HERMES_CONFIG:-$HOME/.hermes/config.yaml}"
if [ -z "$t3_url" ] && [ -r "$config" ]; then
  # the url: line that follows "  <server>:" in the mcp_servers block, without /mcp
  t3_url=$(awk -v s="  $server:" '$0 == s { on = 1; next } on && $1 == "url:" { print $2; exit }' "$config")
  t3_url="${t3_url%/mcp}"
fi
t3_url="${t3_url:-http://100.71.146.71:3773}"
scopes=(--scope orchestration:read)
[ "$access" != "read-only" ] && scopes+=(--scope orchestration:operate)

if [ "$dry" -eq 1 ]; then
  echo "+ t3 auth pairing create ${scopes[*]} --ttl 10m --label hermes-mcp --json"
  echo "+ hermes mcp login $server --flow browser   (in the background, prints the authorize URL)"
  echo "+ POST $t3_url/oauth/mcp/decision   (pairing-code, access $access)"
  echo "+ GET <redirect to Hermes's 127.0.0.1 callback>"
  exit 0
fi

umask 077
work=$(mktemp -d)
login_pid=""
pairing_id=""
cleanup() {
  [ -n "$login_pid" ] && kill "$login_pid" 2>/dev/null
  [ -n "$pairing_id" ] && t3 auth pairing revoke "$pairing_id" >/dev/null 2>&1
  rm -rf "$work"
}
trap cleanup EXIT

t3 auth pairing create "${scopes[@]}" --ttl 10m --label hermes-mcp --json > "$work/pairing.json"
pairing_id=$(python3 -I -c 'import json,sys; print(json.load(open(sys.argv[1]))["id"])' "$work/pairing.json")

# Hermes registers its OAuth client, prints the authorize URL and waits on a loopback port.
BROWSER=/bin/true DISPLAY='' hermes mcp login "$server" --flow browser < /dev/null > "$work/login.out" 2>&1 &
login_pid=$!
url=""
for _ in $(seq 1 60); do
  url=$(grep -o -m1 "$t3_url/oauth/mcp/authorize?[^ ]*" "$work/login.out" || true)
  [ -n "$url" ] && break
  kill -0 "$login_pid" 2>/dev/null || break
  sleep 1
done
if [ -z "$url" ]; then
  echo "hermes mcp login $server printed no authorize URL for $t3_url:" >&2
  sed -E 's/([A-Za-z0-9_-]{32,})/<redacted>/g' "$work/login.out" >&2
  exit 1
fi

# Approve as the sign-in page would: the authorization request plus the pairing token.
python3 -I - "$url" "$work/pairing.json" "$access" "$t3_url" > "$work/redirect.url" <<'PY'
import json, sys, urllib.error, urllib.parse, urllib.request
url, pairing, access, t3_url = sys.argv[1:5]
query = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(url).query))
keys = ("response_type", "client_id", "redirect_uri", "code_challenge", "code_challenge_method", "state", "resource")
body = {
    "authorization": {k: query[k] for k in keys if k in query},
    "decision": {"_tag": "pairing-code", "access": access, "code": json.load(open(pairing))["credential"]},
}
req = urllib.request.Request(
    t3_url + "/oauth/mcp/decision",
    data=json.dumps(body).encode(),
    headers={"Content-Type": "application/json", "Accept": "application/json"},
    method="POST",
)
try:
    with urllib.request.urlopen(req, timeout=15) as resp:
        print(json.load(resp)["redirectTo"])
except urllib.error.HTTPError as e:
    sys.exit(f"T3 refused the approval: HTTP {e.code} {e.read().decode()[:200]}")
PY
pairing_id=""  # consumed by the approval; nothing to revoke
curl -s -o /dev/null --max-time 10 "$(cat "$work/redirect.url")"

for _ in $(seq 1 60); do
  kill -0 "$login_pid" 2>/dev/null || break
  sleep 1
done
if wait "$login_pid"; then
  login_pid=""
  grep -o "Authenticated.*" "$work/login.out" || echo "Authenticated"
  echo "Hermes is signed in to $t3_url as the MCP server $server with access $access; the sign-in lasts 30 days."
else
  login_pid=""
  echo "hermes mcp login $server did not finish:" >&2
  sed -E 's/([A-Za-z0-9_-]{32,})/<redacted>/g; s/(code|state)=[^& ]+/\1=<redacted>/g' "$work/login.out" >&2
  exit 1
fi
