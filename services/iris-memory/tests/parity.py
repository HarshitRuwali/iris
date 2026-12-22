"""Run the Python and the Rust iris-memory on the same fixtures and compare what they do.

    python3 parity.py <path to the Rust iris-memory>

Each scenario runs twice, once per program, each in a sandbox HOME of its own, against a stub
HTTP server for the model queue and open-memory. After it, the output of every step, the exit
codes, every table of the database, the file modes, the files written and the requests the
server saw must be the same (times of day aside). Nothing outside the sandboxes is read or
written. Exit 0 when they all match.
"""

import http.server
import json
import os
import pathlib
import random
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading

SERVICE = pathlib.Path(__file__).resolve().parent.parent
PYTHON = [sys.executable, "-B", "-E", "-s", str(SERVICE / "iris_memory_cli.py")]
STAMP = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ")
CLOCK = re.compile(r"(?<=\[)\d\d:\d\d(?= )")


class Stub(http.server.ThreadingHTTPServer):
    """The model queue and open-memory in one, answering what a scenario queued."""

    def __init__(self):
        super().__init__(("127.0.0.1", 0), Handler)
        self.seen, self.replies, self.chunks, self.status = [], [], [], 200
        threading.Thread(target=self.serve_forever, daemon=True).start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server_address[1]}"


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def answer(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
        self.server.seen.append(
            (self.command, self.path, STAMP.sub("T", CLOCK.sub("H", body)))
        )
        if self.path == "/memory/search":
            reply = {"chunks": self.server.chunks}
        elif self.path.startswith("/memory/"):
            reply = {"ok": True}
        else:
            content = self.server.replies.pop(0) if self.server.replies else ""
            reply = {"choices": [{"message": {"content": content}}]}
        data = json.dumps(reply).encode()
        self.send_response(self.server.status)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_POST = do_DELETE = answer


class Box:
    """One program in one sandbox HOME."""

    def __init__(self, program, stub):
        self.program, self.stub = program, stub
        self.home = pathlib.Path(tempfile.mkdtemp(prefix="iris-parity-"))
        (self.home / ".config/iris").mkdir(parents=True)
        (self.home / ".config/iris/work-terms").write_text("# mine\nacmecorp\n")
        self.db = self.home / ".local/share/iris/memory/memory.db"
        self.log = []

    def run(self, *args, stdin="", env=None, program=None):
        base = {
            "HOME": str(self.home),
            "PATH": os.environ["PATH"],
            "TZ": "Asia/Kolkata",
            "LANG": "C.UTF-8",
            "IRIS_MEMORY_MODEL_URL": f"{self.stub.url}/v1/chat/completions",
        }
        base.update(env or {})
        done = subprocess.run(
            [*(program or self.program), *args],
            check=False,
            input=stdin,
            env=base,
            cwd=self.home,
            capture_output=True,
            text=True,
            timeout=60,
        )
        shown = tuple(self.clean(a) for a in args[:3])
        step = (
            shown,
            done.returncode,
            self.clean(done.stdout),
            self.clean(done.stderr),
        )
        self.log.append(step)
        return done

    def clean(self, text):
        text = text.replace(str(self.home), "~").replace(self.stub.url, "URL")
        text = text.replace(self.stub.url.removeprefix("http://"), "HOST")
        return STAMP.sub("T", CLOCK.sub("H", text))

    def sql(self, *statements):
        self.db.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self.db) as db:
            for statement in statements:
                db.executescript(statement)

    def state(self):
        """The database, the modes and the files outside it."""
        out = {}
        if self.db.exists():
            with sqlite3.connect(self.db) as db:
                names = db.execute(
                    "SELECT name, sql FROM sqlite_master ORDER BY type, name"
                ).fetchall()
                out["schema"] = names
                for table in ("facts", "episodes", "daily_summaries", "meta"):
                    rows = db.execute(f"SELECT * FROM {table} ORDER BY 1, 2").fetchall()
                    out[table] = self.clean(repr(rows))
        for path in sorted(self.home.rglob("*")):
            if path.is_file() and not path.name.startswith("memory.db-"):
                mode = oct(path.stat().st_mode & 0o777)
                text = "" if path.suffix == ".db" else self.clean(path.read_text())
                out[str(path.relative_to(self.home))] = (mode, text)
        out["dir mode"] = (
            oct(self.db.parent.stat().st_mode & 0o777)
            if self.db.parent.exists()
            else ""
        )
        return out


