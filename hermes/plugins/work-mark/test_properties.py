"""Properties of the work-mark plugin: which tool calls mark a session as work.

Run: python3 -I hermes/plugins/work-mark/test_properties.py (prop.py explains the seed).
A throwaway IRIS_DATA_DIR per case; nothing outside it is read or written.
"""

import contextlib
import importlib.util
import json
import os
import pathlib
import re
import sys
import tempfile
import unittest
from unittest import mock

HERE = pathlib.Path(__file__).resolve().parent
sys.path[:0] = [str(HERE)]
from prop import forall

spec = importlib.util.spec_from_file_location("work_mark", HERE / "__init__.py")
w = importlib.util.module_from_spec(spec)
spec.loader.exec_module(w)

WORK_ID = "11111111-aaaa-4bbb-8ccc-222222222222"
LEARNED_ID = "55555555-eeee-4fff-8aaa-666666666666"
OTHER_ID = "33333333-dddd-4eee-8fff-444444444444"
DIGEST = {
    "environments": [
        {"label": "deskbox", "work": False},
        {"label": "acmecorp", "work": True, "environmentId": WORK_ID},
        {"label": "Field Office", "work": True},
        {"label": "devbox", "work": False, "environmentId": OTHER_ID},
    ]
}


@contextlib.contextmanager
def data_dir(learned=()):
    with tempfile.TemporaryDirectory() as tmp:
        root = pathlib.Path(tmp)
        (root / "context").mkdir()
        (root / "context" / "t3-digest.json").write_text(json.dumps(DIGEST))
        if learned:
            (root / "work-environments.json").write_text(
                json.dumps({"ids": list(learned)})
            )
        site = root / "site-work-terms"  # the owner's always-work labels (made up)
        site.write_text("# site\nacmecorp\n")
        env = {"IRIS_DATA_DIR": tmp, "IRIS_SITE_WORK_TERMS": str(site)}
        with mock.patch.dict(os.environ, env):
            yield root


# --- a work call marks the session, nothing else does -----------------------------------

TOOLS = (
    "terminal",
    "execute_code",
    "process_manage",
    "mcp_t3code_t3_thread_list",
    "web_search",
    "a2a_call",
)
IDS = (WORK_ID, LEARNED_ID, OTHER_ID, "plain-id")
COMMANDS = (
    "iris-mail list --account work",
    "iris-mail list --account=all",
    "iris-mail list --account 'work'",
    "iris-mail list --account personal",
    "iris-mail list --account workspace",
    "iris-mail list --account all-mail",
    "echo iris-mail --account work",
    "xiris-mail list --account work",
    "ls /srv",
    "iris-mail\nlist --account work",
)
LABELS = (
    "acmecorp",
    "AcmeCorp",
    "field office",
    "FIELD_OFFICE",
    "Field-Office",
    "deskbox",
    "devbox",
)
KEYS = (
    "environmentId",
    "targetEnvironment",
    "environment",
    "label",
    "message",
    "command",
    "name",
)


def gen_value(rng, depth=0):
    kind = rng.choice(("id", "label", "command", "text", "list", "dict", "num"))
    if depth >= 2 and kind in ("list", "dict"):
        kind = "text"
    if kind == "id":
        return (
            rng.choice(IDS)
            if rng.random() < 0.6
            else f"see env {rng.choice(IDS)} please"
        )
    if kind == "label":
        return rng.choice(LABELS)
    if kind == "command":
        return rng.choice(COMMANDS)
    if kind == "list":
        size = rng.randrange(3)
        return [gen_value(rng, depth + 1) for _ in range(size)]  # nosafe: SAFE105
    if kind == "dict":
        return {
            rng.choice(KEYS): gen_value(rng, depth + 1)  # nosafe: SAFE105
            for _ in range(rng.randrange(1, 3))
        }
    return rng.choice(("hello", 7, None, True)) if kind == "num" else "plain text"


def gen_call(rng):
    args = {rng.choice(KEYS): gen_value(rng) for _ in range(rng.randrange(0, 4))}
    session = rng.choice(
        (
            "sess-1",
            "../escape",
            ".hidden",
            "a/b",
            "é中",
            "",
            "x" * 300,
            7,
            b"bytes",
            None,
        )
    )
    if rng.random() < 0.1:
        args = rng.choice(("text", ["a", WORK_ID], None, 3))
    return rng.choice(TOOLS), args, session, rng.random() < 0.5


