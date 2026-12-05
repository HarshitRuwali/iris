# tests/hosts/

Hand-run checks for Part A of the Iris build. These are not part of any CI;
you run them by hand against real hosts (the Iris box, devbox, T3) and
record the results in the vault note `agent-notes/iris/iris-build-and-tests.md`.

## reachability.sh (run on the Iris box)

Copy the script to the Iris box and run it there, with the endpoints of your own setup
in the environment (base URLs, no trailing slash; the names below are the only inputs):

    scp tests/hosts/reachability.sh iris-box:
    ssh iris-box 'IRIS_CHECK_A2A_URL=http://worker.example:9900 IRIS_CHECK_QUEUE_URL=http://worker.example:8099 ./reachability.sh'

It is read-only. Each check prints `ok`, `FAIL` with a short snippet of the output,
or `skip` when its variable is unset (there are no defaults). The script exits
non-zero if any check that ran fails, and also when none of the five endpoint
checks ran, so a run with nothing configured never passes. The checks:

1. worker A2A agent card (`IRIS_CHECK_A2A_URL`): GET `/.well-known/agent.json` must contain an agent name field.
2. queue proxy status (`IRIS_CHECK_QUEUE_URL`): GET `/_proxy/status` must report "active".
3. memory API health (`IRIS_CHECK_MEMORY_URL`): GET `/health` must mention 1024.
4. matrix client versions (`IRIS_CHECK_MATRIX_URL`): GET `/_matrix/client/versions` must return the versions object.
5. T3 ingress (`IRIS_CHECK_T3_URL`): GET `/` must answer with HTTP 200 or a redirect (3xx).
6. anthropic egress (always runs): HTTPS to https://api.anthropic.com/ must return any three-digit HTTP status, i.e. the box can reach Anthropic at all. It does not count as a configured endpoint.

## The rule: a check counts only once it has been seen to fail

A check is not trusted until you have watched it go red. Before recording a
check as passing, break its target on purpose (stop the service, point it at a
dead port), confirm the script reports FAIL and exits non-zero, then restore
the target and confirm it goes back to ok. Only after that round trip does the
passing result count for the vault note.
