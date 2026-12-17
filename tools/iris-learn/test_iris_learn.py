"""Run: python3 -I tools/iris-learn/test_iris_learn.py (from the repo root).

Checks iris_learn against a temporary data dir: voice-notes json files, a stub journalctl that
prints crafted lines, a temporary SQLite with Hermes's messages table, a copy of the relay's
iris_intents.py and aliases.json, and a stub Matrix client. Nothing real is read or written.
"""

import contextlib
import importlib.util
import io
import json
import os
import pathlib
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import wave

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parent.parent
RELAY = ROOT / "services" / "iris-voice-relay"
T0 = 1_795_792_600_000  # a spool ms of 2026-11-27
OUTCOME_LINE = {
    "hermes": "run run_x (1 in parallel)",
    "held": "held run run_x started",
    "local:next": "local next (50 ms)",
    "local:pause": "local pause (40 ms)",
    "local:time": "local time (30 ms)",
    "bent": "local: a bent skip while music plays",
    "repair:pause": "fast: repair is a local command (pause)",
    "dropped": "fast: dropped",
    "skipped": "session skipped (filler only, 1 words)",
}


def check(ok, what):
    if not ok:
        raise SystemExit(f"FAIL {what}")


spec = importlib.util.spec_from_file_location("iris_learn", HERE / "iris_learn.py")
learn = importlib.util.module_from_spec(spec)
spec.loader.exec_module(learn)


