"""Offline A/B check of the router on replayed voice sessions. Never touches a device.

    python3 services/iris-brain/eval_route.py SESSIONS EXPECT.jsonl [--models local,anthropic]
                                              [--intents PATH | --no-intents] [--json]

SESSIONS is a folder of spool sessions (the listener's `<ms>.json`: "text", "origin", "wake",
"busy", see docs/voice-loop.md "The spool directory"; a `.wav` next to one is not read) or one
such file. EXPECT.jsonl has one JSON object per line:

    {"session": "1764180000123", "expect_skill": "lamp"}    the session file's name or stem
    {"text": "pause the music", "origin": "wake", "expect_skill": "music"}   or inline
    {"session": "1764180000456", "expect_skill": "none"}    must not run any skill

`expect_skill` is a skill or tier 0 intent name, or `none`: the request belongs to the agent
or is not hers. Each session is routed with `route` (the models of `--models`, default the
settings' `IRIS_BRAIN_MODELS`, so run it once per model to compare them). Skills run against a
runner that only records the command line they would have run: no lamp, player, mail or
calendar is reached, no event is created, nothing is sent. A model call is a real network call
to the configured model endpoint (the model queue, Anthropic with its key file); with
`--models` naming a model that is not configured nothing is called and every line is tier 2.

The report has one line per session (tier, skill, the argv a skill would have run) and ends
with the counts. A FALSE ACTION is a line that expects `none` for which a skill or a tier 0
command was chosen; the exit status is 1 when there is any, 2 for unusable input, else 0.
"""

import argparse
import importlib.util
import json
import os
import pathlib
import subprocess
import sys
import tempfile

HERE = pathlib.Path(__file__).resolve().parent
RELAY_INTENTS = HERE.parent / "iris-voice-relay" / "iris_intents.py"


