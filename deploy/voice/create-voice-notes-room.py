#!/usr/bin/env python3
"""Create the private, encrypted Matrix room "Iris voice notes" as @iris.

Every voice session with Iris at the desk (recording, transcript, her reply) is posted to
this room by iris-voice-relay. This script creates it once and saves the room id.

Dry run by default: it prints the request (token redacted) and changes nothing. With
--apply it creates the room, invites the user and writes the room id to
$IRIS_DATA_DIR/voice-notes-room (default ~/.local/share/iris/voice-notes-room).

Reads MATRIX_HOMESERVER, MATRIX_ACCESS_TOKEN and MATRIX_USER_ID from the Hermes env file
(HERMES_ENV_FILE, default ~/.hermes/.env) in-process. The token is never printed.
The invited user is the first entry of MATRIX_ALLOWED_USERS, or --invite.
"""

import argparse
import json
import os
import pathlib
import sys
import urllib.error
import urllib.request

HOME = pathlib.Path.home()
DATA = pathlib.Path(os.environ.get("IRIS_DATA_DIR", HOME / ".local/share/iris"))
ROOM_FILE = DATA / "voice-notes-room"
ENV_FILE = pathlib.Path(os.environ.get("HERMES_ENV_FILE", HOME / ".hermes/.env"))
# Cloudflare in front of the homeserver answers 403 error 1010 to Python's default user agent.
USER_AGENT = "iris-voice/0.1"
ROOM_NAME = "Iris voice notes"
ROOM_TOPIC = (
    "Every voice session with Iris at the desk: recording, transcript and her reply."
)


def load_env(path):
    """KEY=VALUE pairs from a .env file; quotes around values are removed."""
    values = {}
    for line in path.read_text().splitlines():
        key, sep, value = line.partition("=")
        if sep and not key.lstrip().startswith("#"):
            values[key.strip()] = value.strip().strip("\"'")
    return values


def pick_invitee(env, invite):
    """Who to invite: --invite, else the first entry of MATRIX_ALLOWED_USERS."""
    if invite:
        return invite
    allowed = [
        u.strip() for u in env.get("MATRIX_ALLOWED_USERS", "").split(",") if u.strip()
    ]
    if not allowed:
        sys.exit(
            "no user to invite: pass --invite or set MATRIX_ALLOWED_USERS in "
            + str(ENV_FILE)
        )
    return allowed[0]


def room_request(invitee, name=ROOM_NAME, topic=ROOM_TOPIC):
    """The createRoom body: private, invite-only, end-to-end encrypted. `name` and `topic`
    default to the voice notes room's (deploy/hermes/make-work-room.py makes another)."""
    return {
        "name": name,
        "topic": topic,
        "preset": "private_chat",
        "invite": [invitee],
        "initial_state": [
            {
                "type": "m.room.encryption",
                "state_key": "",
                "content": {"algorithm": "m.megolm.v1.aes-sha2"},
            }
        ],
    }


def print_plan(url, user_id, body):
    """Show the request that --apply would send, with the token redacted."""
    print(f"DRY RUN (nothing sent). Would create the room as {user_id}:")
    print(f"POST {url}")
    print(f"User-Agent: {USER_AGENT}")
    print("Authorization: Bearer <redacted>")
    print(json.dumps(body, indent=2))
    print("Run again with --apply to create it.")


def create_room(url, token, body):
    """POST the createRoom request; returns the new room id."""
    headers = {
        "Authorization": "Bearer " + token,
        "Content-Type": "application/json",
        "User-Agent": USER_AGENT,
    }
    req = urllib.request.Request(
        url, method="POST", data=json.dumps(body).encode(), headers=headers
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)["room_id"]
    except urllib.error.HTTPError as e:
        sys.exit(
            f"homeserver answered HTTP {e.code}: {e.read().decode(errors='replace')[:300]}"
        )


def print_follow_up(room):
    print(f"Created {ROOM_NAME}: {room}")
    print(f"Saved the room id to {ROOM_FILE}.")
    print(
        "Next: in ~/.hermes/.env add this id to MATRIX_ALLOWED_ROOMS and MATRIX_FREE_RESPONSE_ROOMS"
    )
    print(
        "(comma separated), then restart the gateway: systemctl --user restart hermes-gateway"
    )
    print("Accept the invite from the invited user's Matrix client.")


def parse_args():
    ap = argparse.ArgumentParser(
        description="Create the encrypted private Matrix room 'Iris voice notes' as @iris."
    )
    ap.add_argument(
        "--apply", action="store_true", help="create the room (default is a dry run)"
    )
    ap.add_argument(
        "--invite",
        help="Matrix user id to invite (default: first MATRIX_ALLOWED_USERS entry)",
    )
    ap.add_argument(
        "--force",
        action="store_true",
        help="create a new room even if a room id file exists",
    )
    return ap.parse_args()


def main():
    args = parse_args()
    env = load_env(ENV_FILE)
    missing = [
        k
        for k in ("MATRIX_HOMESERVER", "MATRIX_ACCESS_TOKEN", "MATRIX_USER_ID")
        if not env.get(k)
    ]
    if missing:
        sys.exit(f"missing from {ENV_FILE}: {', '.join(missing)}")
    url = env["MATRIX_HOMESERVER"].rstrip("/") + "/_matrix/client/v3/createRoom"
    body = room_request(pick_invitee(env, args.invite))
    if not args.apply:
        print_plan(url, env["MATRIX_USER_ID"], body)
        return
    if ROOM_FILE.exists() and not args.force:
        sys.exit(f"{ROOM_FILE} already exists; pass --force to create another room")
    room = create_room(url, env["MATRIX_ACCESS_TOKEN"], body)
    ROOM_FILE.parent.mkdir(parents=True, exist_ok=True)
    ROOM_FILE.write_text(room + "\n")
    print_follow_up(room)


if __name__ == "__main__":
    main()