def remember(box, kind, name, description, body, *more, **kw):
    return box.run(
        "remember", "--type", kind, "--name", name,
        "--description", description, "--body", body, *more, **kw
    )  # fmt: skip


def command_line(box, stub):
    for args in (
        ["-h"], ["--help"], ["--he"], [],
        *([c, "-h"] for c in ["profile", "recall", "remember", "forget", "episodes", "log", "summarise", "distill", "export", "seed", "import-hermes", "sync", "mcp"]),
        ["bogus"], ["prof"], ["--zz", "profile"], ["forget"], ["forget", "x"],
        ["forget", "1", "2"], ["recall"], ["recall", "a", "-k", "z"],
        ["profile", "--scope", "x"], ["profile", "--sco=work"], ["profile", "--scope"],
        ["remember"], ["remember", "--type", "x"], ["log"], ["export", "--zz"],
        ["episodes", "-n", " 3 "], ["episodes", "-n3"], ["--db"], ["--no-semantic", "profile"],
        ["distill", "--s", "x"], ["summarise", "--date", "x"],
        ["summarise", "--date", "2026-13-01"], ["summarise", "--date", "2026-02-30"],
    ):  # fmt: skip
        box.run(*args)


def facts(box, stub):
    remember(box, "device", "Lamp Look!", "default lamp look", "warm: R255")
    remember(box, "device", "lamp-look", "default lamp look", "warm: R255")
    remember(box, "device", "lamp-look", "default lamp look", "cool white")
    remember(box, "preference", "coffee", "flat white", "no sugar", "--source", "a\n b")
    remember(box, "project", "deploy", "acme corp deploys", "Friday")
    remember(box, "project", "deploy2", "AcmeCorp deploys", "Friday")
    remember(box, "user", "w", "=> work\nthing", "x")
    remember(box, "user", "w2", "plain", "> x\n `=> Work.` y")
    remember(box, "user", "hindi", "रोशनी की पसंद", "लैंप का रंग गर्म रखें")
    remember(box, "user", "!!!", "d", "b")
    remember(box, "user", "n", "   ", "b")
    remember(box, "user", "n", "d" * 201, "b")
    remember(box, "user", "n", "d", "b" * 4001)
    remember(box, "user", "n", "d", "the password is hunter22")
    remember(box, "user", "n" * 100, "long name", "body")
    # The programs run one after the other: pin the times so the order does not depend
    # on which second a fact was saved in.
    box.sql("UPDATE facts SET updated = '2026-01-01T00:00:00Z'")
    for scope in ("personal", "work"):
        box.run("profile", "--scope", scope)
        box.run("export", "--all", "--scope", scope)
    box.run("recall", "lamp colour white")
    box.run("recall", "deploys friday", "--scope", "work")
    box.run("recall", "रोशनी पसंद", "-k", "1")
    box.run("recall", "the and")
    box.run("recall", "nothingatall")
    box.run("forget", "1")
    box.run("forget", "999")
    box.run("export", "--out", "out.md")
    box.run("export", "--out", str(box.home / "out2.md"), "--all")
    for n in range(40):
        remember(box, "reference", f"item-{n}", f"item number {n} " + "é" * 30, "b")
    box.sql("UPDATE facts SET updated = '2026-01-01T00:00:00Z'")
    box.run("profile")


def episodes(box, stub):
    box.run("log", "--origin", " voice ", "--said", "lamp on", "--reply", "done",
            "--actions", '[{"skill": "lamp", "z": 1, "a": [1.5, true, null]}, "x", 2]')  # fmt: skip
    box.run("log", "--origin", "voice", "--said", "my otp is 4821", "--reply", "ok")
    box.run("log", "--origin", "matrix", "--said", "standup", "--work")
    box.run("log", "--origin", "voice", "--said", "acmecorp build", "--reply", "r")
    box.run("log", "--origin", "  ", "--said", "x")
    box.run("log", "--origin", "v", "--said", "x", "--actions", "{}")
    box.run("log", "--origin", "v", "--said", "x", "--actions", "nope")
    for scope in ("personal", "work"):
        box.run("episodes", "--scope", scope)
    box.run("episodes", "-n", "1")
    box.run("episodes", "-n", "-1")
    box.run("episodes", "--query", "lamp")
    box.run("episodes", "--query", "lamp", "--since", "2999-01-01T00:00:00Z")
    box.run("episodes", "--query", "the")
    box.run("episodes", "--query", "")