def load_brain(root=HERE):
    """The iris_brain package loaded by path, as the relay does (a copy loaded before is
    forgotten, so its submodules are read again)."""
    for loaded in [
        k for k in sys.modules if k == "iris_brain" or k.startswith("iris_brain.")
    ]:
        del sys.modules[loaded]
    spec = importlib.util.spec_from_file_location(
        "iris_brain", root / "__init__.py", submodule_search_locations=[str(root)]
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules["iris_brain"] = mod
    spec.loader.exec_module(mod)
    return mod


def load_intents(path):
    """The relay's iris_intents module from `path`, or None when there is no such file."""
    path = pathlib.Path(path)
    if not path.is_file():
        return None
    spec = importlib.util.spec_from_file_location("iris_intents", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Recorder:
    """Stands in for subprocess.run: records the argv and says it worked. Nothing runs."""

    def __init__(self):
        self.cmds = []

    def __call__(self, cmd, **kwargs):
        self.cmds.append([str(part) for part in cmd])
        return subprocess.CompletedProcess(cmd, 0, "ok", "")


class Replay:
    """One replayed request: the fields of a spool json the router looks at."""

    def __init__(self, name, text, origin="wake", weak=False, busy=0):
        self.name, self.text, self.origin, self.weak, self.busy = (
            name,
            text,
            origin,
            weak,
            busy,
        )


def read_session(path):
    """The Replay in the spool json `path`; ValueError when it holds no text."""
    data = json.loads(pathlib.Path(path).read_text(encoding="utf-8"))
    text = data.get("text") if isinstance(data, dict) else None
    if not isinstance(text, str) or not text.strip():
        raise ValueError(f"{path}: no text")
    busy = data.get("busy")
    return Replay(
        pathlib.Path(path).stem,
        text.strip(),
        data.get("origin") if isinstance(data.get("origin"), str) else "wake",
        data.get("wake") == "weak",
        busy if isinstance(busy, int) and not isinstance(busy, bool) else 0,
    )


def read_sessions(where):
    """{stem: Replay} for a spool file or every `*.json` in a folder (an `announce` or a
    file with no text is left out)."""
    where = pathlib.Path(where)
    files = [where] if where.is_file() else sorted(where.glob("*.json"))
    found = {}
    for path in files:
        try:
            found[path.stem] = read_session(path)
        except (ValueError, OSError):
            sys.stderr.write(f"eval_route: skipped {path.name} (no usable text)\n")
    return found


def read_expectations(path):
    """A list of (key, expectation dict) from the JSONL file; ValueError names a bad line."""
    rows = []
    for number, line in enumerate(
        pathlib.Path(path).read_text(encoding="utf-8").splitlines(), 1
    ):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        try:
            row = json.loads(line)
        except ValueError:
            raise ValueError(f"{path}:{number}: not JSON") from None
        want = row.get("expect_skill") if isinstance(row, dict) else None
        if (
            not isinstance(want, str)
            or not want
            or not ("session" in row or "text" in row)
        ):
            raise ValueError(f"{path}:{number}: needs expect_skill and session or text")
        rows.append((number, row))
    return rows


def session_for(row, sessions, number):
    """The Replay an expectation row is about."""
    if "session" in row:
        key = pathlib.Path(str(row["session"])).stem
        if key not in sessions:
            raise ValueError(f"line {number}: no session {row['session']}")
        return sessions[key]
    return Replay(
        f"line{number}",
        str(row["text"]),
        row.get("origin", "wake"),
        row.get("wake") == "weak",
        int(row.get("busy", 0)),
    )


def route_one(brain, router, session, intents, now=None):
    """(Routed, recorded argv) for one session. The skills run against a Recorder."""
    recorder = Recorder()
    home = pathlib.Path(tempfile.mkdtemp(prefix="iris-eval-"))
    seams = {"now": now} if now else {}
    ctx = brain.Context(
        session.text,
        session.origin,
        None,
        runner=recorder,
        env={"HOME": str(home), "IRIS_DATA_DIR": str(home)},
        home=home,
        weak=session.weak,
        busy=session.busy,
        **seams,
    )
    routed = brain.route(
        session.text,
        session.origin,
        None,
        (),
        ctx=ctx,
        intents=intents,
        router=router,
    )
    return routed, recorder.cmds


def chosen(routed):
    """The skill or intent name a Routed picked, or "none" (agent or ignore)."""
    return routed.skill if routed.kind in ("skill", "intent") else "none"


def evaluate(brain, router, sessions, rows, intents=None):
    """One result dict per expectation row, in order. `verdict` is "ok", "MISS" (a skill was
    expected and another thing happened) or "FALSE ACTION" (nothing was expected and a skill
    or a command was chosen)."""
    results = []
    for number, row in rows:
        session = session_for(row, sessions, number)
        routed, cmds = route_one(brain, router, session, intents)
        got, want = chosen(routed), row["expect_skill"]
        if want == "none":
            verdict = "ok" if got == "none" else "FALSE ACTION"
        else:
            verdict = "ok" if got == want else "MISS"
        results.append(
            {
                "line": number,
                "session": session.name,
                "tier": routed.tier,
                "kind": routed.kind,
                "skill": got,
                "expect": want,
                "reason": routed.reason,
                "model": routed.model,
                "argv": cmds,
                "confirm": bool(routed.result and routed.result.confirm),
                "verdict": verdict,
            }
        )
    return results


def format_line(r):
    """One report line. It carries no transcript: the session name says which."""
    detail = r["reason"] or " ".join(" ".join(c) for c in r["argv"])
    if r["confirm"]:
        detail = "asks first"
    return (
        f"{r['verdict']:12} {r['session']:>16} tier={r['tier']} skill={r['skill']}"
        f" expect={r['expect']} model={r['model']}" + (f" ({detail})" if detail else "")
    )


def summary(results):
    """The counts line."""
    count = {
        v: sum(1 for r in results if r["verdict"] == v)
        for v in ("ok", "MISS", "FALSE ACTION")
    }
    tiers = {t: sum(1 for r in results if r["tier"] == t) for t in (0, 1, 2)}
    return (
        f"{len(results)} sessions: ok={count['ok']} MISS={count['MISS']} "
        f"FALSE ACTIONS={count['FALSE ACTION']}; tier0={tiers[0]} tier1={tiers[1]} tier2={tiers[2]}"
    )


def build_router(brain, models=None, env=None):
    """The router the relay would build, from the settings in `env`, with `models` (a comma
    list of "local" and "anthropic") overriding IRIS_BRAIN_MODELS. No memory: offline."""
    env = dict(os.environ if env is None else env)
    if models:
        env["IRIS_BRAIN_MODELS"] = models
    settings = brain.models.Settings(env)
    return brain.router.Router(
        brain.skills.load(),
        brain.models.build_clients(settings),
        budget_s=settings.budget_s,
        break_s=settings.break_s,
    )


class Parser(argparse.ArgumentParser):
    """An argument parser that raises ValueError instead of exiting, so main can say 2."""

    def error(self, message):
        raise ValueError(message)


def parse(argv):
    """(sessions, expect, models, intents path or None, as_json) from the command line."""
    parser = Parser(prog="eval_route.py", add_help=False)
    parser.add_argument("sessions")
    parser.add_argument("expect")
    parser.add_argument("--models")
    parser.add_argument("--intents", default=str(RELAY_INTENTS))
    parser.add_argument("--no-intents", action="store_true")
    parser.add_argument("--json", action="store_true")
    got = parser.parse_args(list(argv))
    intents = None if got.no_intents else got.intents
    return got.sessions, got.expect, got.models, intents, got.json


def main(argv=None, router=None, brain=None):
    """Run the tool; `router` (built from `brain`) and `brain` replace what is loaded and
    built from the settings (tests)."""
    try:
        sessions_at, expect_at, models, intents_at, as_json = parse(
            sys.argv[1:] if argv is None else argv
        )
        sessions = read_sessions(sessions_at)
        rows = read_expectations(expect_at)
        brain = brain or load_brain()
        intents = load_intents(intents_at) if intents_at else None
        results = evaluate(
            brain, router or build_router(brain, models), sessions, rows, intents
        )
    except (ValueError, OSError) as e:
        sys.stderr.write(f"eval_route: {e}\n")
        return 2
    if as_json:
        sys.stdout.write(json.dumps(results, indent=1) + "\n")
    else:
        lines = [format_line(r) for r in results] + [summary(results)]
        sys.stdout.write("\n".join(lines) + "\n")
    return 1 if any(r["verdict"] == "FALSE ACTION" for r in results) else 0


if __name__ == "__main__":
    sys.exit(main())
