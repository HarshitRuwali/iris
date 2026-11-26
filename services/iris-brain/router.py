"""The router: tier 1 of iris-brain. ONE model call is given the skill list (names,
descriptions, argument schemas), an optional memory block and the last few exchanges, and
answers with strict JSON:

    {"skill": "<name>", "args": {...}}     run that skill
    {"answer": "<one sentence>"}           small talk that needs no facts
    {"agent": "<a few words>"}             everything else

Anything else is "agent": invalid JSON, an unknown skill, arguments that fail the skill's
schema, a model that is down or slower than the budget. The router never runs a skill and
never loops. The static part of the prompt (rules and skills) is the system message and
comes first, so a provider can cache it; what changes per request is the user message."""

import importlib
import json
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
ANSWER_MAX = 300
WAKE_WORD = re.compile(r"\b(?:iris|friday)\b", re.IGNORECASE)
FENCE = re.compile(r"^```(?:json)?\s*(.*?)\s*```$", re.DOTALL)

RULES = """\
You route one spoken request to Iris, a voice assistant on a desk. The text is speech
recognition output and may contain mishearings. Reply with exactly one JSON object and
nothing else, in one of these forms:

{"skill": "<name>", "args": {...}}  run one skill below
{"answer": "<one short sentence>"}  only for thanks, greetings and small talk that needs
                                    no facts, no lookup and no action; never say her name
{"agent": "<reason, a few words>"}  everything else

Pick a skill only when the request is plainly that skill's job and every argument you give
is stated in the request or the context. Never invent a value. Use "agent" for open
questions, research, code, files, anything with several steps, anything that needs
judgement, a request that makes no sense as a command, and whenever you are unsure.
Arguments must match the skill's schema exactly; leave out what is not needed.

Skills:
"""


class Pick(NamedTuple):
    """What the model chose: kind is "skill", "answer" or "agent"; `model` the model id
    ("-" when none answered); `reason` a fixed word for an "agent" outcome."""

    kind: str
    skill: str = "-"
    args: dict | None = None
    answer: str = ""
    model: str = "-"
    reason: str = ""


def agent(reason, model="-"):
    return Pick("agent", model=model, reason=reason)


def load_memory(env):
    """The iris_memory module (profile(), recall(query, k)) when it can be imported, else
    None. IRIS_MEMORY_DIR names a folder to import it from."""
    folder = env.get("IRIS_MEMORY_DIR")
    if folder and folder not in sys.path:
        sys.path.append(folder)
    try:
        return importlib.import_module("iris_memory")
    except ImportError:
        return None


class Router:
    def __init__(
        self,
        skills,
        clients,
        budget_s=1.5,
        break_s=60.0,
        memory=None,
        intents=None,
        clock=time.monotonic,
    ):
        self.skills, self.clients = skills, clients
        self.budget_s, self.break_s = budget_s, break_s
        self.memory, self.intents, self.clock = memory, intents, clock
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

    def user_prompt(self, text, now, focus, history):
        lines = [f"Now: {now:%Y-%m-%d %H:%M} ({now:%A})"]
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

    def pick(self, text, now, focus=None, history=()):
        """The model's choice for `text`: a Pick. Tries each client in order until one
        answers; a client that fails is skipped for break_s. Any failure is an "agent" Pick."""
        started = self.clock()
        deadline = started + self.budget_s
        user = self.user_prompt(text, now, focus, history)
        for client in self.clients:
            now_s = self.clock()
            if now_s < client.down_until:
                continue
            left = deadline - now_s
            if left < 0.05:
                break
            timeout = min(left, client.cap_s) if client.cap_s else left
            try:
                raw = client.complete(self.system, user, timeout)
            except ModelError:
                client.down_until = self.clock() + self.break_s
                continue
            return self.interpret(raw, client.name)
        return agent("no model")

    def interpret(self, raw, model):
        """The Pick for a model's reply `raw`, or an "agent" Pick naming what was wrong."""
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
        if set(reply) == {"answer"}:
            return self.answer_pick(reply["answer"], model)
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

    def answer_pick(self, answer, model):
        if not isinstance(answer, str) or not answer.strip():
            return agent("bad reply", model)
        answer = answer.strip()
        if len(answer) > ANSWER_MAX:
            return agent("answer too long", model)
        # her own voice must never wake her or match a command, or she would run it
        if WAKE_WORD.search(answer):
            return agent("answer has a wake word", model)
        if self.intents is not None and self.intents.match(answer, "wake"):
            return agent("answer is a command", model)
        return Pick("answer", answer=answer, model=model)