def guard_fuzz(box, stub):
    """Short texts glued from the pieces the rules look for: the same ones must be withheld."""
    pieces = [
        "password", " is ", " = ", ":", "token", "api_key", "sk-", "ghp_", "AKIA", "eyJ",
        "bearer ", "a1b2c3d4e5", "ABCDEFGHIJ", "klmnopqrstuvwxyz", "/", "+", "=", "-",
        " ", "\n", "  ", "otp", "code", "zip ", "pin ", "one-time ", "is your ", "4111",
        "1111", "1234", "5678", "9", "0", "666", "000", "123-45-6789", "2345 6789 0123",
        "GB82", "WEST", "ABCDE1234F", "é", "प", ".", ",", "_", "x" * 41, "=> work",
        # Vowel signs, joiners, other numbers and digits of other scripts.
        "\u0940", "\u093f", "\u200d", "\u200c", "\u0301", "\u203f", "\u00b2", "\u0130", "\u0131",
        "\u096a", "\u0967\u0967\u0967", "\u096e\u0968",
    ]  # fmt: skip
    rng = random.Random(7)
    texts = [
        "कीtoken is abcd1234",
        "मेरीpassword: hunter22",
        "code: 4821ी",
        "ABCDE1234Fी",
        "a\u200dtoken is abcd1234",
        "४१११ ११११ ११११ ११११",
        "GB८२ WEST 1234 5698 7654 32",
        "=> workी",
        "one-t\u0131me code 4821",
        "ONE-T\u0130ME PIN 4821",
    ]
    texts += ["".join(rng.choices(pieces, k=rng.randint(1, 9))) for _ in range(490)]
    # Every string of an action is checked on its own, so one run checks twenty-five.
    for at in range(0, len(texts), 25):
        box.run("log", "--origin", "v", "--said=" + texts[at],
                "--actions", json.dumps(texts[at : at + 25]))  # fmt: skip


def seeding(box, stub):
    notes = box.home / "notes"
    notes.mkdir()
    (notes / "USER.md").write_text(
        "**Name:** likes short replies. And more.\n§\n**Secret:** password is abcdef\n"
        "§\nTopics: a, b\n§\nplain entry with no label at all, long "
        + "word "
        * 60
        + "\n"
        "§\n**Name:** again\n§\n" + "y" * 4100 + "\n§\n!!!\n"
    )
    (notes / "MEMORY_PROJECTS.md").write_text(
        "intro\n## Alpha tool\nBuilds `things`. Fast!\n\n### Sub part\n\n## \nBeta\ntext\n## Empty\n"
    )
    (notes / "DASHBOARD.md").write_text("x\n")
    (notes / "other.md").write_text("## One\r\nwindows line ends\r\n")
    (notes / "skip.txt").write_text("## No\nnot markdown\n")
    for apply in ([], ["--apply"], ["--apply"]):
        box.run("import-hermes", "--dir", str(notes), *apply)
        box.run("seed", *apply)
    seed = box.home / "seed.json"
    seed.write_text(json.dumps([{"type": "nope", "name": "a"},
        {"type": "user", "name": "A b", "description": "d", "body": "b"},
        {"type": "user", "name": "a-b", "description": "d", "body": "b"}]))  # fmt: skip
    box.run("seed", "--file", str(seed), "--apply")
    box.run("import-hermes", "--dir", "~/notes")
    box.run("export")


def operations(*ops):
    return json.dumps({"operations": list(ops)})


def op(kind, name, body, **more):
    return {"op": kind, "type": "preference", "name": name,
            "description": f"about {name}", "body": body, "reason": "stated", **more}  # fmt: skip


