#!/usr/bin/env python3
"""deploy/hermes/make-work-room.py against a fake homeserver: a dry run sends nothing and
writes nothing, --apply creates one private encrypted room with only the owner invited and
writes its id (mode 0600), the id file never holds the voice notes room, --adopt takes the
joined room of that name only when it is encrypted and holds nobody but the bot and the
owner, and the access token is never printed. Nothing real is contacted.
Run: python3 -I tests/make-work-room-test.py (from anywhere)."""

import contextlib
import importlib.util
import io
import json
import pathlib
import stat
import sys
import tempfile
import urllib.error
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
TOKEN = "TESTTOKEN-not-a-real-secret"
BOT, OWNER = "@iris:example.org", "@owner:example.org"
NOTES_ID, WORK_ID = "!notes:example.org", "!work:example.org"
NAME = "Iris · Work"
TMP = pathlib.Path(tempfile.mkdtemp(prefix="iris-work-room-script-"))

spec = importlib.util.spec_from_file_location(
    "make_work_room", ROOT / "deploy/hermes/make-work-room.py"
)
mw = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mw)

REQUESTS = []  # (method, path, body) of every request the script made
ROOMS = {}  # room id -> {"name", "encrypted", "members"} on the fake homeserver
CREATED = {"id": WORK_ID}  # what the fake homeserver answers createRoom with


def check(ok, what):
    if not ok:
        raise SystemExit(f"FAIL {what}")


class Reply:
    def __init__(self, data):
        self.data = json.dumps(data).encode()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass

    def read(self, *args):
        return self.data


def not_found(url):
    return urllib.error.HTTPError(url, 404, "M_NOT_FOUND", {}, io.BytesIO(b"{}"))


def fake_urlopen(req, timeout=None):
    path = req.full_url.split("/_matrix/client/v3", 1)[1]
    body = json.loads(req.data) if req.data else None
    REQUESTS.append((req.get_method(), path, body))
    check(req.get_header("Authorization") == "Bearer " + TOKEN, "the token is not sent")
    if path == "/createRoom":
        return Reply({"room_id": CREATED["id"]})
    if path == "/joined_rooms":
        return Reply({"joined_rooms": list(ROOMS)})
    parts = path.split("/")  # /rooms/<id>/state/<type> or /rooms/<id>/joined_members
    room = ROOMS[urllib.request.unquote(parts[2])]
    if parts[3] == "joined_members":
        return Reply({"joined": {m: {} for m in room["members"]}})
    if parts[4] == "m.room.name":
        return Reply({"name": room["name"]})
    if parts[4] == "m.room.encryption" and room["encrypted"]:
        return Reply({"algorithm": "m.megolm.v1.aes-sha2"})
    raise not_found(req.full_url)


def setup(existing=None):
    """A fresh home: the env file the script reads, no id file (or `existing` in it), the
    voice notes room's id file, and an empty fake homeserver."""
    env = TMP / "env"
    env.write_text(
        f"MATRIX_HOMESERVER=https://hs.example.org\nMATRIX_ACCESS_TOKEN={TOKEN}\n"
        f"MATRIX_USER_ID={BOT}\nMATRIX_ALLOWED_USERS={OWNER},@other:example.org\n"
    )
    mw.notes.ENV_FILE = env
    mw.ROOM_FILE = TMP / "work-room"
    mw.NOTES_ROOM_FILE = TMP / "voice-notes-room"
    mw.ROOM_FILE.unlink(missing_ok=True)
    mw.NOTES_ROOM_FILE.write_text(NOTES_ID + "\n")
    if existing:
        mw.ROOM_FILE.write_text(existing + "\n")
    del REQUESTS[:]
    ROOMS.clear()
    urllib.request.urlopen = fake_urlopen


def run(*argv):
    """main(argv): (exit text or None, what it printed)."""
    out, err = io.StringIO(), None
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
        try:
            mw.main(list(argv))
        except SystemExit as e:
            err = str(e.code)
    check(TOKEN not in out.getvalue() + (err or ""), "the token was printed")
    return err, out.getvalue()


def test_a_dry_run_sends_and_writes_nothing():
    for argv in ((), ("--dry-run",), ("--adopt",), ("--adopt", "--dry-run")):
        setup()
        run(*argv)
        check(
            [r for r in REQUESTS if r[0] == "POST"] == [], f"{argv} posted {REQUESTS}"
        )
        check(not mw.ROOM_FILE.exists(), f"{argv} wrote the id file")
    setup()
    err, out = run("--dry-run")
    check(err is None and "DRY RUN" in out and "Work" in out, out)  # JSON-escaped dot
    check("Bearer <redacted>" in out, "the plan shows the token")
    err, _ = run("--apply", "--dry-run")
    check(err is not None and REQUESTS == [], f"both flags: {err}")


