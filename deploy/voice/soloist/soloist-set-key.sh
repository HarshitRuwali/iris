#!/usr/bin/env bash
# Store the Spotify Soloist developer API key for soloist.service without echoing it:
# ~/.config/soloist/soloist.env (0600, SOLOIST_API_KEY=...). Installed as
# ~/.local/bin/soloist-set-key; run it in a terminal on the box and paste the key from
# the "Soloist API Key" page of the Spotify for Developers dashboard.
set -euo pipefail

case "${1:-}" in
  -h | --help)
    echo "usage: soloist-set-key   (prompts for the key; nothing is shown or logged)"
    exit 0
    ;;
esac

echo "Paste the Soloist API key from developer.spotify.com (Soloist API Key page)."
echo "It will not be shown. Press Enter when done."
# A key piped in without a final line break is still read: read then returns non-zero.
IFS= read -r -s key || [ -n "$key" ] || key=""
echo
if [ -z "$key" ]; then
  echo "No key entered; nothing changed."
  exit 1
fi
umask 077
mkdir -p "$HOME/.config/soloist"
printf 'SOLOIST_API_KEY=%s\n' "$key" >"$HOME/.config/soloist/soloist.env.tmp"
mv "$HOME/.config/soloist/soloist.env.tmp" "$HOME/.config/soloist/soloist.env"
unset key
echo "Saved. Start or restart the speaker: systemctl --user restart soloist"