def writer(box, stub):
    box.run("distill")
    box.run("log", "--origin", "gmail", "--said", "read mail")
    box.run("distill")
    for n in range(3):
        box.run("log", "--origin", "voice", "--said", f"I like tea number {n}",
                "--actions", '[{"name": "n"}, {"x": 1}, "plain"]')  # fmt: skip
    box.run("log", "--origin", "voice", "--said", "meeting about acmecorp")
    stub.replies.append(
        "```json\n" + operations(op("create", "tea", "drinks green tea")) + "\n```"
    )
    box.run("distill", "--dry-run")
    stub.replies.append(operations(
        op("create", "tea", "drinks green tea"),
        op("create", "Tea", "drinks green tea"),
        op("create", "other-tea", "drinks green tea"),
        op("update", "tea", "drinks oolong tea", target="tea"),
        op("supersede", "tea-new", "drinks black coffee", target="tea"),
        op("update", "gone", "x", target="nothing"),
        op("update", "gone", "x", target="!!!"),
        op("create", "s", "the token is abcd1234"),
        op("create", "s", "acmecorp thing"),
        op("zap", "s", "x"), op("create", "s", "x", extra=1),
        {"name": 5}, "not an object",
        op("update", "s", "x"),
    ))  # fmt: skip
    box.run("distill", "--since", "2000-01-01T00:00:00Z")
    stub.replies.append(operations(*[op("create", f"n{i}", "x") for i in range(11)]))
    box.run("distill", "--since", "2000-01-01")
    for reply in ("not json", "[]", '{"operations": 1}', ""):
        stub.replies.append(reply)
        box.run("distill", "--since", "2000-01-01T00:00:00Z")
    stub.status = 500
    box.run("distill", "--since", "2000-01-01T00:00:00Z")
    stub.status = 200
    box.run("distill", env={"IRIS_MEMORY_MODEL_URL": "http://127.0.0.1:1/x"},
            program=None)  # fmt: skip
    stub.replies.append(operations(op("create", "wk", "weekly sync")))
    box.run("distill", "--scope", "work")
    box.run("distill", "--scope", "work")
    stub.replies += ["  The owner drank tea.  ", "Work happened."]
    today = subprocess.run(["date", "+%F"], env={"TZ": "Asia/Kolkata"},
                           capture_output=True, text=True, check=True).stdout.strip()  # fmt: skip
    box.run("summarise", "--date", today)
    box.run("summarise", "--date", today)
    stub.replies.append("Redone, the code is 4821.")
    box.run(
        "summarise", "--date", today.replace("-", ""), "--force", "--scope", "personal"
    )
    box.run("summarise", "--date", "2001-01-01")
    box.run("summarise", "--date", "2001-01-01", "--scope", "work")
    box.run("summarise")
    box.run("export")
    box.run("export", "--scope", "work")
    key = box.home / "key"
    key.write_text("unused\n")
    key.chmod(0o644)
    stub.replies.append(operations())
    box.run("distill", "--since", "2000-01-01T00:00:00Z",
            env={"IRIS_MEMORY_REMOTE_MODEL": "1", "IRIS_MEMORY_ANTHROPIC_KEY_FILE": "~/key"})  # fmt: skip


def semantic(box, stub):
    on = {"IRIS_MEMORY_SEMANTIC_URL": stub.url + "/"}
    remember(box, "user", "a", "alpha thing", "body one", env=on)
    remember(box, "user", "b", "beta thing", "body two", env=on)
    remember(box, "user", "a", "alpha thing", "body three", env=on)
    remember(box, "user", "w", "acmecorp plan", "body", env=on)
    remember(box, "user", "m", "from mail", "body", "--source", "gmail:x", env=on)
    stub.chunks = [
        {"file_path": "iris/facts/2.md", "score": 0.9},
        {"file_path": "iris/facts/1.md", "score": 0.8},
        {"file_path": "iris-work/facts/4.md", "score": 0.7},
        {"file_path": "iris/facts/999.md"},
        {"file_path": "junk"},
    ]
    box.run("recall", "gamma", env=on)
    box.run("recall", "alpha", env=on)
    box.run("recall", "my password is secret1", env=on)
    box.run("recall", "plan", "--scope", "work", env=on)
    box.run("--no-semantic", "recall", "gamma", env=on)
    box.run("sync", env=on)
    box.run("forget", "2", env=on)
    box.run("sync")
    stub.status = 503
    box.run("sync", env=on)
    box.run("recall", "alpha", env=on)
    stub.status = 200
    box.run("sync", env={"IRIS_MEMORY_SEMANTIC_URL": "http://127.0.0.1:1"})


