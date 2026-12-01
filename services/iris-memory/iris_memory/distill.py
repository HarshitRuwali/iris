"""The writer: one cheap model pass over recent episodes that extracts durable facts.

`distill(memory, client, since)` sends the next exchanges (mail and calendar ones left out)
with the current profile to a model and expects strict JSON back:

    {"operations": [{"op": "create" | "update" | "supersede", "type": ..., "name": ...,
                     "description": ..., "body": ..., "target": <existing name, for update
                     and supersede>, "reason": ...}]}

The reply is validated field by field (an invalid reply raises `DistillError` and changes
nothing; an invalid operation is rejected and reported, the others go on), deduplicated against
the facts that exist by name and by recall, refused when it holds a secret, and only then
written. The watermark is the id of the last episode processed (`distill_last_id` in the
store); it moves on only after a pass succeeds, and only as far as the last episode that pass
looked at. A pass takes the oldest batch of at most MAX_EPISODES after it, so a longer backlog
drains over several passes and no episode is skipped, even one logged in the second of the
previous pass. A store that only has the old timestamp watermark (`distill_since`) is read
once: the first pass starts at the first episode with ts >= that time.

A pass has one scope. The default, personal, reads personal episodes only: work episodes are
never shown to the model and never become facts in the personal scope. `scope="work"` is the
opt-in pass over work episodes; it reads and writes the work scope only, with a watermark of
its own (`distill_last_id:work`).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import timedelta

from . import guard
from .memory import Memory, transcript
from .models import ModelClient
from .scope import PERSONAL, check_scope
from .store import (
    MAX_BODY,
    TYPES,
    Episode,
    ValidationError,
    clean_fact_fields,
    one_line,
    parse_ts,
)

OPS = ("create", "update", "supersede")
KEYS = {"op", "type", "name", "description", "body", "target", "reason"}
MAX_OPS = 10
MAX_DISTILL_DESCRIPTION = 160
MAX_REASON = 200
MAX_EPISODES = 60
WATERMARK = "distill_since"  # the timestamp watermark of older versions, read once
ID_WATERMARK = "distill_last_id"
JACCARD_DUPLICATE = 0.8

SYSTEM = f"""You maintain the long-term memory of a voice assistant. You read recent exchanges
between the assistant and its owner and decide which durable facts are worth keeping.

Save a fact only when it is durable: something the owner stated about themselves, a standing
preference or rule, a device or project detail the assistant could not work out again, or a
correction of something already remembered. Prefer the surprising and the stated over the
obvious.

Never save: anything transient (the weather, what is playing, a timer, today's plans, one
request), anything derivable by looking at a device, a file or a command, passwords, keys,
codes, account or card numbers, mail or calendar contents, or private details of other people.
When an exchange corrects a remembered fact, use "supersede" with the old fact's name as
"target". Use "update" to refine a remembered fact without contradicting it. If nothing is
worth saving, answer an empty list.

