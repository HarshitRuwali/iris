#!/usr/bin/env python3
"""Run: python3 -I tests/claude-runs-relay-contract-test.py (from the repo root; needs PyYAML).

The contract between the voice relay and iris-claude-runs, driven by the relay's own client
code: the body Relay.request_body builds goes through Relay.post_run (POST /v1/runs), the
events are read by read_events (GET /v1/runs/<id>/events), a RunWatcher follows the run to
its status (GET /v1/runs/<id>), HeldRun.send_stop posts the stop and Relay.answer_approval
posts the approval. The server is real, on a free loopback port; the SDK under it is the
fake of services/iris-claude-runs/tests, the sudo gate is the real plugin from hermes/plugins
(and the work-mark plugin too when the checkout has it). Nothing reaches the network, the
desk speaker or the live state directory (the relay's speaker guard is installed first).

It also checks the one-setting switch: IRIS_AGENT picks the URL and key file of the backend.
"""

import asyncio
import importlib.util
import os
import pathlib
import queue
import sys
import tempfile
import threading
import time

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "services/iris-voice-relay/tests"))
sys.path.insert(0, str(ROOT / "services/iris-claude-runs/tests"))
from speaker_guard import guard_speaker

guard_speaker()  # before the relay loads: no test may reach the desk speaker

import fake_sdk as fake
from harness import TOKEN, Rig, check
from iris_claude_runs import policy