def strings(value, key=""):
    """Every (key, string) in `value`, by plain recursion."""
    if isinstance(value, str):
        yield key, value
    elif isinstance(value, dict):
        for k, v in value.items():
            yield from strings(v, str(k))  # nosafe: SAFE105
    elif isinstance(value, list):
        for v in value:
            yield from strings(v, "")  # nosafe: SAFE105


def oracle(tool, args, learned):
    ids = {WORK_ID} | ({LEARNED_ID} if learned else set())
    labels = {"acmecorp", "field office"}
    mail = re.compile(
        r"(?<![\w.-])iris-mail(?![\w-])[^\n]*?--account(?:=|\s+)[\"']?(?:work|all)(?![\w-])",
        re.IGNORECASE,
    )
    pairs = list(strings(args))
    for key, text in pairs:
        if any(i in text for i in ids):
            return True
        if (
            "environment" in key.lower()
            and " ".join(text.lower().replace("-", " ").replace("_", " ").split())
            in labels
        ):
            return True
    return tool in w.SHELL_TOOLS and any(mail.search(text) for _key, text in pairs)


def check_marking(case):
    tool, args, session, learned = case
    with data_dir([LEARNED_ID] if learned else []) as root:
        before = {p for p in root.rglob("*")}
        result = w._pre_tool_call(tool_name=tool, args=args, session_id=session)
        assert result is None, "the hook must only observe"
        created = {p for p in root.rglob("*")} - before
        marked = [p for p in created if p.is_file()]
        expected = isinstance(session, str) and session and oracle(tool, args, learned)
        assert bool(marked) == bool(expected), (tool, args, marked)
        for path in created:
            assert root / "work-runs" in (path, *path.parents), (
                f"{path} is outside work-runs"
            )
        assert all("/" not in p.name and not p.name.startswith(".") for p in marked)


class MarkingTest(unittest.TestCase):
    def test_a_session_is_marked_iff_a_call_names_a_work_environment_or_work_mail(self):
        """For every tool and nested arguments: the marker exists iff the oracle says work."""
        forall(gen_call, check_marking, cases=500)


# --- the work environments are learned from t3_environment_links, never forgotten --------

LINKS = (
    ("acmecorp", WORK_ID),
    ("FIELD_OFFICE", "77777777-aaaa-4bbb-8ccc-888888888888"),
    ("Field Office", LEARNED_ID),
    ("deskbox", OTHER_ID),
    ("devbox", "99999999-aaaa-4bbb-8ccc-000000000000"),
)


def gen_links(rng):
    links = [rng.choice(LINKS) for _ in range(rng.randrange(0, 4))]
    wrap = rng.choice(("list", "dict", "string", "nested-string", "noise"))
    return links, wrap, rng.random() < 0.5


def wrapped(links, wrap):
    objects = [
        {"label": a, "environmentId": b, "status": "reachable"} for a, b in links
    ]
    if wrap == "list":
        return objects
    if wrap == "dict":
        return {"environments": objects, "count": len(objects)}
    if wrap == "string":
        return json.dumps(objects)
    if wrap == "nested-string":
        return {"result": json.dumps({"environments": objects})}
    return ["not json", {"label": "x"}, {"environmentId": "y"}, *objects]


def check_learning(case):
    links, wrap, prior = case
    with data_dir([OTHER_ID] if prior else []) as root:
        result = wrapped(links, wrap)
        labels = {"acmecorp", "field office"}
        norm = lambda text: " ".join(
            text.lower().replace("-", " ").replace("_", " ").split()
        )
        found = {b for a, b in links if norm(a) in labels}
        known = {OTHER_ID} if prior else set()
        changed = w.learn_environments(result)
        file = root / "work-environments.json"
        got = set(json.loads(file.read_text())["ids"]) if file.exists() else set()
        assert got == known | found, (got, known, found)
        assert changed == bool(found - known)
        assert w.learn_environments(result) is False, "a second pass changed the file"
        assert "label" not in (file.read_text() if file.exists() else "")


class LearningTest(unittest.TestCase):
    def test_work_environment_ids_are_learned_from_links_and_never_forgotten(self):
        """For every links result shape: ids of work labels are kept, the rest ignored."""
        forall(gen_links, check_learning, cases=300)


if __name__ == "__main__":
    unittest.main()
