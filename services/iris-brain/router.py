"""The router: tier 1 of iris-brain. ONE model call is given the skill list (names,
descriptions, argument schemas), how the request was heard, an optional memory block and the
last few exchanges, and answers with strict JSON:

    {"skill": "<name>", "args": {...}}     run that skill
    {"ignore": "<a few words>"}            not addressed to Iris (a follow-up or a weak wake only)
    {"agent": "<a few words>"}             everything else, chit-chat included

Anything else is "agent": invalid JSON, an unknown skill, arguments that fail the skill's
schema, a model that is down or slower than the budget. There is no free-text answer kind:
a reply that is words rather than a skill is the agent's, so a misheard or unlucky guess
can never state a fact. The router never runs a skill and never loops. The static part of the prompt (rules and skills) is the system message and
comes first, so a provider can cache it; what changes per request is the user message."""

import importlib
import json
import os
import pathlib
import re
import sys
import threading
import time
from typing import NamedTuple

from . import schema
from .models import ModelError

HISTORY_EXCHANGES = 3  # the last few exchanges shown to the model
RECALL_K = 3
MEMORY_S = 0.3  # the most the memory lookup may take
PROFILE_MAX = 1200
NOTE_MAX = 240
FENCE = re.compile(r"^```(?:json)?\s*(.*?)\s*```$", re.DOTALL)

RULES = """\
You route one spoken request to Iris, a voice assistant on a desk. The text is speech
recognition output and may contain mishearings. Reply with exactly one JSON object and
nothing else, in one of these forms:

{"skill": "<name>", "args": {...}}  run one skill below
{"ignore": "<reason, a few words>"} only when the line "Heard:" says it came without her
                                    name (a follow-up, or a sound-alike of her name) and it
                                    is plainly not meant for Iris: a TV, a song, people
                                    talking to each other. Never for a request.
{"agent": "<reason, a few words>"}  everything else, small talk and thanks included

Pick a skill only when the request is plainly that skill's job and every argument you give
is stated in the request or the context. Never invent a value. Use "agent" for open
questions, research, code, files, anything with several steps, anything that needs
judgement, a request that makes no sense as a command, a request that has no clear verb or
subject (a mishearing), and whenever you are unsure. A skill acts on a device or writes
something: when the words do not clearly ask for it, choose "agent".
Arguments must match the skill's schema exactly; leave out what is not needed.

Skills:
"""


class Pick(NamedTuple):
    """What the model chose: kind is "skill", "ignore" or "agent"; `model` the model id
    ("-" when none answered); `reason` a fixed word for an "agent" or "ignore" outcome."""

    kind: str
    skill: str = "-"
    args: dict | None = None
    model: str = "-"
    reason: str = ""


def agent(reason, model="-"):
    return Pick("agent", model=model, reason=reason)


def memory_folder(env):
    """The folder iris_memory is imported from: IRIS_MEMORY_DIR, else the folder the relay
    installs it in (the voice install puts the package next to the commands, in
    ~/.local/bin), when it holds the package. "" when there is none."""
    folder = env.get("IRIS_MEMORY_DIR")
    if not folder:
        home = env.get("HOME") or os.path.expanduser("~")
        folder = str(pathlib.Path(home) / ".local/bin")
    return folder if (pathlib.Path(folder) / "iris_memory").is_dir() else ""


def load_memory(env):
    """Iris's memory, `iris_memory.Memory()`, or None when the package is not installed or
    does not open. Keyword search only: no semantic client is given, so a lookup never
    touches the network and fits MEMORY_S. Memory is optional, so any failure is None."""
    folder = memory_folder(env)
    if folder and folder not in sys.path:
        sys.path.append(folder)
    try:
        return importlib.import_module("iris_memory").Memory()
    except Exception:  # noqa: BLE001  # absent, a different API or an unopenable store
        return None


