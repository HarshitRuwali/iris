#!/usr/bin/env python3
"""Make the private, encrypted Matrix room "Iris · Work" as @iris and save its id.

The relay (services/iris-voice-relay) posts a voice session whose Hermes reply starts with
the work header (`=> work`) to this room instead of "Iris voice notes", and posts it
nowhere while the id file is missing. Work content (the T3 projects of a work environment, the work
Google account) must never land in the personal room.

    make-work-room.py [--dry-run] [--apply] [--adopt] [--invite USER] [--force]

Default (or --dry-run): print the request, change nothing. --apply: create the room with
only the invited user (the first MATRIX_ALLOWED_USERS entry, or --invite) and write its id
to $IRIS_DATA_DIR/work-room (default ~/.local/share/iris/work-room), mode 0600.

Why a homeserver call and not the gateway: the gateway's outbox socket (iris-matrix-send)
only sends, and the Matrix adapter's create_room is not reachable from outside the
gateway process and does not turn encryption on. So this does what
deploy/voice/create-voice-notes-room.py does: one createRoom request as @iris, with the
encryption event in the initial state. The settings come from the Hermes env file
(HERMES_ENV_FILE, default ~/.hermes/.env), read in this process; the token is never
printed.

--adopt is the other way: create "Iris · Work" in Element yourself, invite @iris, wait for
it to join, then run `make-work-room.py --adopt --apply`. It finds the joined room by
name, checks that it is encrypted and that nobody but @iris and the invited user is in it,
and writes the id file. Either way, do not add the room to MATRIX_ALLOWED_ROOMS or
MATRIX_FREE_RESPONSE_ROOMS: Iris only posts there, Hermes does not answer in it.
"""

import argparse
import importlib.util
import json
import os
import pathlib
import sys
import urllib.error
import urllib.parse
import urllib.request

HERE = pathlib.Path(__file__).resolve().parent
HOME = pathlib.Path.home()
DATA = pathlib.Path(os.environ.get("IRIS_DATA_DIR", HOME / ".local/share/iris"))
ROOM_FILE = DATA / "work-room"
NOTES_ROOM_FILE = DATA / "voice-notes-room"
ROOM_NAME = "Iris · Work"
ROOM_TOPIC = (
    "Voice sessions with Iris that hold content from work: your words and her reply."
)


