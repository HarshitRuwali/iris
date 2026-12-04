"""Properties of iris-memory: the rules its past bugs broke, checked over generated inputs.

Each test names the rule, then checks it over seeded random cases (see prop.py for the seed
and how to replay a failure). Standard library only; every store is a fresh temp directory.
"""

import contextlib
import io
import json
import os
import re
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path[:0] = [
    str(Path(__file__).resolve().parent),
    str(Path(__file__).resolve().parent.parent),
]
import iris_memory_cli as cli
from iris_memory import Memory, Store, ValidationError
from iris_memory import models as models_module
from iris_memory import semantic as semantic_module
from iris_memory.distill import MAX_EPISODES, distill
from iris_memory.exporter import export_markdown
from iris_memory.guard import SensitiveText
from iris_memory.mcp import WRITE_FLAG, McpServer
from iris_memory.models import (
    THINKING_HEADROOM,
    AnthropicClient,
    ModelError,
    QueueClient,
    default_client,
)
from iris_memory.scope import SCOPES, WorkSignals
from iris_memory.semantic import Semantic
from prop import forall
from support import FakeSemantic

BASE = datetime(2026, 11, 26, 10, 0, 0, tzinfo=timezone.utc)


def stamp(seconds):
    return (BASE + timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


class Clock:
    def __init__(self):
        self.seconds = 0

    def __call__(self):
        return stamp(self.seconds)


@contextlib.contextmanager
def memory_in_temp(semantic=None, terms=None):
    """A Memory over a fresh store; yields (memory, clock)."""
    with tempfile.TemporaryDirectory() as tmp:
        clock = Clock()
        store = Store(Path(tmp) / "m" / "m.db", now=clock)
        terms_file = Path(tmp) / "terms.json"
        if terms is not None:
            terms_file.write_text(json.dumps({"terms": terms}))
        memory = Memory(store, semantic, signals=WorkSignals(terms_file))
        try:
            yield memory, clock
        finally:
            store.close()


# --- 3249722: the export is written atomically -----------------------------------------

FAULTS = (None, None, "fsync", "chmod", "replace")
NAMES = ("export.md", "my export.md", "-dash.md", "two\nlines.md", ".hidden", "a" * 60)


def gen_export(rng):
    name = rng.choice(NAMES) + rng.choice(("", ".txt", " x"))
    old = rng.choice((None, "", "old export\n", "x" * rng.randrange(5000)))
    text = "".join(rng.choice("ab \né中") for _ in range(rng.randrange(60)))
    if rng.random() < 0.3:  # the encoder fails part way through the write
        cut = rng.randrange(len(text) + 1)
        text = text[:cut] + "\ud800" + text[cut:]
    return name, old, text, rng.choice(FAULTS)


def check_export(case):
    name, old, text, fault = case
    with tempfile.TemporaryDirectory() as tmp:
        directory = Path(tmp)
        target = directory / name
        if old is not None:
            target.write_text(old, encoding="utf-8")
            os.chmod(target, 0o644)
        inject = (
            mock.patch.object(cli.os, fault, side_effect=OSError("disk full"))
            if fault
            else contextlib.nullcontext()
        )
        failed = False
        try:
            with inject:
                cli._write_private(target, text)
        except (OSError, UnicodeEncodeError):
            failed = True
        assert failed == bool(fault or "\ud800" in text), (failed, fault)
        if failed and old is None:
            assert not target.exists(), "a failed first export left a file"
            assert not list(directory.iterdir()), "a temp file was left behind"
        elif failed:
            assert target.read_text(encoding="utf-8") == old, "old export changed"
            assert [p.name for p in directory.iterdir()] == [name], "temp file left"
        else:
            assert target.read_text(encoding="utf-8") == text
            assert os.stat(target).st_mode & 0o777 == 0o600
            assert [p.name for p in directory.iterdir()] == [name]


class ExportAtomicTest(unittest.TestCase):
    def test_a_reader_sees_the_old_export_or_the_new_never_a_part(self):
        """For every text, old file and failing step: old kept on failure, no temp left."""
        forall(gen_export, check_export, cases=150)


# --- b09c7c5: the distiller never skips an episode ------------------------------------

ORIGINS = ("voice", "voice", "wake", "mail", "calendar", "skill:gmail", "Calendar-sync")


class Collector:
    """A model client that answers "no operations" and records which episodes it was shown."""

    name = "collector"

    def __init__(self):
        self.seen = set()

    def complete(self, system, user, max_tokens=800):
        self.seen.update(int(n) for n in re.findall(r"\bep(\d+)x\b", user))
        return '{"operations": []}'


def gen_distill_ops(rng):
    ops = []
    for _ in range(rng.randrange(2, 9)):
        kind = rng.choice(("log", "log", "log", "tick", "pass"))
        if kind == "log":
            count = rng.choice((1, 1, 2, 5, 30, 61, 70, 130))
            ops.append(("log", count, rng.choice(ORIGINS), rng.random() < 0.2))
        elif kind == "tick":
            ops.append(("tick", rng.choice((0, 1, 2))))
        else:
            ops.append(("pass",))
    return ops


def check_no_episode_skipped(ops):
    with memory_in_temp() as (memory, clock):
        client, eligible, work, counter = Collector(), {}, set(), [0]
        watermark = [0]

        def log(count, origin, is_work):
            for _ in range(count):
                counter[0] += 1
                scope = "work" if is_work else "personal"
                said = f"ep{counter[0]}x"
                eid = memory.store.add_episode(origin, said, "", None, scope)
                if is_work:
                    work.add(counter[0])
                elif not origin.lower().startswith(
                    ("mail", "gmail", "calendar", "skill:gmail")
                ):
                    eligible[eid] = counter[0]

        def run_pass():
            result = distill(memory, client)
            mark = int(memory.store.get_meta("distill_last_id") or 0)
            assert mark >= watermark[0], "the watermark moved back"
            assert result.episodes <= MAX_EPISODES, "a pass read more than a batch"
            watermark[0] = mark
            for eid, n in eligible.items():
                assert eid > mark or n in client.seen, f"episode {n} skipped"
            return result

        for op in ops:
            if op[0] == "log":
                log(*op[1:])
            elif op[0] == "tick":
                clock.seconds += op[1]
            else:
                run_pass()
        for _ in range(8):
            run_pass()
        assert set(eligible.values()) <= client.seen, "a backlog was not drained"
        assert not (work & client.seen), "a work episode reached the personal prompt"


class DistillWatermarkTest(unittest.TestCase):
    def test_no_eligible_episode_is_ever_passed_without_being_read(self):
        """For every log/pass interleaving: the watermark never passes an unread episode."""
        forall(gen_distill_ops, check_no_episode_skipped, cases=60)

    def test_a_timestamp_watermark_converts_without_skipping_a_shared_second(self):
        """For every episode times and every `since`/old watermark: all ts >= it are read."""

        def gen(rng):
            seconds = sorted(rng.randrange(0, 6) for _ in range(rng.randrange(1, 25)))
            origins = [rng.choice(ORIGINS) for _ in seconds]
            return seconds, origins, rng.randrange(-1, 8), rng.choice(("since", "old"))

        def check(case):
            seconds, origins, since, how = case
            with memory_in_temp() as (memory, clock):
                client, expected = Collector(), set()
                for n, (second, origin) in enumerate(zip(seconds, origins), 1):
                    clock.seconds = second
                    memory.store.add_episode(origin, f"ep{n}x", "", None)
                    private = origin.lower().startswith(
                        ("mail", "gmail", "cal", "skill:gmail")
                    )
                    if second >= since and not private:
                        expected.add(n)
                clock.seconds = 30
                if how == "old":
                    memory.store.set_meta("distill_since", stamp(since))
                    distill(memory, client)
                else:
                    distill(memory, client, since=stamp(since))
                assert expected <= client.seen, (
                    f"skipped {sorted(expected - client.seen)}"
                )

        forall(gen, check, cases=150)


# --- 3861469, 4585b65: the MCP server ---------------------------------------------------

READ_TOOLS = {"memory_profile", "memory_recall", "memory_episodes"}
LAMP = {"type": "device", "name": "lamp", "description": "the lamp", "body": "warm"}
FLAG_VALUES = (None, "", "0", "1", "true", "yes", " 1", "1 ", "11", "on", "TRUE", "2")


def rpc(server, method, params=None, ident=1):
    message = {"jsonrpc": "2.0", "id": ident, "method": method}
    if params is not None:
        message["params"] = params
    return server.handle(message)


def gen_env(rng):
    env = {}
    value = rng.choice(FLAG_VALUES)
    if value is not None:
        env[WRITE_FLAG] = value
    for _ in range(rng.randrange(3)):
        env[rng.choice(("HOME", "PATH", "IRIS_MEMORY_DB", "X"))] = rng.choice(
            ("a", "1")
        )
    if rng.random() < 0.2:
        env[WRITE_FLAG.lower()] = "1"
    return env


def check_write_gate(env):
    writes = env.get(WRITE_FLAG) == "1"
    with memory_in_temp() as (memory, _):
        seed = memory.remember("device", "kettle", "the kettle", "boils", "test")
        server = McpServer(memory, env=env)
        names = [t["name"] for t in rpc(server, "tools/list")["result"]["tools"]]
        assert READ_TOOLS <= set(names)
        assert ("memory_remember" in names) == writes, names
        assert "memory_forget" not in names, "a deleting tool is listed"
        count = lambda: len(memory.store.list_facts(True, SCOPES))
        before = count()
        reply = rpc(
            server, "tools/call", {"name": "memory_remember", "arguments": LAMP}
        )
        assert reply["result"]["isError"] == (not writes), reply
        if not writes:
            assert WRITE_FLAG in reply["result"]["content"][0]["text"]
        assert count() == before + (1 if writes else 0)
        for name in ("memory_forget", "memory_delete"):
            args = {"id": seed.id}
            gone = rpc(server, "tools/call", {"name": name, "arguments": args})
            assert "error" in gone, gone
        assert memory.store.get_fact(seed.id) is not None, "a fact was deleted over MCP"


class McpGateTest(unittest.TestCase):
    def test_only_read_tools_are_exposed_unless_the_flag_is_exactly_one(self):
        """For every environment: remember needs flag == "1", forget never exists."""
        forall(gen_env, check_write_gate, cases=80)


DB_ERRORS = (
    sqlite3.OperationalError,
    sqlite3.DatabaseError,
    sqlite3.IntegrityError,
    sqlite3.ProgrammingError,
    sqlite3.InterfaceError,
    sqlite3.NotSupportedError,
    sqlite3.DataError,
)
CALLS = {
    "memory_profile": ("profile", {}),
    "memory_recall": ("recall", {"query": "lamp"}),
    "memory_episodes": ("recent", {"n": 3}),
    "memory_remember": ("remember", LAMP),
}


def gen_db_failure(rng):
    kind = rng.choice(DB_ERRORS)
    message = rng.choice(
        ("database is locked", "disk I/O error", "", "no such table: x")
    )
    order = rng.sample(sorted(CALLS), len(CALLS))
    return kind, message, order


def check_db_error_is_a_tool_error(case):
    kind, message, order = case
    with memory_in_temp() as (memory, _):
        server = McpServer(memory, env={WRITE_FLAG: "1"})
        lines = []
        for ident, tool in enumerate(order, 1):
            args = {"name": tool, "arguments": CALLS[tool][1]}
            lines.append(
                {"jsonrpc": "2.0", "id": ident, "method": "tools/call", "params": args}
            )
            lines.append({"jsonrpc": "2.0", "id": 100 + ident, "method": "ping"})
        patches = [
            mock.patch.object(memory, method, side_effect=kind(message))
            for method, _ in CALLS.values()
        ]
        sink = io.StringIO()
        with contextlib.ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            server.serve(io.StringIO("\n".join(json.dumps(m) for m in lines)), sink)
        replies = [json.loads(line) for line in sink.getvalue().splitlines()]
        assert [r["id"] for r in replies] == [m["id"] for m in lines], "server stopped"
        for reply in replies:
            if reply["id"] < 100:
                assert reply["result"]["isError"] is True, reply
                assert "database error" in reply["result"]["content"][0]["text"]
            else:
                assert reply["result"] == {}, reply


class McpDatabaseErrorTest(unittest.TestCase):
    def test_a_database_error_is_one_failed_call_and_the_server_keeps_serving(self):
        """For every sqlite3 error class and tool: isError result, then later calls answer."""
        forall(gen_db_failure, check_db_error_is_a_tool_error, cases=60)


# --- 8dccfcc: the hosted model is opt-in ------------------------------------------------

KEY_STATES = (None, 0o600, 0o400, 0o640, 0o644, 0o660, 0o604, "dir")


def gen_client_env(rng):
    env = {}
    flag = rng.choice(FLAG_VALUES)
    if flag is not None:
        env["IRIS_MEMORY_REMOTE_MODEL"] = flag
    if rng.random() < 0.3:
        env["IRIS_MEMORY_ANTHROPIC_MODEL"] = rng.choice(("m-one", "m-two"))
    if rng.random() < 0.3:
        env["IRIS_MEMORY_MODEL"] = rng.choice(("q-one", "q-two"))
    return env, rng.choice(KEY_STATES)


def check_default_client(case):
    env, state = case
    with tempfile.TemporaryDirectory() as tmp:
        key = Path(tmp) / "anthropic.key"
        if state == "dir":
            key.mkdir()
        elif state is not None:
            key.write_text("not-a-real-key")
            os.chmod(key, state)
        env = {**env, "IRIS_MEMORY_ANTHROPIC_KEY_FILE": str(key)}
        client = default_client(env)
    hosted = env.get("IRIS_MEMORY_REMOTE_MODEL") == "1" and state in (0o600, 0o400)
    assert isinstance(client, AnthropicClient) == hosted, (type(client), hosted)
    if not hosted:
        assert isinstance(client, QueueClient), "a hosted client without the opt-in"


class HostedModelOptInTest(unittest.TestCase):
    def test_a_key_file_alone_never_selects_the_hosted_model(self):
        """For every flag value and key file state: hosted iff flag == "1" and a 0600 key."""
        with mock.patch.object(models_module.log, "warning"):  # a 0644 key is logged
            forall(gen_client_env, check_default_client, cases=120)


# --- 6c1edd3: a valid Anthropic request and only the text blocks read -------------------

BLOCK_TYPES = ("text", "text", "thinking", "redacted_thinking", "tool_use", "other")
STOPS = (None, "end_turn", "max_tokens", "refusal", "stop_sequence")


def gen_blocks(rng):
    blocks = []
    for n in range(rng.randrange(0, 5)):
        kind = rng.choice(BLOCK_TYPES)
        block = {"type": kind}
        if kind == "text" or rng.random() < 0.6:
            block["text"] = rng.choice(
                ("", " ", f"part{n}", f" spaced {n} ", f"LEAK{n}")
            )
        if kind == "thinking":
            block["thinking"] = "hmm"
        if rng.random() < 0.1:
            block = rng.choice(("junk", 3, None))
        blocks.append(block)
    return blocks


def gen_reply(rng):
    blocks = gen_blocks(rng)
    for block in blocks:
        if isinstance(block, dict) and block.get("type") != "text" and "text" in block:
            block["text"] = block["text"] + "LEAK-NONTEXT"
    reply = {"content": blocks, "stop_reason": rng.choice(STOPS)}
    if reply["stop_reason"] == "refusal" and rng.random() < 0.5:
        reply["stop_details"] = rng.choice(({"category": "cyber"}, {}, "x"))
    return reply, rng.randrange(1, 3000)


def expected_text(reply):
    return "".join(
        b.get("text", "")
        for b in reply["content"]
        if isinstance(b, dict) and b.get("type") == "text"
    ).strip()


def check_anthropic(case):
    reply, cap = case
    sent = []

    def fake(method, url, payload=None, headers=None, timeout=5.0):
        sent.append(payload)
        return reply

    with tempfile.TemporaryDirectory() as tmp:
        key = Path(tmp) / "k"
        key.write_text("not-a-real-key")
        client = AnthropicClient(str(key))
        with mock.patch.object(models_module, "request_json", fake):
            try:
                text, error = client.complete("system", "user", cap), None
            except ModelError as err:
                text, error = None, str(err)
    payload = sent[0]
    for banned in ("temperature", "top_p", "top_k"):
        assert banned not in payload, f"{banned} makes the API answer HTTP 400"
    assert payload["max_tokens"] == cap + THINKING_HEADROOM
    assert payload["output_config"] == {"effort": "low"}
    want = expected_text(reply)
    if reply["stop_reason"] == "refusal":
        assert error and "declined" in error, (text, error)
    elif want:
        assert text == want, (text, want)
        assert "LEAK-NONTEXT" not in text, "a non-text block was read as the answer"
    else:
        assert error is not None and text is None, (text, error)
        assert ("max_tokens" in error) == (reply["stop_reason"] == "max_tokens")


class AnthropicRequestTest(unittest.TestCase):
    def test_request_has_no_sampling_params_and_only_text_blocks_are_the_answer(self):
        """For every reply shape: the answer is the text blocks, refusal and cap are named."""
        forall(gen_reply, check_anthropic, cases=300)


# --- 4b9b5ad: work content never reaches a personal reader ----------------------------

SIGNALS = (
    "optimuslabs",
    "Optimus_Labs",
    "optimus  labs",
    "ZephyrBoard",
    "zephyr-board",
    "\n=> work\n",
    "  => `work` finished",
    "'=> Work.",
)
PLAIN = (
    "lamp",
    "coffee",
    "morning",
    "garden",
    "optimum",
    "labs",
    "work",
    "zephyr",
    "=> home",
    "kettle",
    "tea",
)
TERMS = ("zephyr-board",)
TYPES = ("user", "preference", "project", "device", "reference")
HEADER = re.compile(r"^[ \t'\"`]*=>[ \t'\"`]*work\b", re.IGNORECASE | re.MULTILINE)


def has_signal(*texts):
    """An independent oracle for the documented work signals."""
    for text in texts:
        flat = " ".join(re.sub(r"[-_\s]+", " ", text.lower()).split())
        if HEADER.search(text) or any(
            t in flat for t in ("optimuslabs", "optimus labs", "zephyr board")
        ):
            return True
    return False


def gen_text(rng):
    words = [rng.choice(PLAIN) for _ in range(rng.randrange(1, 4))]
    if rng.random() < 0.35:
        words.insert(rng.randrange(len(words) + 1), rng.choice(SIGNALS))
    return " ".join(words)


def gen_scope_ops(rng):
    ops = []
    for n in range(rng.randrange(3, 20)):
        kind = rng.choice(
            ("remember", "remember", "update", "supersede", "forget", "episode")
        )
        ops.append(
            (
                kind,
                rng.choice(TYPES),
                f"{rng.choice(PLAIN)} {rng.choice(('a', 'b', 'c'))}{n % 3}",
                gen_text(rng),
                gen_text(rng),
                rng.choice(SCOPES),
                rng.randrange(1, 8),
            )
        )
    return ops


def apply_scope_op(memory, op):
    kind, type_, name, description, body, scope, pick = op
    facts = memory.store.list_facts(False, SCOPES)
    target = facts[pick % len(facts)] if facts else None
    try:
        if kind == "remember":
            memory.remember(type_, name, description, body, "test", scope)
        elif kind == "episode":
            memory.log_episode("voice", description, body, None, scope == "work")
        elif target is None:
            return
        elif kind == "update":
            memory.update(target.id, description=description, body=body)
        elif kind == "supersede":
            memory.supersede(target.id, type_, name, description, body, "test")
        else:
            memory.forget(target.id)
    except (ValidationError, SensitiveText) as err:
        return type(err).__name__  # a refused write: nothing changed
    return None


def check_scope_invariants(memory):
    every = memory.store.list_facts(True, SCOPES)
    for fact in every:
        text = (fact.name, fact.description, fact.body)
        assert fact.scope == "work" or not has_signal(*text), f"personal fact {fact.id}"
    personal = {f.id for f in every if f.scope == "personal"}
    queries = ("lamp coffee", "work labs", "zephyr board", "optimuslabs", "tea kettle")
    for query in queries:
        got = {f.id for f in memory.recall(query, k=50)}
        assert got <= personal, f"recall leaked {got - personal}"
        assert all(f.scope == "work" for f in memory.recall(query, k=50, scope="work"))
        for episode in memory.search_episodes(query, k=50):
            assert episode.scope == "personal", "episode search leaked"
    profile = memory.profile()
    assert all(
        f"[{f.type}] {f.name}:" not in profile
        for f in every
        if f.scope == "work" and f.active
    )
    listed = set(re.findall(r"^id (\d+),", export_markdown(memory, True), re.MULTILINE))
    assert listed == {str(i) for i in personal}, "export mixed scopes"
    for episode in memory.recent(500):
        assert episode.scope == "personal"
        assert not has_signal(episode.origin, episode.said, episode.reply), (
            "episode leaked"
        )
    for episode in memory.store.recent_episodes(500, SCOPES):
        shown = (episode.origin, episode.said, episode.reply)
        assert episode.scope == "work" or not has_signal(*shown)


def check_scope_machine(ops):
    semantic = FakeSemantic()
    with memory_in_temp(semantic, terms=list(TERMS)) as (memory, clock):
        for op in ops:
            clock.seconds += 1
            apply_scope_op(memory, op)
            ids = [f.id for f in memory.store.list_facts(True, SCOPES)]
            semantic.hits = semantic.work_hits = [(i, 0.9) for i in ids]
            check_scope_invariants(memory)
        last = {}
        for fact_id, scope in semantic.scoped:
            last[fact_id] = scope
        for fact in memory.store.list_facts(False, SCOPES):
            assert last.get(fact.id) == fact.scope, (
                f"fact {fact.id} indexed in {last.get(fact.id)}"
            )


class WorkScopeTest(unittest.TestCase):
    def test_work_text_is_forced_into_work_and_no_personal_reader_returns_it(self):
        """For every write sequence: signals force the work scope; personal readers stay clean."""
        forall(gen_scope_ops, check_scope_machine, cases=60)


# --- 4b9b5ad: the semantic index keeps the two scopes in two projects -------------------

PROJECT_OF = {"personal": "iris", "work": "iris-work"}
PATHS = (
    "iris/facts/{n}.md",
    "iris-work/facts/{n}.md",
    "other/facts/{n}.md",
    "iris/notes/{n}.md",
    "iris/facts/x.md",
    "junk",
)


def gen_semantic(rng):
    chunks = [
        {
            "file_path": rng.choice(PATHS).format(n=rng.randrange(1, 30)),
            "score": round(rng.random(), 3),
        }
        for _ in range(rng.randrange(0, 8))
    ]
    return (
        rng.choice(SCOPES),
        rng.randrange(1, 40),
        chunks,
        rng.randrange(1, 100),
        rng.choice(("lamp colour", "kettle")),
    )


def check_semantic(case):
    scope, k, chunks, fact_id, query = case
    sent = []

    def fake(method, url, payload=None, headers=None, timeout=5.0):
        sent.append((method, url.rsplit("/", 2)[-2:], payload))
        return {"chunks": chunks}

    project = PROJECT_OF[scope]
    with tempfile.TemporaryDirectory() as tmp:
        store = Store(Path(tmp) / "m.db")
        try:
            fact = store.add_fact("device", "lamp", "the lamp", "warm", "test", scope)
        finally:
            store.close()
    client = Semantic("http://example.invalid")
    with mock.patch.object(semantic_module, "request_json", fake):
        found = client.search(query, k, scope)
        stored = client.upsert(fact)
        deleted = client.delete(fact_id, scope)
    wanted = [
        (int(c["file_path"].split("/")[2][:-3]), c["score"])
        for c in chunks
        if c["file_path"].startswith(project + "/facts/")
        and c["file_path"].split("/")[2][:-3].isdigit()
    ]
    assert found == wanted, (
        f"search for {scope} returned another scope's facts: {found} vs {wanted}"
    )
    assert stored and deleted
    (search, store_call, delete_call) = sent
    assert search[2]["project"] == project and 1 <= search[2]["top_k"] <= 20
    assert (
        store_call[2]["project"] == project
        and store_call[2]["file_path"] == f"{project}/facts/{fact.id}.md"
    )
    assert (
        delete_call[2]["project"] == project
        and delete_call[2]["file_path"] == f"{project}/facts/{fact_id}.md"
    )
    assert scope in store_call[2]["tags"]


class SemanticScopeTest(unittest.TestCase):
    def test_each_scope_has_its_own_project_and_a_search_never_returns_the_other_scope(
        self,
    ):
        """For every scope, reply mix and ids: requests name the scope's project, hits are filtered."""
        forall(gen_semantic, check_semantic, cases=200)


if __name__ == "__main__":
    unittest.main()