class Router:
    def __init__(
        self,
        skills,
        clients,
        budget_s=1.5,
        break_s=60.0,
        memory=None,
        clock=time.monotonic,
    ):
        self.skills, self.clients = skills, clients
        self.budget_s, self.break_s = budget_s, break_s
        self.memory, self.clock = memory, clock
        self.system = self.system_prompt()

    def system_prompt(self):
        """The static prompt: the rules, then every skill's name, description and schema.
        The same text on every call while the skills do not change."""
        lines = [RULES.rstrip("\n")]
        for name, mod in self.skills.items():
            args = json.dumps(mod.ARGS, separators=(",", ":"), sort_keys=True)
            lines.append(f"- {name}: {mod.DESCRIPTION}\n  args: {args}")
        return "\n".join(lines)

    def memory_block(self, text):
        """The profile and the notes recalled for `text`, or "" with no memory, nothing
        found, a failure or a lookup slower than MEMORY_S. Run on a thread, so a slow
        store cannot hold the request."""
        if self.memory is None:
            return ""
        box = []

        def fetch():
            try:
                profile = self.memory.profile() or ""
                notes = self.memory.recall(text, RECALL_K) or []
                box.append((profile, notes))
            except Exception:  # noqa: BLE001  # memory is optional: never in the way
                return

        worker = threading.Thread(target=fetch, daemon=True)
        worker.start()
        worker.join(MEMORY_S)
        if not box:
            return ""
        profile, notes = box[0]
        parts = []
        if profile.strip():
            parts.append("Profile:\n" + profile.strip()[:PROFILE_MAX])
        lines = []
        for note in notes[:RECALL_K]:
            desc, body = getattr(note, "description", None), getattr(note, "body", None)
            if desc is not None and body is not None:
                lines.append(" ".join(f"- {desc}: {body}".split())[:NOTE_MAX])
        if lines:
            parts.append("Relevant notes:\n" + "\n".join(lines))
        return "\n".join(parts)

    @staticmethod
    def heard_line(origin, weak, busy):
        """How the request reached her, so the model can tell speech to her from speech
        near her."""
        if origin == "follow":
            how = "a follow-up inside her window, no wake word (it may be the TV or people)"
        elif origin == "wake":
            how = "after her name"
        else:
            how = origin
        if weak:
            how += "; the wake was a sound-alike of her name, not the name"
        if busy:
            how += f"; {busy} other utterances were heard just before it"
        return f"Heard: {how}"

    def user_prompt(self, text, now, focus, history, origin="wake", weak=False, busy=0):
        lines = [
            f"Now: {now:%Y-%m-%d %H:%M} ({now:%A})",
            self.heard_line(origin, weak, busy),
        ]
        if focus:
            lines.append(f"Subject of the last action: {focus}")
        block = self.memory_block(text)
        if block:
            lines.append(block)
        recent = list(history)[-2 * HISTORY_EXCHANGES :]
        if recent:
            lines.append("Recent exchanges:")
            for msg in recent:
                who = "He" if msg.get("role") == "user" else "Iris"
                lines.append(
                    f"{who}: {' '.join(str(msg.get('content', '')).split())[:200]}"
                )
        lines.append(f"Request: {text}")
        return "\n".join(lines)

    def pick(
        self, text, now, focus=None, history=(), origin="wake", weak=False, busy=0
    ):
        """The model's choice for `text`: a Pick. Tries each client in order until one
        answers. A client whose `ready()` says no (the local model is not loaded) is
        skipped, and one that fails is skipped for break_s, each on its own: one model
        failing never benches another. A client's `min_s` is the least it is given, even
        when an earlier one used up the budget. Any failure is an "agent" Pick."""
        started = self.clock()
        deadline = started + self.budget_s
        user = self.user_prompt(text, now, focus, history, origin, weak, busy)
        why = "no model"
        for client in self.clients:
            now_s = self.clock()
            if now_s < client.down_until:
                continue
            ready = getattr(client, "ready", None)
            if ready is not None and not ready():
                why = "model not loaded"
                continue
            left = deadline - now_s
            timeout = min(left, client.cap_s) if client.cap_s else left
            timeout = max(timeout, getattr(client, "min_s", 0.0))
            if timeout < 0.05:
                continue
            try:
                raw = client.complete(self.system, user, timeout)
            except ModelError:
                client.down_until = self.clock() + self.break_s
                continue
            return self.interpret(raw, client.name, origin == "follow" or weak)
        return agent(why)

    def interpret(self, raw, model, may_ignore=False):
        """The Pick for a model's reply `raw`, or an "agent" Pick naming what was wrong.
        `may_ignore`: the request came without her name, so "ignore" is a possible reply."""
        body = raw.strip()
        fenced = FENCE.match(body)
        try:
            reply = json.loads(fenced.group(1) if fenced else body)
        except ValueError:
            return agent("invalid json", model)
        if not isinstance(reply, dict):
            return agent("not an object", model)
        if "skill" in reply:
            return self.skill_pick(reply, model)
        if set(reply) == {"ignore"} and isinstance(reply["ignore"], str):
            if may_ignore:
                return Pick("ignore", model=model, reason="not addressed to her")
            return agent("ignore on a wake", model)
        if set(reply) == {"agent"} and isinstance(reply["agent"], str):
            return agent("model chose agent", model)
        return agent("bad reply", model)

    def skill_pick(self, reply, model):
        if not set(reply) <= {"skill", "args"}:
            return agent("bad reply", model)
        name, args = reply["skill"], reply.get("args", {})
        mod = self.skills.get(name) if isinstance(name, str) else None
        if mod is None:
            return agent("unknown skill", model)
        if schema.problem(mod.ARGS, args):
            return agent("bad args", model)
        return Pick("skill", name, args, model=model)