Answer with JSON only, no prose, no code fence:
{{"operations": [{{"op": "create"|"update"|"supersede", "type": "{'"|"'.join(TYPES)}",
"name": "short-kebab-case-name", "description": "one line, at most {MAX_DISTILL_DESCRIPTION} characters,
used to decide relevance", "body": "the fact, at most {MAX_BODY} characters", "target":
"existing name (update and supersede only)", "reason": "why this is durable"}}]}}"""


class DistillError(RuntimeError):
    """The model reply is not the JSON the writer asked for."""


@dataclass
class Op:
    op: str
    type: str
    name: str
    description: str
    body: str
    target: str
    reason: str


@dataclass
class Outcome:
    op: str
    name: str
    status: str
    detail: str = ""

    def line(self) -> str:
        return f"{self.status}: {self.op} {self.name}" + (
            f" ({self.detail})" if self.detail else ""
        )


def strip_fence(text: str) -> str:
    text = text.strip()
    found = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", text, re.DOTALL)
    return found.group(1) if found else text


def _field(raw: dict, key: str, limit: int, required: bool = True) -> str:
    value = raw.get(key, "")
    if not isinstance(value, str):
        raise ValidationError(f"{key} must be a string")
    value = value.strip()
    if required and not value:
        raise ValidationError(f"{key} is empty")
    if len(value) > limit:
        raise ValidationError(f"{key} is longer than {limit} characters")
    return value


def check_op(raw: object) -> Op:
    """A validated operation; ValidationError names the first problem."""
    if not isinstance(raw, dict):
        raise ValidationError("operation is not an object")
    extra = set(raw) - KEYS
    if extra:
        raise ValidationError(f"unknown keys: {', '.join(sorted(extra))}")
    op = _field(raw, "op", 20)
    if op not in OPS:
        raise ValidationError(f"op must be one of {', '.join(OPS)}")
    kind = _field(raw, "type", 20)
    if kind not in TYPES:
        raise ValidationError(f"type must be one of {', '.join(TYPES)}")
    needs_target = op != "create"
    target = _field(raw, "target", 80, required=needs_target)
    description = _field(raw, "description", MAX_DISTILL_DESCRIPTION)
    if "\n" in description:
        raise ValidationError("description must be one line")
    name, description, body = clean_fact_fields(
        _field(raw, "name", 80), description, _field(raw, "body", MAX_BODY)
    )
    reason = _field(raw, "reason", MAX_REASON)
    if len(reason) < 3:
        raise ValidationError("reason is too short")
    return Op(op, kind, name, description, body, target, one_line(reason))


def parse_reply(text: str) -> list[object]:
    """The raw operation list of a reply, or DistillError when it is not strict JSON."""
    try:
        data = json.loads(strip_fence(text))
    except ValueError:
        raise DistillError("the model reply is not valid JSON") from None
    if not isinstance(data, dict) or set(data) != {"operations"}:
        raise DistillError(
            'the model reply must be an object with only an "operations" key'
        )
    operations = data["operations"]
    if not isinstance(operations, list):
        raise DistillError('"operations" must be a list')
    if len(operations) > MAX_OPS:
        raise DistillError(f"more than {MAX_OPS} operations")
    return operations


def _words(text: str) -> set[str]:
    return set(re.findall(r"[^\W_]{2,}", text.lower()))


def _similar(a: str, b: str) -> bool:
    left, right = _words(a), _words(b)
    if not left or not right:
        return a.strip() == b.strip()
    return len(left & right) / len(left | right) >= JACCARD_DUPLICATE


def build_prompt(memory: Memory, episodes: list[Episode], scope: str = PERSONAL) -> str:
    return (
        "Current profile:\n"
        + memory.profile(scope=scope)
        + "\n\nRecent exchanges:\n"
        + transcript(episodes)
    )


def _take_shown(page: list[Episode], room: int) -> tuple[list[Episode], int]:
    """From `page` (oldest first, not empty): the episodes that may be shown to a model, at most
    `room` of them, and the id of the last episode looked at."""
    shown: list[Episode] = []
    last_id = page[0].id
    for e in page:
        last_id = e.id
        if guard.private_origin(e.origin, e.actions):
            continue
        shown.append(e)
        if len(shown) == room:
            break
    return shown, last_id


def pick_episodes(
    memory: Memory, last_id: int, scope: str = PERSONAL
) -> tuple[list[Episode], int]:
    """The oldest batch of up to MAX_EPISODES episodes of `scope` with id > `last_id`.

    Returns the ones that may be shown to a model, oldest first, and the id the watermark moves
    to once they are processed: the id of the last episode looked at, so a private one in
    between (left out of the batch) is passed and a backlog drains over several runs.
    """
    scopes = (check_scope(scope),)
    keep: list[Episode] = []
    while len(keep) < MAX_EPISODES:
        page = memory.store.episodes_after(last_id, MAX_EPISODES * 3, scopes)
        if not page:
            break
        shown, last_id = _take_shown(page, MAX_EPISODES - len(keep))
        keep += shown
    return keep, last_id


def _apply_one(memory: Memory, op: Op, source: str, scope: str = PERSONAL) -> Outcome:
    try:
        guard.assert_clean(op.name, op.description, op.body)
    except guard.SensitiveText as err:
        return Outcome(op.op, op.name, "refused", err.category)
    existing = memory.store.active_by_name(op.target or op.name, scope)
    if op.op == "create":
        return _create(memory, op, source, scope)
    if existing is None:
        return Outcome(
            op.op, op.name, "rejected", f"no active fact named {op.target!r}"
        )
    if op.op == "update":
        memory.update(
            existing.id,
            type=op.type,
            description=op.description,
            body=op.body,
            source=source,
        )
        return Outcome(op.op, existing.name, "applied")
    memory.supersede(existing.id, op.type, op.name, op.description, op.body, source)
    return Outcome(op.op, op.name, "applied", f"replaces {existing.name}")


def _create(memory: Memory, op: Op, source: str, scope: str) -> Outcome:
    """A new fact; text with a work signal lands in the work scope, so it is checked there."""
    scope = memory.scope_of(scope, op.name, op.description, op.body)
    same_name = memory.store.active_by_name(op.name, scope)
    if same_name and _similar(same_name.body, op.body):
        return Outcome(
            op.op, op.name, "skipped", "duplicate of the fact with this name"
        )
    for hit in memory.recall(f"{op.name} {op.description}", k=3, scope=scope):
        if _similar(hit.body, op.body):
            return Outcome(op.op, op.name, "skipped", f"duplicate of {hit.name}")
    memory.remember(op.type, op.name, op.description, op.body, source, scope)
    return Outcome(
        op.op,
        op.name,
        "applied",
        "replaces the fact with this name" if same_name else "",
    )


@dataclass
class Result:
    episodes: int
    outcomes: list[Outcome]
    model: str = ""


def watermark_key(scope: str) -> str:
    """The meta key of the id watermark: the id of the last episode processed."""
    return ID_WATERMARK if scope == PERSONAL else f"{ID_WATERMARK}:{scope}"


def legacy_watermark_key(scope: str) -> str:
    """The meta key of the timestamp watermark that older versions wrote."""
    return WATERMARK if scope == PERSONAL else f"{WATERMARK}:{scope}"


def start_id(memory: Memory, since: str | None, scope: str) -> int:
    """The episode id a pass starts after.

    `since` (the command's `--since`) and an old timestamp watermark are turned into an id once:
    the first episode with ts >= the time is read, so a second shared with it is read again
    rather than lost. With neither, the id watermark, else the last 24 hours.
    """
    scopes = (scope,)
    if since:
        return memory.store.episode_id_before(since, scopes)
    saved = memory.store.get_meta(watermark_key(scope))
    if saved is not None and saved.isdigit():
        return int(saved)
    old = memory.store.get_meta(legacy_watermark_key(scope)) or _day_ago(memory)
    return memory.store.episode_id_before(old, scopes)


def distill(
    memory: Memory,
    client: ModelClient | None = None,
    since: str | None = None,
    dry_run: bool = False,
    scope: str = PERSONAL,
) -> Result:
    """One pass over one scope: the oldest batch of episodes after the watermark.

    A backlog of more than MAX_EPISODES drains over several passes, none skipped. `since`
    replaces the watermark for this pass; with no watermark either, the last 24 hours.
    """
    check_scope(scope)
    begin = start_id(memory, since, scope)
    episodes, last_id = pick_episodes(memory, begin, scope)
    if not episodes:
        if (
            not dry_run and last_id != begin
        ):  # only private episodes: pass them for good
            memory.store.set_meta(watermark_key(scope), str(last_id))
        return Result(0, [])
    client = client or memory.client
    reply = client.complete(SYSTEM, build_prompt(memory, episodes, scope), 1200)
    outcomes = _run(
        memory, parse_reply(reply), f"distill:{episodes[0].ts}", dry_run, scope
    )
    if not dry_run:
        memory.store.set_meta(watermark_key(scope), str(last_id))
    return Result(len(episodes), outcomes, client.name)


def _run(
    memory: Memory,
    raw_ops: list[object],
    source: str,
    dry_run: bool,
    scope: str = PERSONAL,
) -> list[Outcome]:
    outcomes = []
    for raw in raw_ops:
        try:
            op = check_op(raw)
        except ValidationError as err:
            name = str(raw.get("name", "?")) if isinstance(raw, dict) else "?"
            outcomes.append(Outcome("?", name, "rejected", str(err)))
            continue
        if dry_run:
            outcomes.append(Outcome(op.op, op.name, "would apply", op.reason))
            continue
        try:
            outcomes.append(
                _apply_one(memory, op, f"{source}: {op.reason}"[:240], scope)
            )
        except ValidationError as err:
            outcomes.append(Outcome(op.op, op.name, "rejected", str(err)))
    return outcomes


def _day_ago(memory: Memory) -> str:
    moment = parse_ts(memory.store.now()) - timedelta(days=1)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")
