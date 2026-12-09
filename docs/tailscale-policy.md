# Tailscale policy for `tag:iris` (A0-S10, applied in A1)

Draft fragment to merge into the tailnet policy. The owner saves it; the editor
runs the `tests` on every save. Addresses: devbox `100.64.0.2`,
memory API `100.64.0.3`, the Matrix VM's tailnet address once it exists
(A3), T3 is devbox. Replace `<owner-login>` and `<guest-laptop>` with
the real identities; this file never holds them.

```jsonc
{
  "tagOwners": {
    "tag:iris": ["autogroup:admin"]
  },
  "grants": [
    // the owner's own devices reach the box's HTTPS endpoint only
    { "src": ["<owner-login>"], "dst": ["tag:iris"], "ip": ["tcp:443"] },
    // the box reaches exactly what Iris needs
    { "src": ["tag:iris"], "dst": ["100.64.0.2"], "ip": ["tcp:9900", "tcp:8099", "tcp:443", "tcp:3773"] },
    { "src": ["tag:iris"], "dst": ["100.64.0.3"], "ip": ["tcp:8080"] }
    // A3 adds: { "src": ["tag:iris"], "dst": ["<matrix-tailnet-ip>"], "ip": ["tcp:443"] }
    // A4 adds: { "src": ["tag:iris"], "dst": ["<registry-tailnet-ip>"], "ip": ["tcp:443"] }
  ],
  "tests": [
    { "src": "<owner-login>", "accept": ["tag:iris:443"], "deny": ["tag:iris:22", "tag:iris:8642"] },
    { "src": "tag:iris", "accept": ["100.64.0.2:9900", "100.64.0.2:8099", "100.64.0.3:8080"],
      "deny": ["100.64.0.4:8006", "100.64.0.4:22", "100.64.0.2:22"] },
    { "src": "tag:work", "deny": ["tag:iris:443", "tag:iris:22"] },
    { "src": "<guest-laptop>", "deny": ["tag:iris:443"] }
  ]
}
```

Notes:

- `tag:iris` gets no subnet route and no grant to the hypervisor; the deny
  tests pin that. Today deskbox is an untagged member device with the
  whole tailnet; this is a tightening (plan section 14).
- Rule 4 of the existing policy names `tag:server`, not `autogroup:tagged`
  (see the vault note "Tailscale policy and tags"); do not reintroduce
  `autogroup:tagged` as a source.
- SSH to the box for the owner: add `"tag:iris:22"` to his accept list only if
  he wants SSH over the tailnet; the draft denies it so the test fails loudly
  if it is added by accident.
```