def load_relay(name="iris_voice_relay"):
    spec = importlib.util.spec_from_file_location(
        name, ROOT / "services/iris-voice-relay/iris_voice_relay.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.log = lambda msg: None
    return module


relay = load_relay()


def real_rig(**kw):
    """A rig with the real sudo gate plugin and the deny globs of the config template."""
    gate = policy.load_plugin(
        ROOT / "hermes/plugins/sudo-approval-gate/__init__.py", "sudo-approval-gate"
    )
    check(gate is not None, "the real sudo-approval-gate plugin loads without Hermes")
    globs = policy.deny_globs(ROOT / "hermes/config/approvals.yaml")
    rig = Rig(sudo_gate=gate, globs=globs, **kw)
    relay.API = rig.url
    relay.api_key = lambda: TOKEN
    return rig


class FakeRelay:
    """What a RunWatcher in test mode asks of its relay: a runs table and the registry of the
    requests in flight (the relay's own Requests, which a run with no request leaves empty)."""

    def __init__(self):
        self.runs = {}
        self.requests = relay.Requests()


def follow(rid, session="iris-voice-1"):
    """What the relay does for a run: a RunWatcher reads the events and the status."""
    watcher = relay.RunWatcher(FakeRelay(), rid, session, True, 0)
    threading.Thread(
        target=relay.read_events, args=(rid, watcher.events), daemon=True
    ).start()
    return watcher


def wait_for_event(seen, name, tries=100):
    """The first event called `name` that arrives in the queue, None after `tries` waits."""
    for _ in range(tries):
        try:
            ev = seen.get(timeout=0.1)
        except queue.Empty:
            ev = {}
        if ev.get("event") == name:
            return ev
    return None


def body_for(text="what is the time", session=None):
    """The /v1/runs body of a new request, built by the relay itself."""
    return relay.Relay().request_body(text, session, False)


def test_start_events_status():
    rig = real_rig()
    body = body_for("hello there")
    rid, model, session = relay.Relay().post_run(body)
    check(
        rid.startswith("run_") and model is None and session == body["session_id"],
        "post_run: run id, no model override, the session of the body",
    )
    seen = queue.Queue()
    relay.read_events(rid, seen)
    events = []
    while not seen.empty():
        events.append(seen.get())
    got = [e["event"] for e in events]
    check(
        got[-2:] == ["run.completed", "relay.stream_closed"],
        f"read_events ends with run.completed then relay.stream_closed: {got}",
    )
    check(
        all(
            e["event"] in relay.QUIET_EVENTS
            or e["event"] in relay.END_EVENTS
            or e["event"]
            in (
                "tool.started",
                "tool.completed",
                "approval.request",
                "approval.responded",
            )
            for e in events
        ),
        "every event is one the relay knows",
    )
    deltas = [
        e.get("delta", e.get("text")) for e in events if e["event"] == "message.delta"
    ]
    check(
        "".join(deltas) == "Hello there.",
        "the relay reads the reply text from message.delta 'delta'",
    )
    watcher = follow(rid)
    reply = watcher.wait_for_reply()
    check(
        reply == "Hello there." and watcher.failed is False,
        "RunWatcher.wait_for_reply returns the run's output",
    )
    prompt = fake.STATE.clients[0].prompt
    check(
        "<instructions>" in prompt and "<request>\nhello there\n</request>" in prompt,
        "the relay's instructions reach Claude with the words",
    )
    check(
        fake.STATE.clients[0].options.effort == "low",
        "the default voice reasoning effort is low",
    )
    rig.close()


def test_history_and_session():
    rig = real_rig()
    r = relay.Relay()
    r.history = [(time.time(), "what is two plus two", "Four.")]
    body = r.request_body("and three plus three", None, False)
    check(
        body["conversation_history"]
        == [
            {"role": "user", "content": "what is two plus two"},
            {"role": "assistant", "content": "Four."},
        ],
        "the body carries conversation_history",
    )
    rid, _, session = r.post_run(body)
    follow(rid).wait_for_reply()
    check(
        "user: what is two plus two" in fake.STATE.clients[0].prompt,
        "the history is in Claude's prompt",
    )
    answer = r.request_body("yes", session, False)
    check(
        answer["session_id"] == session and "conversation_history" not in answer,
        "an answer goes back into the same session without history",
    )
    rid2, _, _ = r.post_run(answer)
    follow(rid2, session).wait_for_reply()
    check(
        fake.STATE.clients[1].options.resume == fake.STATE.clients[0].session_id,
        "the answer resumes the Claude session of the question",
    )
    lookup = r.request_body("news", None, False, model="claude-haiku-5-5")
    rid3, model, _ = r.post_run(lookup)
    follow(rid3).wait_for_reply()
    check(
        model == "claude-haiku-5-5"
        and fake.STATE.clients[2].model == "claude-haiku-5-5",
        "a lookup's model override and provider field are accepted",
    )
    rig.close()


def test_tool_events_and_progress_kinds():
    rig = real_rig()

    async def script(client, prompt):
        yield fake.AssistantMessage(
            [fake.ToolUseBlock("c1", "WebSearch", {"query": "weather in pune"})]
        )
        _, text = await client.call_tool("WebSearch", {"query": "weather in pune"})
        yield fake.UserMessage([fake.ToolResultBlock("c1", text)])
        yield fake.message_start()
        yield fake.text_delta("Sunny.")
        yield fake.AssistantMessage([fake.TextBlock("Sunny.")])
        yield client.result("Sunny.")

    fake.STATE.script = script
    rid, _, _ = relay.Relay().post_run(body_for("weather"))
    seen = queue.Queue()
    relay.read_events(rid, seen)
    events = list(seen.queue)
    started = next(e for e in events if e["event"] == "tool.started")
    kind = relay.progress_kind(started.get("tool"), started.get("preview"))
    check(
        kind == "web",
        f"the relay classifies a Claude web search by its tool.started as '{kind}'",
    )
    check(
        any(
            e["event"] == "tool.completed" and e["tool"] == started["tool"]
            for e in events
        ),
        "tool.completed names the same tool (the relay cancels the pending clip by it)",
    )
    rig.close()


def test_stop():
    rig = real_rig()
    release = threading.Event()

    async def script(client, prompt):
        yield fake.message_start()
        while not client.interrupted.is_set() and not release.is_set():
            await asyncio.sleep(0.02)
        yield client.result(
            "",
            is_error=True,
            subtype="error_during_execution",
            terminal_reason="aborted_streaming",
        )

    fake.STATE.script = script
    held = relay.HeldRun()
    held.launch(relay.Relay(), body_for("a long one"))
    check(held.rid is not None, "HeldRun.launch starts the run through post_run")
    rig.wait_status(held.rid, {"running"})
    check(held.stop() is True, "HeldRun.stop returns True when there was a run to stop")
    final = rig.wait_status(held.rid, {"cancelled"})
    check(final["status"] == "cancelled", "the run the relay stopped ends cancelled")
    watcher = follow(held.rid)
    reply = watcher.wait_for_reply()
    check(
        reply == "The run ended as cancelled.",
        f"the relay reads a stopped run as: {reply}",
    )
    release.set()
    rig.close()


def test_approval_through_relay_code():
    """The relay's side of an approval, against the server in its test-only "ask" mode (the
    service itself refuses elevation, see test_real_gate_refuses_elevation)."""
    rig = real_rig(elevation="ask")

    async def script(client, prompt):
        yield fake.AssistantMessage(
            [fake.ToolUseBlock("c1", "Bash", {"command": "sudo systemctl status ssh"})]
        )
        executed, text = await client.call_tool(
            "Bash", {"command": "sudo systemctl status ssh"}
        )
        yield fake.UserMessage(
            [fake.ToolResultBlock("c1", text, is_error=not executed)]
        )
        yield fake.AssistantMessage([fake.TextBlock("Done.")])
        yield client.result("Done.")

    fake.STATE.script = script
    rid, _, _ = relay.Relay().post_run(body_for("check ssh"))
    seen = queue.Queue()
    reader = threading.Thread(target=relay.read_events, args=(rid, seen), daemon=True)
    reader.start()
    request = wait_for_event(seen, "approval.request")
    check(
        request is not None and (request.get("description") or request.get("command")),
        "the relay's approval.request has a description it can speak",
    )
    relay.Relay.answer_approval(None, rid, "once")
    reader.join(timeout=10)
    check(
        len(fake.STATE.executed) == 1,
        "the relay's yes (choice once) lets the command run",
    )
    rig.close()
    rig = real_rig(elevation="ask")
    fake.STATE.script = script
    rid, _, _ = relay.Relay().post_run(body_for("check ssh"))
    rig.wait_status(rid, {"waiting_for_approval"})
    relay.Relay.answer_approval(None, rid, "deny")
    rig.wait_status(rid, {"completed"})
    check(
        fake.STATE.executed == [],
        "the relay's no (choice deny) keeps the command from running",
    )
    rig.close()


def test_real_gate_blocks_and_work_mark():
    rig = real_rig()
    for command in ("sudo wipefs -a /dev/sda", "sudo bash"):
        fake.STATE.script = None

        async def script(client, prompt, command=command):
            executed, _ = await client.call_tool("Bash", {"command": command})
            yield client.result("done" if not executed else "RAN")

        fake.STATE.script = script
        rid, _, _ = relay.Relay().post_run(body_for("wipe it"))
        reply = follow(rid).wait_for_reply()
        check(
            reply == "done" and fake.STATE.executed == [],
            f"a command on the deny list never runs and never asks: {command}",
        )
    rig.close()


def test_real_gate_refuses_elevation():
    """As the service runs (NoNewPrivileges), any elevating command is refused without
    asking, whatever the plugin would have asked."""
    rig = real_rig()
    for command in ("sudo systemctl status ssh", "su -c id", "doas ls", "pkexec ls"):

        async def script(client, prompt, command=command):
            executed, _ = await client.call_tool("Bash", {"command": command})
            yield client.result("RAN" if executed else "refused")

        fake.STATE.script = script
        rid, _, _ = relay.Relay().post_run(body_for("elevate"))
        reply = follow(rid).wait_for_reply()
        status = rig.call("GET", f"/v1/runs/{rid}")[1]["status"]
        check(
            reply == "refused" and fake.STATE.executed == [] and status == "completed",
            f"elevation is refused, never asked about: {command}",
        )
    rig.close()


def test_real_work_mark_plugin():
    """With the work-mark plugin in the checkout (the work room's change), the relay's
    session gets the marker file the relay reads; without it the test says so and passes."""
    plugin_file = ROOT / "hermes/plugins/work-mark/__init__.py"
    if not plugin_file.is_file():
        print(
            "skip the real work-mark plugin: not in this checkout (test_runs.py has a stand-in)"
        )
        return
    data = pathlib.Path(tempfile.mkdtemp(prefix="iris-work-mark-test-"))
    os.environ["IRIS_DATA_DIR"] = str(data)
    plugin = policy.load_plugin(plugin_file, "work-mark")
    rig = real_rig(work_mark=plugin)

    async def script(client, prompt):
        await client.call_tool("Bash", {"command": "iris-mail --account work today"})
        yield client.result("done")

    fake.STATE.script = script
    rid, _, _ = relay.Relay().post_run(body_for("work mail", "iris-voice-work"))
    follow(rid, "iris-voice-work").wait_for_reply()
    check(
        (data / "work-runs" / "iris-voice-work").exists(),
        "work mail marks the relay's session",
    )
    rig.close()


def test_one_setting_switch():
    saved = {
        k: os.environ.pop(k, None)
        for k in ("HERMES_API", "HERMES_ENV_FILE", "IRIS_AGENT")
    }
    try:
        hermes = load_relay("relay_default")
        os.environ["IRIS_AGENT"] = "claude"
        claude = load_relay("relay_claude")
        os.environ["IRIS_AGENT"] = "nonsense"
        other = load_relay("relay_other")
        os.environ["IRIS_AGENT"] = "claude"
        os.environ["HERMES_API"] = "http://127.0.0.1:1"
        overridden = load_relay("relay_override")
    finally:
        for key in ("HERMES_API", "HERMES_ENV_FILE", "IRIS_AGENT"):
            os.environ.pop(key, None)
        os.environ.update({k: v for k, v in saved.items() if v is not None})
    check(
        hermes.API == "http://127.0.0.1:8642" and hermes.ENV_FILE.name == ".env",
        "unset, the relay uses Hermes's URL and key file",
    )
    check(
        claude.API == "http://127.0.0.1:8644"
        and claude.ENV_FILE.name == "claude-runs.env",
        "IRIS_AGENT=claude is the whole switch: URL and key file",
    )
    check(other.API == hermes.API, "an unknown IRIS_AGENT is Hermes")
    check(
        "IRIS_AGENT='nonsense'" in other.agent_warning()
        and "hermes" in other.agent_warning()
        and claude.agent_warning() == ""
        and hermes.agent_warning() == "",
        "only an unknown IRIS_AGENT is warned about (main() logs it once at start)",
    )
    check(
        overridden.API == "http://127.0.0.1:1"
        and overridden.ENV_FILE.name == "claude-runs.env",
        "HERMES_API still overrides the URL",
    )
    port = int(claude.API.rsplit(":", 1)[1])
    sys.path.insert(0, str(ROOT / "services/iris-claude-runs"))
    from iris_claude_runs import config

    check(
        port == config.DEFAULT_PORT,
        "the relay's claude URL is the service's default port",
    )
    check(
        claude.ENV_FILE == config.Settings().token_file,
        "the relay's claude key file is the service's token file",
    )


TESTS = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
if __name__ == "__main__":
    os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    for test in TESTS:
        print(f"-- {test.__name__}")
        test()
    print("all ok")