def test_apply_makes_one_private_encrypted_room_for_the_owner_only():
    setup()
    err, out = run("--apply")
    check(err is None, f"apply failed: {err}")
    ((method, path, body),) = REQUESTS
    check((method, path) == ("POST", "/createRoom"), f"{method} {path}")
    check(body["name"] == NAME, f"name {body['name']!r}")
    check(body["invite"] == [OWNER], f"invited {body['invite']}")
    check(body["preset"] == "private_chat", f"preset {body['preset']}")
    enc = [e for e in body["initial_state"] if e["type"] == "m.room.encryption"]
    check(len(enc) == 1, f"initial_state {body['initial_state']}")
    check(mw.ROOM_FILE.read_text() == WORK_ID + "\n", "the id file")
    check(stat.S_IMODE(mw.ROOM_FILE.stat().st_mode) == 0o600, "the id file mode")
    check(WORK_ID in out, out)
    # --invite wins over the allowed users
    setup()
    run("--apply", "--invite", "@someone:example.org")
    check(REQUESTS[0][2]["invite"] == ["@someone:example.org"], f"{REQUESTS}")


def test_apply_never_replaces_or_reuses_a_room_by_accident():
    setup(existing="!old:example.org")
    err, _ = run("--apply")
    check(err and "--force" in err and REQUESTS == [], f"{err} {REQUESTS}")
    check(mw.ROOM_FILE.read_text() == "!old:example.org\n", "the old id was replaced")
    run("--apply", "--force")
    check(mw.ROOM_FILE.read_text() == WORK_ID + "\n", "--force did not replace it")
    # a file that exists with a looser mode ends up 0600
    mw.ROOM_FILE.chmod(0o644)
    run("--apply", "--force")
    check(stat.S_IMODE(mw.ROOM_FILE.stat().st_mode) == 0o600, "mode was kept")
    # the homeserver answers with the voice notes room: the work file never names it
    setup()
    CREATED["id"] = NOTES_ID
    try:
        err, _ = run("--apply")
    finally:
        CREATED["id"] = WORK_ID
    check(err and "voice notes room" in err, f"{err}")
    check(not mw.ROOM_FILE.exists(), "the voice notes room became the work room")


def test_adopt_takes_only_an_encrypted_room_of_the_owner_and_the_bot():
    good = {"name": NAME, "encrypted": True, "members": [BOT, OWNER]}
    other = {"name": "Iris voice notes", "encrypted": True, "members": [BOT, OWNER]}
    setup()
    ROOMS.update({NOTES_ID: other, WORK_ID: good})
    err, out = run("--adopt", "--apply")
    check(err is None and mw.ROOM_FILE.read_text() == WORK_ID + "\n", f"{err} {out}")
    check(stat.S_IMODE(mw.ROOM_FILE.stat().st_mode) == 0o600, "the id file mode")
    check([r for r in REQUESTS if r[0] == "POST"] == [], "adopt created a room")
    # the bot only invited, not joined: no room of that name
    setup()
    ROOMS.update({NOTES_ID: other})
    err, _ = run("--adopt", "--apply")
    check(err and "expected 1" in err and not mw.ROOM_FILE.exists(), f"{err}")
    # two rooms of that name: ambiguous
    setup()
    ROOMS.update({WORK_ID: good, "!dup:example.org": dict(good)})
    err, _ = run("--adopt", "--apply")
    check(err and "2 joined rooms" in err and not mw.ROOM_FILE.exists(), f"{err}")


def test_adopt_refuses_a_room_that_is_open_or_not_the_right_one():
    good = {"name": NAME, "encrypted": True, "members": [BOT, OWNER]}
    # not encrypted, or someone else in it: refused
    for bad, why in (
        (dict(good, encrypted=False), "not end-to-end encrypted"),
        (dict(good, members=[BOT, OWNER, "@guest:example.org"]), "1 other member"),
    ):
        setup()
        ROOMS.update({WORK_ID: bad})
        err, _ = run("--adopt", "--apply")
        check(err and why in err and not mw.ROOM_FILE.exists(), f"{why}: {err}")
    # an existing id file is kept without --force
    setup(existing="!old:example.org")
    ROOMS.update({WORK_ID: good})
    err, _ = run("--adopt", "--apply")
    check(err and "--force" in err, f"{err}")
    check(mw.ROOM_FILE.read_text() == "!old:example.org\n", "replaced without --force")
    # the voice notes room's own name can never be adopted as the work room
    setup()
    ROOMS.update({NOTES_ID: dict(good)})
    err, _ = run("--adopt", "--apply")
    check(err and "voice notes room" in err, f"{err}")
    check(not mw.ROOM_FILE.exists(), "the voice notes room was adopted")


def test_missing_settings_stop_the_script_before_any_request():
    setup()
    mw.notes.ENV_FILE.write_text("MATRIX_HOMESERVER=https://hs.example.org\n")
    err, _ = run("--apply")
    check(err and "MATRIX_ACCESS_TOKEN" in err and REQUESTS == [], f"{err}")


test_a_dry_run_sends_and_writes_nothing()
test_apply_makes_one_private_encrypted_room_for_the_owner_only()
test_apply_never_replaces_or_reuses_a_room_by_accident()
test_adopt_takes_only_an_encrypted_room_of_the_owner_and_the_bot()
test_adopt_refuses_a_room_that_is_open_or_not_the_right_one()
test_missing_settings_stop_the_script_before_any_request()
print("make-work-room ok", file=sys.stdout)