def mcp(box, stub):
    def call(ident, name, arguments=None):
        params = {"name": name}
        if arguments is not None:
            params["arguments"] = arguments
        return {"jsonrpc": "2.0", "id": ident, "method": "tools/call", "params": params}

    note = {"type": "user", "name": "n", "description": "d é", "body": "b"}
    messages = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize",
         "params": {"protocolVersion": "2025-03-26"}},
        {"jsonrpc": "2.0", "id": "x", "method": "initialize", "params": {}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": {"b": 1, "a": None}, "method": "ping", "params": []},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 3, "method": "nope"},
        {"jsonrpc": "2.0", "id": 4, "method": 5},
        {"jsonrpc": "1.0", "id": 5, "method": "ping"},
        [1], 7,
        {"jsonrpc": "2.0", "id": 6, "method": "ping", "params": "x"},
        call(7, "memory_remember", note),
        call(8, "memory_remember", {**note, "body": "password is abcdefg"}),
        call(9, "memory_remember", {**note, "type": "zz"}),
        call(10, "memory_remember", {**note, "scope": "all"}),
        call(11, "memory_remember", {**note, "name": "w", "body": "acmecorp"}),
        call(12, "memory_profile"),
        call(13, "memory_profile", {"scope": "work"}),
        call(14, "memory_profile", {"scope": 1}),
        call(15, "memory_recall", {"query": "d é body b"}),
        call(16, "memory_recall", {"query": "d", "k": "x"}),
        call(17, "memory_recall", {"query": "d", "k": None}),
        call(18, "memory_recall", {"query": "d", "k": [1]}),
        call(19, "memory_recall", {"k": 2.9}),
        call(28, "memory_remember", {**note, "name": "n2", "body": "b two"}),
        call(29, "memory_recall", {"query": "d é body b"}),
        call(30, "memory_recall"),
        call(20, "memory_episodes"),
        call(21, "memory_episodes", {"query": "lamp", "since": "2000", "n": 500}),
        call(22, "memory_episodes", {"query": "lamp", "since": 5}),
        call(23, "memory_episodes", {"query": "lamp", "since": {"a": 1}}),
        call(24, "memory_forget", {"id": 1}),
        call(25, "memory_profile", [1]),
        call(26, "memory_profile", {}),
        {"jsonrpc": "2.0", "id": 27, "method": "tools/call"},
    ]  # fmt: skip
    box.run("log", "--origin", "voice", "--said", "lamp on", "--reply", "ok")
    box.run("log", "--origin", "voice", "--said", "lamp off", "--reply", "done")
    lines = "\n".join(json.dumps(m) for m in messages) + "\n\n{bad\n"
    box.run("mcp", stdin=lines)
    box.run("mcp", stdin=lines, env={"IRIS_MEMORY_MCP_WRITE": "1"})


OLD_SCHEMA = """
CREATE TABLE facts (id INTEGER PRIMARY KEY AUTOINCREMENT, type TEXT NOT NULL, name TEXT NOT NULL,
  description TEXT NOT NULL, body TEXT NOT NULL, source TEXT NOT NULL DEFAULT '',
  created TEXT NOT NULL, updated TEXT NOT NULL, superseded_by INTEGER, active INTEGER NOT NULL DEFAULT 1);
CREATE UNIQUE INDEX facts_active_name ON facts(name) WHERE active = 1;
CREATE TABLE episodes (id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, origin TEXT NOT NULL,
  said TEXT NOT NULL, reply TEXT NOT NULL, actions TEXT NOT NULL DEFAULT '[]');
CREATE TABLE daily_summaries (date TEXT PRIMARY KEY, summary TEXT NOT NULL, created TEXT NOT NULL,
  episodes INTEGER NOT NULL DEFAULT 0, model TEXT NOT NULL DEFAULT '');
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
INSERT INTO facts(type,name,description,body,created,updated)
  VALUES ('user','old','old fact','body','2026-01-01T00:00:00Z','2026-01-01T00:00:00Z');
INSERT INTO episodes(ts,origin,said,reply,actions) VALUES ('2026-01-01T00:00:00Z','voice','a','b','oops');
INSERT INTO daily_summaries VALUES ('2026-01-01','s','2026-01-01T00:00:00Z',1,'m');
INSERT INTO meta VALUES ('distill_since','2026-01-01T00:00:00Z');
"""


def migration(box, stub):
    box.sql(OLD_SCHEMA)
    box.run("export")
    box.run("profile")
    stub.replies.append(operations())
    box.run("distill")


