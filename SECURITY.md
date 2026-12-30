# Security policy

Iris is a personal home project that one person maintains in spare time. There is no
service level: reports are read and answered when time allows, and no fix date is promised.

## Reporting a vulnerability

Report privately through GitHub: open the repository's **Security** tab and choose
**Report a vulnerability** (GitHub private vulnerability reporting). Do not open a public
issue or pull request for a vulnerability, and do not post exploit details anywhere public
until a fix is released or the report is closed.

A useful report says which file or component is affected, the version or commit, the steps
to reproduce it, and what an attacker gains. A proof of concept that runs against your own
machine is enough; do not test against anyone else's installation.

If the Security tab offers no private reporting (the setting is off), open a public issue
that says only that you have a security report and asks for a private channel. Put no
details in it.

## In scope

- Code and scripts in this repository: the voice loop (`services/`, `libs/`), the Hermes
  plugins, skills and jobs (`hermes/`), the install and deploy files (`deploy/`) and the
  agent skills (`skills/`).
- A credential, token, key or personal value committed to the repository or its history.
- A way for text or audio that should be ignored (a mail body, a web page, a voice that is
  not the owner's, a Matrix message from another account) to run a command, change a
  setting, or reach an account or tool that the design says it must not.
- A way around a documented guard: the approval bridge ([docs/approval-bridge.md](docs/approval-bridge.md)),
  the tier policy (`policy/tiers.yaml`), the destructive-request rules, or the voiceprint
  gate ([docs/voice/voiceprint-gate.md](docs/voice/voiceprint-gate.md)).

## Out of scope

- Hermes, Matrix, Tailscale, sherpa-onnx, T3 Code and other upstream projects: report those
  to their own maintainers. A bug in how Iris uses them is in scope.
- A machine that someone else installed, configured or exposed. Iris is meant to run on
  your own machine on your own network; the settings it needs are described in
  [docs/site-settings.md](docs/site-settings.md).
- Anyone with physical access to the machine, its microphone or its logged-in session.
- Denial of service by playing loud or repeated audio near the microphone.
- Findings that need a root or already-compromised account on the machine.
- The limits listed under "What does not work yet" in the [README](README.md).

## What happens next

You get an acknowledgement when the report is read. A confirmed issue is fixed on a branch,
released through the normal release flow ([docs/releasing.md](docs/releasing.md)) and, if you
wish, credited in the release notes by the name you choose.

Only the latest release (the `master` branch) is supported.