def load_notes_script():
    """deploy/voice/create-voice-notes-room.py, whose homeserver calls this reuses."""
    path = HERE.parent / "voice" / "create-voice-notes-room.py"
    spec = importlib.util.spec_from_file_location("create_voice_notes_room", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


notes = load_notes_script()


def get(base, token, path):
    """GET a client API path as @iris; the decoded JSON, or None on a 4xx (no such state)."""
    req = urllib.request.Request(
        base.rstrip("/") + "/_matrix/client/v3" + path,
        headers={"Authorization": "Bearer " + token, "User-Agent": notes.USER_AGENT},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        if 400 <= e.code < 500:
            return None
        sys.exit(f"homeserver answered HTTP {e.code} for GET {path}")


def quoted(room):
    return urllib.parse.quote(room, safe="")


def room_name(base, token, room):
    state = get(base, token, f"/rooms/{quoted(room)}/state/m.room.name") or {}
    return state.get("name")


def joined_members(base, token, room):
    got = get(base, token, f"/rooms/{quoted(room)}/joined_members") or {}
    return set(got.get("joined", {}))


def find_joined_room(base, token, name=ROOM_NAME):
    """The ids of the rooms @iris has joined that are called `name`."""
    rooms = (get(base, token, "/joined_rooms") or {}).get("joined_rooms", [])
    return [r for r in rooms if room_name(base, token, r) == name]


def adoption_problem(base, token, room, bot, owner):
    """Why `room` must not be the work room, or None: it must be encrypted and hold only
    the bot and the owner."""
    enc = get(base, token, f"/rooms/{quoted(room)}/state/m.room.encryption")
    if not enc:
        return "it is not end-to-end encrypted"
    others = joined_members(base, token, room) - {bot, owner}
    if others:
        return f"{len(others)} other member(s) have joined it"
    return None


def write_room_file(room):
    """Write the id file, mode 0600, never replacing it with the voice notes room's id."""
    if NOTES_ROOM_FILE.exists() and NOTES_ROOM_FILE.read_text().strip() == room:
        sys.exit(f"{room} is the voice notes room: work must never go there")
    ROOM_FILE.parent.mkdir(parents=True, exist_ok=True)
    ROOM_FILE.touch(
        mode=0o600, exist_ok=True
    )  # created private, never briefly readable
    os.chmod(
        ROOM_FILE, 0o600
    )  # a file that already existed keeps its old mode otherwise
    ROOM_FILE.write_text(room + "\n")


def parse_args(argv=None):
    ap = argparse.ArgumentParser(
        description='Make the encrypted private Matrix room "Iris · Work" as @iris.'
    )
    ap.add_argument(
        "--dry-run",
        action="store_true",
        help="print the plan, change nothing (default)",
    )
    ap.add_argument(
        "--apply",
        action="store_true",
        help="create the room (or adopt it) and write the id file",
    )
    ap.add_argument(
        "--adopt",
        action="store_true",
        help="use the room you made in Element instead of creating one",
    )
    ap.add_argument(
        "--invite",
        help="Matrix user id to invite (default: first MATRIX_ALLOWED_USERS entry)",
    )
    ap.add_argument("--force", action="store_true", help="replace an existing id file")
    args = ap.parse_args(argv)
    if args.apply and args.dry_run:
        ap.error("--apply and --dry-run exclude each other")
    return args


def settings():
    """(homeserver, token, bot id, env) from the Hermes env file; exits when one is missing."""
    env = notes.load_env(notes.ENV_FILE)
    missing = [
        k
        for k in ("MATRIX_HOMESERVER", "MATRIX_ACCESS_TOKEN", "MATRIX_USER_ID")
        if not env.get(k)
    ]
    if missing:
        sys.exit(f"missing from {notes.ENV_FILE}: {', '.join(missing)}")
    return (
        env["MATRIX_HOMESERVER"],
        env["MATRIX_ACCESS_TOKEN"],
        env["MATRIX_USER_ID"],
        env,
    )


def create(args, base, token, bot, env):
    url = base.rstrip("/") + "/_matrix/client/v3/createRoom"
    body = notes.room_request(
        notes.pick_invitee(env, args.invite), ROOM_NAME, ROOM_TOPIC
    )
    if not args.apply:
        notes.print_plan(url, bot, body)
        return
    if ROOM_FILE.exists() and not args.force:
        sys.exit(f"{ROOM_FILE} already exists; pass --force to create another room")
    room = notes.create_room(url, token, body)
    write_room_file(room)
    print(f"Created {ROOM_NAME}: {room}")
    print(f"Saved the room id to {ROOM_FILE} (mode 0600).")
    print(
        "Accept the invite from the invited user's Matrix client. The relay reads the"
    )
    print("file on each post: no restart. Do not add the room to MATRIX_ALLOWED_ROOMS.")


def adopt(args, base, token, bot, env):
    owner = notes.pick_invitee(env, args.invite)
    found = find_joined_room(base, token)
    if len(found) != 1:
        sys.exit(
            f'{len(found)} joined rooms are called "{ROOM_NAME}", expected 1: '
            "create it in Element, invite @iris, and wait for it to join"
        )
    room = found[0]
    problem = adoption_problem(base, token, room, bot, owner)
    if problem:
        sys.exit(f"{room} will not do as the work room: {problem}")
    if not args.apply:
        print(f"DRY RUN (nothing written). Would save {room} to {ROOM_FILE}.")
        print("Run again with --apply to save it.")
        return
    if ROOM_FILE.exists() and not args.force:
        sys.exit(f"{ROOM_FILE} already exists; pass --force to replace it")
    write_room_file(room)
    print(f"Saved the room id to {ROOM_FILE} (mode 0600).")


def main(argv=None):
    args = parse_args(argv)
    base, token, bot, env = settings()
    (adopt if args.adopt else create)(args, base, token, bot, env)


if __name__ == "__main__":
    main()
