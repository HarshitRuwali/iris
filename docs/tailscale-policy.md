# Tailscale policy for `tag:iris` (A0-S10, applied in A1)

Draft fragment to merge into the tailnet policy. Harshit saves it; the editor
runs the `tests` on every save. Addresses: ubuntu-dev `100.88.214.113`,
memory API `100.114.215.78`, the Matrix VM's tailnet address once it exists
(A3), T3 is ubuntu-dev. Replace `<harshit-login>` and `<rahul-laptop>` with
the real identities; this file never holds them.

```jsonc
{
  "tagOwners": {
    "tag:iris": ["autogroup:admin"]
  },
  "grants": [
    // Harshit's own devices reach the box's HTTPS endpoint only
    { "src": ["<harshit-login>"], "dst": ["tag:iris"], "ip": ["tcp:443"] },
    // the box reaches exactly what Iris needs
    { "src": ["tag:iris"], "dst": ["100.88.214.113"], "ip": ["tcp:9900", "tcp:8099", "tcp:443", "tcp:3773"] },
    { "src": ["tag:iris"], "dst": ["100.114.215.78"], "ip": ["tcp:8080"] }
    // A3 adds: { "src": ["tag:iris"], "dst": ["<matrix-tailnet-ip>"], "ip": ["tcp:443"] }
    // A4 adds: { "src": ["tag:iris"], "dst": ["<registry-tailnet-ip>"], "ip": ["tcp:443"] }
  ],
  "tests": [
    { "src": "<harshit-login>", "accept": ["tag:iris:443"], "deny": ["tag:iris:22", "tag:iris:8642"] },
    { "src": "tag:iris", "accept": ["100.88.214.113:9900", "100.88.214.113:8099", "100.114.215.78:8080"],
      "deny": ["100.81.62.35:8006", "100.81.62.35:22", "100.88.214.113:22"] },
    { "src": "tag:work", "deny": ["tag:iris:443", "tag:iris:22"] },
    { "src": "<rahul-laptop>", "deny": ["tag:iris:443"] }
  ]
}
```

Notes:

- `tag:iris` gets no subnet route and no grant to the hypervisor; the deny
  tests pin that. Today skullsiants is an untagged member device with the
  whole tailnet; this is a tightening (plan section 14).
- Rule 4 of the existing policy names `tag:t7920`, not `autogroup:tagged`
  (see the vault note "Tailscale policy and tags"); do not reintroduce
  `autogroup:tagged` as a source.
- SSH to the box for Harshit: add `"tag:iris:22"` to his accept list only if
  he wants SSH over the tailnet; the draft denies it so the test fails loudly
  if it is added by accident.
```
