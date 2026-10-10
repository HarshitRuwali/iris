# tests/foundation/

Hand-run checks for Part A of the Iris build. These are not part of any CI;
you run them by hand against real hosts (the Iris box, ubuntu-dev, T3) and
record the results in the vault note `agent-notes/iris/iris-build-and-tests.md`.

## reachability.sh (run on the Iris box)

Copy the script to the Iris box and run it there:

    scp tests/foundation/reachability.sh iris-box:
    ssh iris-box ./reachability.sh

It is read-only. Each check prints `ok` or `FAIL` with a short snippet of the
output, and the script exits non-zero if any check fails. The six checks:

1. ubuntu-dev A2A agent card: GET http://100.88.214.113:9900/.well-known/agent.json must contain an agent name field.
2. queue proxy status: GET http://100.88.214.113:8099/_proxy/status must report "active".
3. memory API health: GET http://100.114.215.78:8080/health must mention 1024.
4. matrix client versions: GET https://matrix.sp00fexpl01t.rocks/_matrix/client/versions must return the versions object.
5. T3 ingress: HTTPS to https://ubuntu-dev.tail23173d.ts.net/ must answer with HTTP 200 or a redirect (3xx).
6. anthropic egress: HTTPS to https://api.anthropic.com/ must return any three-digit HTTP status, i.e. the box can reach Anthropic at all.

## docs-consistency-test.sh (run locally)

Run it from anywhere in the repo; it cd's to the repo root itself:

    bash tests/docs-consistency-test.sh

It checks README.md and every file under docs/:

- Every backticked repo-relative path that starts with a known top-level dir
  (policy, docs, tests, hermes, deploy, crates, bins, python) must exist.
- Every relative Markdown link must resolve to an existing file.

Prints `MISSING path in ...` or `BROKEN link in ...` for problems and exits
non-zero if any are found.

## The rule: a check counts only once it has been seen to fail

A check is not trusted until you have watched it go red. Before recording a
check as passing, break its target on purpose (stop the service, point it at a
dead port), confirm the script reports FAIL and exits non-zero, then restore
the target and confirm it goes back to ok. Only after that round trip does the
passing result count for the vault note.