def shared_file(box, stub):
    """One database written by one program and read by the other, both ways."""
    other = PYTHON if box.program != PYTHON else box.rust
    remember(box, "user", "one", "first", "body", program=other)
    remember(box, "user", "one", "first", "body two")
    box.run("log", "--origin", "voice", "--said", "lamp", program=other)
    box.run("log", "--origin", "voice", "--said", "lamp again")
    box.run("export", "--all", program=other)
    box.run("export", "--all")
    box.run("episodes", "--query", "lamp", program=other)
    box.run("forget", "1", program=other)
    box.run("recall", "first body")


SCENARIOS = [
    command_line, facts, episodes, guard_fuzz, seeding, writer, semantic, mcp, migration,
    shared_file,
]  # fmt: skip


# Recall of Hindi differs, and the difference is pinned here (see the README): Python's words
# end at every vowel sign, the Rust program's keep them.
HINDI_FACTS = [
    ("tea", "चाय की पसंद", "चाय में अदरक"),
    ("fan", "पंखा", "रात को पंखा धीमा"),
    ("lamp", "लाइट का रंग", "लैंप का रंग गर्म"),
]
# query: what Python finds, what the Rust program finds
HINDI = {
    "चाय": ([], ["tea"]),
    "पंखा": ([], ["fan"]),
    "रंग": ([], ["lamp"]),
    "पसंद": (["tea"], ["tea"]),
}


def hindi_recall(rust):
    """The scenario line of the known difference, and the problem if it changed."""
    problem = ""
    for side, program in enumerate((PYTHON, [rust])):
        stub = Stub()
        box = Box(program, stub)
        for name, description, body in HINDI_FACTS:
            remember(box, "user", name, description, body)
        for query, wanted in HINDI.items():
            out = box.run("recall", query).stdout
            found = re.findall(r"\(user\) (\w+):", out)
            if found != wanted[side] and not problem:
                who = ("python", "rust")[side]
                problem = f"  {who} recall {query!r}: {found}, not {wanted[side]}"
        stub.shutdown()
        shutil.rmtree(box.home)
    return len(HINDI_FACTS) + len(HINDI), problem


def window(left, right):
    """Both texts from just before their first difference."""
    left, right = repr(left), repr(right)
    at = next((i for i, (a, b) in enumerate(zip(left, right)) if a != b), 0)
    cut = slice(max(at - 150, 0), at + 250)
    return f"  python: {left[cut]}\n  rust:   {right[cut]}"


def first_difference(a, b):
    if len(a) != len(b):
        return f"{len(a)} steps against {len(b)}"
    for left, right in zip(a, b):
        if left != right:
            return f"step {left[0]}\n{window(left[1:], right[1:])}"
    return ""


def compare(scenario, rust):
    boxes, stubs = [], []
    for program in (PYTHON, [rust]):
        stub = Stub()
        box = Box(program, stub)
        box.rust = [rust]
        scenario(box, stub)
        boxes.append(box)
        stubs.append(stub)
    problem = first_difference(boxes[0].log, boxes[1].log)
    left, right = boxes[0].state(), boxes[1].state()
    for key in sorted(set(left) | set(right)):
        if left.get(key) != right.get(key) and not problem:
            problem = f"state {key}\n{window(left.get(key), right.get(key))}"
    seen = [[tuple(x.replace(s.url, "URL") for x in r) for r in s.seen] for s in stubs]
    if seen[0] != seen[1] and not problem:
        diff = next(
            (p for p in zip(*seen) if p[0] != p[1]), (len(seen[0]), len(seen[1]))
        )
        problem = f"requests\n  {diff!r:.1800}"
    steps = len(boxes[0].log)
    for box, stub in zip(boxes, stubs):
        stub.shutdown()
        shutil.rmtree(box.home)
    return steps, len(seen[0]), problem


def main():
    rust = str(pathlib.Path(sys.argv[1]).resolve())
    failed = 0
    for scenario in SCENARIOS:
        steps, requests, problem = compare(scenario, rust)
        failed += bool(problem)
        print(
            f"{'FAIL' if problem else 'ok'} {scenario.__name__}: {steps} runs, {requests} requests"
        )
        if problem:
            print(problem)
    steps, problem = hindi_recall(rust)
    failed += bool(problem)
    print(f"{'FAIL' if problem else 'ok'} hindi_recall: {steps} runs")
    if problem:
        print(problem)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
