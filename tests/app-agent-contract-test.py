#!/usr/bin/env python3
"""Run: python3 -I tests/app-agent-contract-test.py (from the repo root; needs PyYAML, openssl).

The contract between the phone app (services/iris-app) and Iris's agent
(services/iris-claude-runs): the app's own hub talks to the agent's real server on a loopback
port. A message becomes a run and its reply, a plan becomes a card with exactly the commands
that would run, a yes and a no from the card reach the run, a stop ends it, and the agent keeps
its commands out of the app's folder (one that could pair a phone could approve itself). The
model SDK under the agent is the fake of its own tests.
"""

import itertools
import pathlib
import sys
import tempfile
import threading
import time

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "services/iris-claude-runs/tests"))
sys.path.insert(0, str(ROOT / "services/iris-app"))
import fake_sdk as fake
from harness import TOKEN, Rig, check
from iris_app import hub as hub_module
from iris_app.agent import Agent
from iris_app.store import Store
from iris_claude_runs import config, main, policy

PLAN = {
    "summary": "Restart the web server",
    "commands": ["systemctl restart web", "sleep 1"],
}


def until(ready, what, limit=8):
    end = time.monotonic() + limit
    while time.monotonic() < end:
        value = ready()
        if value:
            return value
        time.sleep(0.02)
    raise AssertionError(f"never came: {what}")


def plan_script(seen):
    """A model that proposes PLAN and says how it went."""

    async def script(client, prompt):
        yield fake.message_start()
        yield fake.text_delta("I will restart it. ")
        block = fake.ToolUseBlock("t1", "ProposePlan", PLAN)
        yield fake.AssistantMessage([fake.TextBlock("I will restart it. "), block])
        executed, text = await client.call_tool("ProposePlan", PLAN)
        seen.append(executed)
        yield fake.UserMessage(
            [fake.ToolResultBlock("t1", text, is_error=not executed)]
        )
        final = "Restarted." if executed else "Left alone."
        yield fake.message_start()
        yield fake.text_delta(final)
        yield fake.AssistantMessage([fake.TextBlock(final)])
        yield client.result(final)

    return script


def app(rig, folder):
    """The app's hub on this agent; what it rang for is in the list."""
    env = folder / "agent.env"
    env.write_text(f"API_SERVER_KEY={TOKEN}\n")
    rung = []
    hub_module.POLL_S = 3600  # only what the agent tells brings a card in time
    hub = hub_module.Hub(
        Store(folder / "app"),
        Agent(rig.url, env),
        lambda title, tag: rung.append(title),
    )
    hub.start()
    return hub, rung


def reply(hub, message, state):
    """Iris's reply to a message, once it is in this state."""
    session = message["session"]
    return until(
        lambda: next(
            (r for r in hub.store.find("iris", state) if r["session"] == session), None
        ),
        f"a reply that is {state}",
    )


def one_plan(hub, choice, number):
    """Send a message that leads to a plan, answer its card; (the card, the reply)."""
    message = hub.send(f"message-{number:04d}", "restart it", True)
    until(lambda: hub.store.get(message["id"])["state"] == "sent", "the handing over")
    runs = hub.agent.call("GET", "/v1/runs")["runs"]
    mine = [r for r in runs if r["session_id"] == message["session"]]
    check(
        len(mine) == 1 and mine[0]["created_at"] >= message["at"] - 1,
        "the agent takes the app's message, and it can be looked up when the answer is lost",
    )

    # The agent says when something waits, so the hub does not have to look again and again.
    found = until(
        lambda: next(iter(hub.store.find("approval", "pending")), None), "the card"
    )
    check(
        hub.answer(found["request_id"], choice)[0],
        f"the agent takes {choice} from the card",
    )
    return found, reply(hub, message, "done")


def test_plans(folder):
    seen = []
    rig = Rig(approval_timeout_s=30)
    rig.policy.plans = True
    fake.STATE.script = plan_script(seen)
    hub, rung = app(rig, folder)
    card, answer = one_plan(hub, "once", 1)
    check(card["summary"] == PLAN["summary"], "the card has the plan's summary")
    check(card["commands"] == "\n".join(PLAN["commands"]), "and exactly the commands")
    check(card["from"] == "phone", "and who asked")
    left = card["expires_at"] - time.time()
    check(20 < left <= 30, "and how long it stays open")
    check(
        answer["text"] == "Restarted.", "a yes runs it, and the reply is the final text"
    )
    _, answer = one_plan(hub, "deny", 2)
    check(
        (answer["text"], seen) == ("Left alone.", [True, False]), "a no does not run it"
    )
    check(rung == ["Iris needs a yes"] * 2, "each card rings once")
    seen = hub.agent.call("GET", "/v1/runs")["version"]
    threading.Timer(0.4, rig.runs._changed).start()
    began = time.monotonic()
    hub.agent.call("GET", f"/v1/runs?seen={seen}&wait=100")
    held = time.monotonic() - began
    check(0.3 < held < 5, "a long wait is held until something changes, not dropped")
    hub.stopping.set()
    rig.close()


def test_hidden_folder(folder):
    settings = config.Settings(data_dir=folder / "runs", app_dir=folder / "app")
    check(
        folder / "app" in main.own_folders(settings), "the agent knows the app's folder"
    )
    pol = policy.Policy(
        None,
        [],
        work_dir=folder / "runs/work",
        plans=True,
        private=tuple(map(str, main.own_folders(settings))),
    )
    for name, call in (
        ("Read", {"file_path": str(folder / "app/app.db")}),
        ("Bash", {"command": f"cat {folder}/app/app.db"}),
    ):
        check(pol.decide(name, call).kind == "deny", f"{name} may not look into it")
    main.shutil.which = lambda name: (
        name
    )  # only the words are looked at, nothing is run
    start = main.build_sandbox(settings)
    hidden = [b for a, b in itertools.pairwise(start) if a == "--tmpfs"]
    check(str((folder / "app").resolve()) in hidden, "and it is empty in the sandbox")


if __name__ == "__main__":
    for test in (test_plans, test_hidden_folder):
        with tempfile.TemporaryDirectory() as tmp:
            test(pathlib.Path(tmp))
    print("all ok")