class World:
    """A temp data dir, relay dir, journal, Hermes db and stub Matrix client."""

    def __init__(self, root):
        self.root = pathlib.Path(root)
        self.data = self.root / "data"
        self.notes = self.data / "voice-notes"
        self.relay = self.root / "relay"
        self.notes.mkdir(parents=True)
        self.relay.mkdir()
        for name in ("iris_intents.py", "aliases.json"):
            shutil.copy(RELAY / name, self.relay / name)
        self.journal = []
        self.db_path = self.root / "state.db"
        db = sqlite3.connect(self.db_path)  # nosafe: SAFE401
        db.execute(
            "CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT,"
            " role TEXT, content TEXT, timestamp REAL)"
        )
        db.commit()
        db.close()
        self.journalctl = self.root / "journalctl"
        self.journalctl.write_text(
            f'#!/bin/sh\necho "$@" > "{self.root}/journal-args"\n'
            f'cat "{self.root}/journal.txt"\n'
        )
        self.journalctl.chmod(0o755)
        self.sent = self.root / "sent"
        self.sender = self.root / "send"
        # the fake sender records its arguments, one per line, then what it read on stdin
        self.sender.write_text(
            f'#!/bin/sh\n{{ printf "%s\\n" "$@"; cat; }} > "{self.sent}"\n'
        )
        self.sender.chmod(0o755)
        (self.data / "voice-notes-room").write_text("!room:test\n")

    def spool(
        self, ms, text, origin="wake", outcome=None, reply=None, test=False, wav=0
    ):
        """Spool one session; `outcome` is a key of OUTCOME_LINE, "followdrop" (a line with
        no `session (N chars)` marker) or None (no journal line); `reply` an assistant reply."""
        body = {"text": text, "origin": origin, "audio": f"{ms}.wav"}
        if test:
            body["test"] = True
        (self.notes / f"{ms}.json").write_text(json.dumps(body))
        if wav:
            with wave.open(str(self.notes / f"{ms}.wav"), "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(16000)
                w.writeframes(b"\0\0" * 16000 * wav)
        if outcome == "followdrop":
            self.log(ms / 1000 + 0.5, "follow session dropped (no wake)")
        elif outcome:
            self.log(ms / 1000 + 0.4, f"20:47:01 session ({len(text)} chars)")
            self.log(ms / 1000 + 0.9, OUTCOME_LINE[outcome])
        if reply is not None:
            self.message(ms + 500, "user", text)
            self.message(ms + 500, "assistant", reply, extra=1.0)

    def log(self, t, msg):
        self.journal.append(f"{t:.1f} deskbox python3[1]: {msg}")

    def message(self, sid_ms, role, content, extra=0.0):
        db = sqlite3.connect(self.db_path)  # nosafe: SAFE401
        db.execute(
            "INSERT INTO messages (session_id, role, content, timestamp) VALUES (?, ?, ?, ?)",
            (f"iris-voice-{sid_ms}", role, content, sid_ms / 1000 + extra),
        )
        db.commit()
        db.close()

    def flush(self):
        (self.root / "journal.txt").write_text("\n".join(self.journal) + "\n")

    def argv(self, *words):
        return [
            *words,
            "--data-dir", str(self.data),
            "--hermes-state", str(self.db_path),
            "--relay-dir", str(self.relay),
            "--journalctl", str(self.journalctl),
            "--matrix-send", str(self.sender),
            "--now-ms", str(T0 + 3_600_000),
        ]  # fmt: skip

    def run(self, *words):
        """main() with these arguments: (exit code, stdout, stderr)."""
        self.flush()
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = learn.main(self.argv(*words))
        return code, out.getvalue(), err.getvalue()

    def rows(self):
        code, out, _ = self.run("mine", "--days", "7")
        check(code == 0, "mine exits 0")
        return [json.loads(line) for line in out.splitlines()]

    def intents(self):
        return learn.load_intents(self.relay, self.data)


SAMPLE_A = "Scoop the soul. Let's do this on"
SAMPLE_B = "So you see there is already a playlist or song which is going on you can just skip it."
CLARIFY = "I heard something about a soul. What are you trying to play?"


def by_ms(rows):
    return {r["ms"]: r for r in rows}


def check_outcomes(rows):
    want = {
        T0: "hermes",
        T0 + 32_000: "hermes",
        T0 + 100_000: "local:pause",
        T0 + 110_000: "repair:pause",
        T0 + 120_000: "dropped",
        T0 + 130_000: "skipped",
        T0 + 140_000: "dropped",
        T0 + 150_000: "local:next",
        T0 + 160_000: "unknown",
        T0 + 170_000: "hermes",
    }
    for ms, outcome in want.items():
        check(
            rows[ms]["outcome"] == outcome,
            f"outcome of {ms - T0}: {rows[ms]['outcome']}",
        )


def check_flags(w, rows):
    check(rows[T0]["clarified"] and not rows[T0]["ignored"], "sample A is clarified")
    check(rows[T0]["text"] == SAMPLE_A and rows[T0]["origin"] == "wake", "row fields")
    check(rows[T0]["wav"].endswith(f"{T0}.wav"), "wav path of a session with audio")
    check(rows[T0 + 100_000]["wav"] == "", "no wav file: empty path")
    check(not rows[T0 + 32_000]["clarified"], "a plain reply is not a clarification")
    check(
        rows[T0 + 170_000]["ignored"] and not rows[T0 + 170_000]["clarified"],
        "ignored",
    )
    check(rows[T0 + 180_000]["clarified"], "cut off question is a clarification")
    check(not rows[T0 + 190_000]["clarified"], "no question mark, no clarification")
    check(not rows[T0 + 195_000]["clarified"], "a question that is not a clarification")
    args = (w.root / "journal-args").read_text()
    check(
        "-u iris-voice-relay" in args and "short-unix" in args,
        f"journalctl args: {args}",
    )
    check("--since @" in args, f"journalctl --since: {args}")


def test_mine_outcomes():
    with tempfile.TemporaryDirectory() as d:
        w = World(d)
        w.spool(T0, SAMPLE_A, outcome="hermes", reply=CLARIFY, wav=6)
        w.spool(T0 + 32_000, SAMPLE_B, outcome="hermes", reply="Sure, skipping.")
        w.spool(T0 + 100_000, "pause the music", outcome="local:pause")
        w.spool(T0 + 110_000, "pause", outcome="repair:pause")
        w.spool(T0 + 120_000, "nothing", outcome="dropped")
        w.spool(T0 + 130_000, "uh", outcome="skipped")
        w.spool(T0 + 140_000, "hello there", origin="follow", outcome="followdrop")
        w.spool(T0 + 150_000, "scoop the soul", outcome="bent")
        w.spool(T0 + 160_000, "garble", outcome=None)
        w.spool(T0 + 170_000, "lamp thing", outcome="held", reply="[IGNORE]")
        w.spool(
            T0 + 180_000, "what", outcome="hermes", reply="It cut off. Say it again?"
        )
        w.spool(
            T0 + 190_000,
            "what again",
            outcome="hermes",
            reply="What do you want me to do.",
        )
        w.spool(T0 + 195_000, "lamp", outcome="hermes", reply="Want the lamp on?")
        w.spool(T0 + 200_000, "a test", outcome="local:time", test=True)
        w.spool(T0 - 8 * 86_400_000, "old one", outcome="local:time")
        rows = by_ms(w.rows())
        check(T0 + 200_000 not in rows, "test sessions are not mined")
        check(
            T0 - 8 * 86_400_000 not in rows, "sessions outside the window are not mined"
        )
        check_outcomes(rows)
        check_flags(w, rows)


def test_attribution_limits():
    with tempfile.TemporaryDirectory() as d:
        w = World(d)
        # X has a marker but no outcome; Y right after has both: X must not take Y's outcome
        w.spool(T0, "first thing", outcome=None)
        w.log(T0 / 1000 + 0.4, "20:47:01 session (11 chars)")
        w.spool(T0 + 3000, "second thing", outcome="local:pause")
        # a line 25 s after the session is not its outcome
        w.spool(T0 + 60_000, "late one", outcome=None)
        w.log(T0 / 1000 + 85.0, "local time (9 ms)")
        rows = by_ms(w.rows())
        check(
            rows[T0]["outcome"] == "unknown",
            f"no stolen outcome: {rows[T0]['outcome']}",
        )
        check(rows[T0 + 3000]["outcome"] == "local:pause", "the second keeps its own")
        check(
            rows[T0 + 60_000]["outcome"] == "unknown",
            "an outcome after 20 s is unknown",
        )


def test_journal_failure_is_reported():
    with tempfile.TemporaryDirectory() as d:
        w = World(d)
        w.spool(T0, "secret words", outcome="hermes")
        w.journalctl.write_text("#!/bin/sh\nexit 3\n")
        code, out, err = w.run("mine")
        check(code == 1 and "exit 3" in err, f"journal failure: {code} {err!r}")
        check("secret" not in err and "secret" not in out, "no transcript in a failure")


def pair_world(w, gap_ms):
    w.spool(
        T0, "Scoop the soul.", outcome="hermes", reply="What do you want me to play?"
    )
    w.spool(T0 + gap_ms, "skip the song", outcome="local:next")
    return w.rows()


def test_pairs():
    with tempfile.TemporaryDirectory() as d:
        w = World(d)
        # the real sample: B went to Hermes, so there is no pair
        w.spool(T0, SAMPLE_A, outcome="hermes", reply=CLARIFY)
        w.spool(T0 + 32_000, SAMPLE_B, outcome="hermes", reply="Sure.")
        check(learn.find_pairs(w.rows(), w.intents()) == [], "sample A and B: no pair")
    with tempfile.TemporaryDirectory() as d:
        w = World(d)
        w.spool(T0, SAMPLE_A, outcome="hermes", reply=CLARIFY)
        w.spool(T0 + 32_000, "skip the song", outcome="local:next")
        pairs = learn.find_pairs(w.rows(), w.intents())
        check(len(pairs) == 1, f"constructed case pairs: {pairs}")
        p = pairs[0]
        check(
            p["heard"] == "scoop the soul lets do this on",
            f"normalised A: {p['heard']}",
        )
        check(p["intent"] == "next" and p["b_text"] == "skip the song", "pair B")
        check(p["a_ms"] == T0 and p["b_ms"] == T0 + 32_000, "pair ms")
    for gap, want in ((89_000, 1), (91_000, 0)):
        with tempfile.TemporaryDirectory() as d:
            w = World(d)
            got = learn.find_pairs(pair_world(w, gap), w.intents())
            check(len(got) == want, f"gap {gap} ms gives {len(got)} pairs, want {want}")
    with tempfile.TemporaryDirectory() as d:
        w = World(d)  # kinds of A and B that make no pair
        w.spool(T0, "heard talk", origin="heard", outcome="dropped")
        w.spool(T0 + 5000, "skip the song", outcome="local:next")
        w.spool(T0 + 20_000, "fine answer", outcome="hermes", reply="Here you go.")
        w.spool(T0 + 25_000, "skip the song", outcome="local:next")
        w.spool(T0 + 40_000, "mumble", outcome="dropped")
        w.spool(T0 + 45_000, "uh", outcome="skipped")
        w.spool(T0 + 50_000, "skip song", outcome="repair:pause")
        w.spool(T0 + 60_000, "what time", outcome=None)
        w.spool(
            T0 + 65_000,
            "mumble two",
            origin="follow",
            outcome="hermes",
            reply="[IGNORE]",
        )
        w.spool(T0 + 70_000, "pause", outcome="local:pause")
        pairs = learn.find_pairs(w.rows(), w.intents())
        got = [(p["heard"], p["intent"]) for p in pairs]
        want = [("mumble", "pause"), ("mumble two", "pause")]
        check(got == want, f"pairs skip filler and wrong origins: {got}")


def mk_pairs(*specs):
    return [
        {"heard": h, "intent": i, "b_text": "x", "a_ms": n, "b_ms": n + 1}
        for n, (h, i) in enumerate(specs)
    ]


def test_propose():
    with tempfile.TemporaryDirectory() as d:
        w = World(d)
        it = w.intents()
        long_text = "one two three four five six seven"
        got = learn.propose(
            mk_pairs(
                ("scoop the soul", "next"),
                ("scoop the soul", "next"),
                (long_text, "next"),
                ("pause the music", "pause"),  # the matcher already handles it
                ("what is that", "time"),  # not a media intent
                ("hush now", "pause"),
                ("zork", "next"),  # two intents for one text: ambiguous
                ("zork", "pause"),
                ("zip it", "play_music"),
                ("turn it way up", "volume_up"),
            ),
            it,
        )
        want = {
            ("scoop the soul", "next"): (2, "skip the song", True),
            ("hush now", "pause"): (1, "pause the music", True),
            ("turn it way up", "volume_up"): (1, "louder", True),
        }
        check(
            {(p["heard"], p["intent"]) for p in got} == set(want), f"proposals: {got}"
        )
        for p in got:
            n, phrase, playing = want[(p["heard"], p["intent"])]
            check(
                p["count"] == n and p["to"] == phrase and p["while_playing"] is playing,
                f"{p}",
            )
        check(got[0]["heard"] == "scoop the soul", "most seen first")
        check(len(long_text.split()) > learn.MAX_WORDS, "the long text is long")


def test_canonical_phrases_resolve():
    with tempfile.TemporaryDirectory() as d:
        it = World(d).intents()
        phrases = learn.canonical_phrases(it)
        check(
            set(phrases) >= {"next", "pause", "resume", "volume_up", "volume_down"},
            f"{phrases}",
        )
        for name, (phrase, _) in phrases.items():
            found = it.match(phrase, "wake")
            check(found is not None and found.name == name, f"{phrase!r} is not {name}")
        check(
            {"lamp_on", "lamp_off"} <= set(phrases), f"the lamp rows: {sorted(phrases)}"
        )
        check(not phrases["lamp_on"][1], "a lamp command is not tied to playing music")
        check(phrases["next"][1], "a media command is heard only over music")
        check("lamp_toggle" not in phrases, "the toggle is never learned")


def learned_file(w):
    return json.loads((w.data / "aliases.learned.json").read_text())


def twice_world(w):
    """Two failed 'scoop the soul' attempts, each followed by a local skip, and one 'hush now'."""
    for k in range(2):
        w.spool(T0 + k * 200_000, "Scoop the soul.", outcome="dropped")
        w.spool(T0 + k * 200_000 + 10_000, "skip the song", outcome="local:next")
    w.spool(T0 + 500_000, "Hush now", outcome="dropped")
    w.spool(T0 + 510_000, "pause the music", outcome="local:pause")


def check_forget(w, rows_file):
    code, out, _ = w.run("forget", "scoop the soul")
    check(code == 0 and out.strip() == "removed", out)
    heard = [e["heard"] for e in learned_file(w)["learned"]]
    check(heard == ["hush now"], f"forget removes one: {heard}")
    code, out, _ = w.run("forget", "scoop the soul")
    check(code == 1 and "no such" in out, "forgetting twice reports it")
    (w.data / "aliases.learned.json").write_text("{broken")
    code, _, err = w.run("apply", "--rows", str(rows_file), "--min-count", "1")
    check(code == 1 and "unreadable" in err, f"malformed file refused: {err!r}")
    check(
        (w.data / "aliases.learned.json").read_text() == "{broken",
        "and left alone",
    )


def check_file_mode_and_idempotence(w, rows_file):
    mode = stat.S_IMODE((w.data / "aliases.learned.json").stat().st_mode)
    check(mode == 0o644, f"file mode {oct(mode)}")
    check(not list(w.data.glob(".*tmp")), "no temp file left")
    before = (w.data / "aliases.learned.json").read_text()
    w.run("apply", "--rows", str(rows_file))
    check(
        (w.data / "aliases.learned.json").read_text() == before,
        "apply is idempotent",
    )


def check_dry_run(w, rows_file):
    code, out, _ = w.run("apply", "--rows", str(rows_file), "--dry-run")
    check(code == 0 and "would add" in out and "scoop the soul" in out, out)
    check(not (w.data / "aliases.learned.json").exists(), "dry run writes nothing")


def test_apply_and_forget():
    with tempfile.TemporaryDirectory() as d:
        w = World(d)
        twice_world(w)
        rows_file = w.root / "rows.jsonl"
        code, _, _ = w.run("mine", "--out", str(rows_file))
        check(code == 0 and rows_file.stat().st_mode & 0o777 == 0o600, "rows file")
        check_dry_run(w, rows_file)
        w.run("apply", "--rows", str(rows_file))
        data = learned_file(w)
        heard = [e["heard"] for e in data["learned"]]
        check(
            heard == ["scoop the soul"],
            f"min-count 2 keeps only the repeated one: {heard}",
        )
        e = data["learned"][0]
        check(
            e["to"] == "skip the song"
            and e["while_playing"] is True
            and e["count"] == 2,
            f"{e}",
        )
        check(
            e["added"] == learn.today_of(T0 + 3_600_000) and data["about"],
            f"added date and about: {e}",
        )
        check_file_mode_and_idempotence(w, rows_file)
        # the relay's matcher (loaded from the relay dir) now takes the entry
        it = w.intents()
        got = it.match("Scoop the soul.", "wake", lambda: True)
        check(got is not None and got.name == "next", f"the relay uses it: {got}")
        check(
            it.match("Scoop the soul.", "wake", lambda: False) is None,
            "only while playing",
        )
        w.run("apply", "--rows", str(rows_file), "--min-count", "1")
        heard = [e["heard"] for e in learned_file(w)["learned"]]
        check(
            heard == ["scoop the soul", "hush now"],
            f"min-count 1 adds the other: {heard}",
        )
        # a curated or matched heard is never added
        it2 = w.intents()
        added = learn.apply_proposals(
            learn.Config(w.data, w.db_path, w.relay, "", ""),
            it2,
            [
                {
                    "heard": "pause the music",
                    "to": "louder",
                    "count": 9,
                    "while_playing": True,
                }
            ],
            1,
            False,
            "2026-11-27",
        )
        check(added == [], "an utterance the matcher handles is never added")
        check_forget(w, rows_file)


def check_report_lines(out):
    for secret in (
        "private banter",
        "SECRETWORD",
        "Hush now",
        "hush now",
        "heard thing",
        "dinner",
    ):
        check(secret not in out, f"report leaks {secret!r}")
    check(chr(0x2014) not in out, "no em dash in the report")
    lines = {
        k: v for k, v in (ln.split(": ", 1) for ln in out.splitlines() if ": " in ln)
    }
    check(lines["Sessions"] == "11", f"sessions: {lines['Sessions']}")
    check(
        "follow 3" in lines["By origin"] and "heard 1" in lines["By origin"],
        lines["By origin"],
    )
    check(
        lines["Follow chains of 3+"] == "1",
        f"chains: {lines['Follow chains of 3+']}",
    )
    check(lines["Asked to clarify"] == "1" and lines["Ignored by Hermes"] == "1", out)
    check(lines["Learned this run"] == "1", out)
    check(
        lines["Handled locally"].startswith("3 "),
        f"local: {lines['Handled locally']}",
    )
    check(
        "0.1 min from wake and follow" in lines["Training audio"],
        lines["Training audio"],
    )
    check(
        "1.0 min in the speech corpus" in lines["Training audio"],
        lines["Training audio"],
    )
    check("|" not in out, "no tables")


def test_the_learned_file_is_in_the_data_dir_and_an_old_one_is_carried_over():
    """The job writes the data directory, never the relay directory (a PATH directory). A
    file an earlier version left in the relay directory is read while the data directory has
    none, its entries are carried into the new file, and the old file is never written."""
    with tempfile.TemporaryDirectory() as d:
        w = World(d)
        twice_world(w)
        rows_file = w.root / "rows.jsonl"
        w.run("mine", "--out", str(rows_file))
        old = w.relay / "aliases.learned.json"
        old_text = json.dumps(
            {
                "about": "old",
                "learned": [
                    {
                        "heard": "hush now",
                        "to": "pause the music",
                        "while_playing": True,
                    }
                ],
            }
        )
        old.write_text(old_text)
        w.run("apply", "--rows", str(rows_file))
        heard = [e["heard"] for e in learned_file(w)["learned"]]
        check(
            heard == ["hush now", "scoop the soul"], f"carried over and added: {heard}"
        )
        check(old.read_text() == old_text, "the old file was written")
        check(not list(w.relay.glob("*.tmp")), "a temp file in the relay dir")
        w.run("forget", "hush now")
        heard = [e["heard"] for e in learned_file(w)["learned"]]
        check(heard == ["scoop the soul"], f"forget acts on the data dir: {heard}")
        check(old.read_text() == old_text, "forget wrote the old file")
        check(
            learn.learned_path(learn.Config(w.data, w.db_path, w.relay, "", ""))
            == w.data / "aliases.learned.json",
            "learned_path",
        )


def test_report_has_no_other_transcripts():
    with tempfile.TemporaryDirectory() as d:
        w = World(d)
        twice_world(w)
        w.spool(
            T0 + 600_000,
            "private banter about dinner",
            outcome="hermes",
            reply=CLARIFY,
            wav=6,
        )
        w.spool(
            T0 + 700_000,
            "SECRETWORD one",
            origin="follow",
            outcome="hermes",
            reply="[IGNORE]",
        )
        w.spool(
            T0 + 710_000,
            "SECRETWORD two",
            origin="follow",
            outcome="hermes",
            reply="ok",
        )
        w.spool(
            T0 + 720_000,
            "SECRETWORD three",
            origin="follow",
            outcome="hermes",
            reply="ok",
        )
        w.spool(T0 + 800_000, "heard thing", origin="heard", outcome="dropped")
        (w.data / "corpus").mkdir()
        (w.data / "corpus" / "index.jsonl").write_text(
            '{"ms":1,"s":30}\n{"ms":2,"s":30}\n'
        )
        code, out, _ = w.run("weekly")
        check(code == 0, "weekly exits 0")
        check("scoop the soul" in out, "the learned phrase is in the report")
        check(
            'iris-learn forget "scoop the soul"' in out,
            "the undo command is in the report",
        )
        check_report_lines(out)


def test_weekly_post_calls_the_sender():
    with tempfile.TemporaryDirectory() as d:
        w = World(d)
        twice_world(w)
        w.flush()
        env = {**os.environ, "IRIS_MATRIX_SEND": str(w.sender)}
        env.pop("IRIS_OWNER_TARGET", None)
        argv = [sys.executable, "-I", str(HERE / "iris_learn.py")]
        argv += [
            a
            for a in w.argv("weekly", "--post")
            if a not in ("--matrix-send", str(w.sender))
        ]
        r = subprocess.run(
            argv, env=env, capture_output=True, text=True, check=False, timeout=60
        )
        check(r.returncode == 0, f"weekly --post exit {r.returncode}: {r.stderr}")
        sent = w.sent.read_text().splitlines()
        check(
            sent[:5] == ["-q", "--to", "matrix:!room:test", "--text-only", "-"],
            f"the default target is the voice notes room: {sent[:5]}",
        )
        check(
            sent[5].startswith("Iris weekly learning report"),
            "the report is on stdin",
        )
        check(
            "scoop the soul" in "\n".join(sent), "the message names the learned phrase"
        )
        check(
            r.stdout.startswith("Iris weekly learning report"),
            "the report is also printed",
        )
        w.sent.unlink()
        for flag_value in ("push", "telegram:42"):
            code, _, err = w.run("weekly", "--post", "--owner-target", flag_value)
            sent = w.sent.read_text().splitlines()
            check(
                code == 0
                and sent[:5] == ["-q", "--to", flag_value, "--text-only", "-"],
                f"--owner-target {flag_value} is used as is: {code} {sent[:5]} {err!r}",
            )
            w.sent.unlink()
        code, _, err = w.run("weekly", "--post", "--owner-target", "Bad Target")
        sent = w.sent.read_text().splitlines()
        check(
            code == 0
            and sent[:5] == ["-q", "--to", "matrix:!room:test", "--text-only", "-"]
            and "not a valid target" in err,
            f"an invalid target is matrix, said once: {code} {sent[:5]} {err!r}",
        )
        w.sent.unlink()
        env["IRIS_OWNER_TARGET"] = "push"
        r2 = subprocess.run(
            argv, env=env, capture_output=True, text=True, check=False, timeout=60
        )
        check(
            r2.returncode == 0
            and w.sent.read_text().splitlines()[:5]
            == ["-q", "--to", "push", "--text-only", "-"],
            f"IRIS_OWNER_TARGET=push is read: {r2.returncode} {r2.stderr!r}",
        )
        w.sent.unlink()
        w.run("weekly")
        check(not w.sent.exists(), "no --post, nothing sent")
        w.sender.write_text("#!/bin/sh\nexit 4\n")
        code, _, err = w.run("weekly", "--post")
        check(code == 1 and "exit 4" in err, f"a failed post exits 1: {code} {err!r}")
        check("Scoop" not in err and "skip" not in err, "no transcript in the failure")


def test_missing_pieces_are_reported_not_raised():
    with tempfile.TemporaryDirectory() as d:
        w = World(d)
        w.spool(T0, "hello", outcome="hermes", reply="hi")
        w.db_path.unlink()
        rows = w.rows()
        check(
            rows[0]["outcome"] == "hermes" and not rows[0]["clarified"],
            "no db: no reply flags",
        )
        shutil.rmtree(w.relay)
        code, _, err = w.run("pairs", "--rows", str(w.root / "none.jsonl"))
        check(code == 1 and "iris_intents.py" in err, f"no relay dir: {code} {err!r}")


test_mine_outcomes()
test_attribution_limits()
test_journal_failure_is_reported()
test_pairs()
test_propose()
test_canonical_phrases_resolve()
test_apply_and_forget()
test_the_learned_file_is_in_the_data_dir_and_an_old_one_is_carried_over()
test_report_has_no_other_transcripts()
test_weekly_post_calls_the_sender()
test_missing_pieces_are_reported_not_raised()
print("ok: iris-learn mine, pairs, propose, apply, forget, report and weekly")
