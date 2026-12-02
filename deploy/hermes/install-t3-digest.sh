#!/usr/bin/env bash
# Retired: the T3 digest is installed by a component of the voice installer. This stub only
# names the replacement and exits non-zero, so a remembered command does not look like it worked.
cat >&2 <<'MSG'
install-t3-digest.sh was retired. Install the T3 digest with

  deploy/voice/install.sh t3-digest         (add --dry-run to see the files)
  deploy/voice/install.sh hermes-skills     (the t3-status skill that reads the digest)

and enable the timer by hand, which the installer never does:

  systemctl --user enable --now t3-digest.timer

See hermes/jobs/t3-digest/README.md.
MSG
exit 2
