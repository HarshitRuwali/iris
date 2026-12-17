#!/usr/bin/env python3
"""iris-learn: learn from the week's voice sessions which misheard whole utterances meant
which local command. Stdlib only; nothing leaves the box except the report, sent to the owner
target (IRIS_OWNER_TARGET, matrix by default) through the same client the relay uses.

Subcommands (each takes the path flags below):
  mine      one row per spooled session in the window, with its outcome from the relay journal
  pairs     repair pairs: a wake or follow utterance that went nowhere, then a local command
  propose   the pairs grouped into proposed learned aliases, with counts
  apply     add the proposals seen at least --min-count times to aliases.learned.json
  forget    remove one learned entry
  report    the plain-text weekly report
  weekly    mine, pairs, propose, apply and report in one go, optionally posted (--post)

Paths: IRIS_DATA_DIR (default ~/.local/share/iris, where aliases.learned.json is written and
read), HERMES_STATE (default ~/.hermes/state.db, opened read-only), the relay directory (default
~/.local/bin, where iris_intents.py lives), the journalctl binary, IRIS_MATRIX_SEND and IRIS_OWNER_TARGET. An
aliases.learned.json that an earlier version left in the relay directory is read, never written,
while the data directory has none: the first change carries its entries over to the data
directory. Each path has a flag; see --help. A row, a pair and a proposal are one JSON object
per line.
Transcripts appear only in the rows file the user asks for, never in a report or a log
line (except the phrases that were learned).
"""

import argparse
import bisect
import contextlib
import datetime
import importlib.util
import json
import os
import pathlib
import re
import sqlite3
import subprocess
import sys
import time
import wave
from typing import NamedTuple

HOME = pathlib.Path.home()
LEARNED_NAME = "aliases.learned.json"
LEARNED_ABOUT = (
    "Machine-written by iris-learn (tools/iris-learn): whole misheard utterances that meant "
    'a local command. Remove one with: iris-learn forget "<heard>". See '
    "docs/voice/fast-path.md, 'Learned aliases'."
)
OUTCOME_WINDOW_S = 20  # an outcome line this soon after a session belongs to it
MARKER_SKEW_S = 3  # a `session (N chars)` line this soon after is the session's own
CLOCK_SKEW_S = 1  # the relay may log a hair before the spool timestamp
PAIR_WINDOW_MS = 90_000  # a repair follows its failed attempt within this
MAX_WORDS = 6  # a learned utterance is at most this many words
CHAIN_GAP_MS = 60_000  # follow sessions this close are one chain
MIN_CHAIN = 3  # a chain is at least this many follow sessions
REPLY_WINDOW_S = (
    30  # a Hermes user message this close to the spool time is the session's
)
VOICE_ID_SKEW_MS = 3000  # the Hermes voice session id ms is this close to the spool ms
CONVERSATION = frozenset({"wake", "follow"})
BAD_OUTCOMES = frozenset({"dropped", "unknown"})
CLARIFY_PHRASES = (
    "what do you want",
    "what did you",
    "didn't catch",
    "did not catch",
    "cut off",
    "garbled",
    "what would you like",
    "which song",
    "what are you",
    "complete request",
    "clear request",
)
# Journal message -> outcome. The first line matching one of these after a session is its outcome.
OUTCOME_LINES = (
    (re.compile(r"local (\w+) \(\d+ ms\)"), "local:{}"),
    (re.compile(r"fast: repair is a local command \((\w+)\)"), "repair:{}"),
    (re.compile(r"local: a bent skip while music plays"), "local:next"),
    (re.compile(r"(?:held )?run run_\w+"), "hermes"),
    (re.compile(r"fast: dropped"), "dropped"),
    (re.compile(r"follow session dropped"), "dropped"),
    (re.compile(r"session skipped"), "skipped"),
)
MARKER_LINE = re.compile(r"session \((\d+) chars\)")
JOURNAL_LINE = re.compile(r"(\d+(?:\.\d+)?) \S+ [^:]*: (?:\d\d:\d\d:\d\d )?(.*)")
# Canonical phrase per intent name; only names in the relay's INTENTS whose phrase the relay
# resolves to that same intent are used (see canonical_phrases). Media and volume intents are
# only heard over playing music, a lamp one is not.
CANONICAL = {
    "next": "skip the song",
    "previous": "previous song",
    "pause": "pause the music",
    "resume": "resume the music",
    "volume_up": "louder",
    "volume_down": "quieter",
    "lamp_on": "turn on the lamp",
    "lamp_off": "turn off the lamp",
}
LAMP_HANDLERS = frozenset({"lamp_on", "lamp_off"})
SAFE_HANDLERS = frozenset(CANONICAL)


class Config(NamedTuple):
    data_dir: pathlib.Path
    state_db: pathlib.Path
    relay_dir: pathlib.Path
    journalctl: str
    matrix_send: str
    # Where the report goes: matrix (the voice notes room, which must exist), push (the Hermes
    # app), or another gateway platform (<platform> or <platform>:<chat_id>).
    owner_target: str = "matrix"


class LearnError(Exception):
    """A failure with a message that carries no transcript."""


def log(msg):
    print(f"iris-learn: {msg}", file=sys.stderr)


# ---- the relay's matcher -------------------------------------------------------------------


def load_intents(relay_dir, data_dir):
    """iris_intents.py from `relay_dir`, loaded by path as the relay loads its siblings. The
    module reads IRIS_DATA_DIR at import to find the learned file, so that is `data_dir`
    while it loads: the matcher the job asks sees the file the job writes."""
    path = pathlib.Path(relay_dir) / "iris_intents.py"
    if not path.is_file():
        raise LearnError(f"no iris_intents.py in {relay_dir}")
    spec = importlib.util.spec_from_file_location("iris_intents", path)
    mod = importlib.util.module_from_spec(spec)
    saved = os.environ.get("IRIS_DATA_DIR")
    os.environ["IRIS_DATA_DIR"] = str(data_dir)
    try:
        spec.loader.exec_module(mod)
    finally:
        if saved is None:
            del os.environ["IRIS_DATA_DIR"]
        else:
            os.environ["IRIS_DATA_DIR"] = saved
    return mod


def handled(intents, text, origin="wake"):
    """The Intent the relay's matcher finds for `text` (music assumed playing so the bent
    and learned aliases count), or None."""
    return intents.match(text, origin, lambda: True)


def canonical_phrases(intents):
    """{intent name: (command phrase, while_playing)} for the safe intents this relay has:
    media, volume and lamp ones whose phrase the matcher resolves to that same intent."""
    names = dict(relay_rows(intents))
    out = {}
    for name, phrase in CANONICAL.items():
        if names.get(name) not in SAFE_HANDLERS:
            continue
        found = intents.match(phrase, "wake")
        if found is not None and found.name == name:
            out[name] = (phrase, name not in LAMP_HANDLERS)
    return out


def relay_rows(intents):
    """(name, handler) per INTENTS row of the relay module."""
    return [(name, handler) for name, _patterns, handler in intents.INTENTS]


# ---- mine ----------------------------------------------------------------------------------


def read_session(path):
    """The row fields of one spooled session json, or None for a test or unreadable one."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        ms = int(path.stem)
    except (OSError, ValueError):
        log(f"skipped an unreadable session file {path.name}")
        return None
    if (
        not isinstance(raw, dict)
        or raw.get("test")
        or not isinstance(raw.get("text"), str)
    ):
        return None
    audio = path.with_name(str(raw.get("audio") or path.stem + ".wav"))
    return {
        "ms": ms,
        "text": raw["text"],
        "origin": str(raw.get("origin") or "wake"),
        "bare": bool(raw.get("bare")),
        "wav": str(audio) if audio.is_file() else "",
    }


def spooled_sessions(data_dir, since_ms):
    """The session rows in voice-notes/ whose ms is at or after `since_ms`, oldest first."""
    rows = []
    for path in (pathlib.Path(data_dir) / "voice-notes").glob("*.json"):
        if not path.stem.isdigit() or int(path.stem) < since_ms:
            continue
        row = read_session(path)
        if row:
            rows.append(row)
    return sorted(rows, key=lambda r: r["ms"])


def journal_events(cfg, since_s):
    """[(time, kind, value)] from the relay journal since `since_s`, oldest first: kind
    "marker" (value: chars) for `session (N chars)` and "outcome" (value: name)."""
    argv = [cfg.journalctl, "--user", "-u", "iris-voice-relay", "-o", "short-unix"]
    argv += ["--no-pager", "--since", f"@{int(since_s)}"]
    try:
        r = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        raise LearnError(f"journal unavailable ({type(e).__name__})") from e
    if r.returncode:
        raise LearnError(f"journal unavailable (exit {r.returncode})")
    return sorted(parse_journal(r.stdout))


def parse_journal(text):
    """(time, kind, value) for each marker or outcome line in journal `text`."""
    events = []
    for line in text.splitlines():
        m = JOURNAL_LINE.fullmatch(line.strip())
        if not m:
            continue
        found = classify(m.group(2))
        if found:
            events.append((float(m.group(1)), *found))
    return events


def classify(msg):
    """("marker", chars) or ("outcome", name) for one journal message, or None."""
    m = MARKER_LINE.match(msg)
    if m:
        return ("marker", int(m.group(1)))
    for pattern, name in OUTCOME_LINES:
        m = pattern.match(msg)
        if m:
            return ("outcome", name.format(*m.groups()))
    return None


def outcome_start(events, window, row):
    """The index in `events` where the outcome search for session `row` begins: after its own
    `session (N chars)` line (the one with its length, else a first line within MARKER_SKEW_S),
    or at the first line of `window` when it has none."""
    own = [
        i
        for i in window
        if events[i][1] == "marker" and events[i][2] == len(row["text"])
    ]
    if own:
        return own[0] + 1
    if not window:
        return len(events)
    t, kind, _ = events[window[0]]
    near = t <= row["ms"] / 1000 + MARKER_SKEW_S
    return window[0] + 1 if kind == "marker" and near else window[0]


def outcome_of(row, events):
    """The outcome of session `row` from the sorted journal `events`: the first outcome line
    within OUTCOME_WINDOW_S of its ms and after its `session (N chars)` line, before another
    session's line; "unknown" when there is none."""
    base = row["ms"] / 1000
    lo = bisect.bisect_left(events, (base - CLOCK_SKEW_S,))
    hi = bisect.bisect_right(events, (base + OUTCOME_WINDOW_S, "z"))
    start = outcome_start(events, range(lo, hi), row)
    for t, kind, value in events[start:hi]:
        if kind == "marker":
            break  # another session's line
        return value
    return "unknown"


def voice_messages(db, since_s):
    """{session id: [(message id, role, content, timestamp)]} for the voice sessions in the
    open Hermes database `db` since `since_s`."""
    cur = db.execute(
        "SELECT id, session_id, role, content, timestamp FROM messages "
        "WHERE session_id LIKE 'iris-voice-%' AND timestamp >= ? "
        "AND role IN ('user', 'assistant') ORDER BY id",
        (since_s - REPLY_WINDOW_S,),
    )
    out = {}
    for mid, sid, role, content, ts in cur:
        out.setdefault(sid, []).append((mid, role, content or "", ts))
    return out


def hermes_replies(state_db, since_s):
    """The voice messages of the Hermes database `state_db` since `since_s` (see
    voice_messages), read-only; {} (logged) when it cannot be read."""
    uri = f"file:{state_db}?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=5)  # nosafe: SAFE401
        with contextlib.closing(conn) as db:
            return voice_messages(db, since_s)
    except sqlite3.Error as e:
        log(f"hermes state unreadable ({type(e).__name__}); replies unknown")
        return {}


def voice_session_near(sid, row):
    """True when Hermes voice session id `sid` carries an ms within VOICE_ID_SKEW_MS of the
    spool ms of `row`."""
    tail = sid[len("iris-voice-") :]
    return tail.isdigit() and abs(int(tail) - row["ms"]) <= VOICE_ID_SKEW_MS


def reply_in(row, msgs):
    """The first non-empty assistant message after the user message that is session `row`'s
    text, in one Hermes session's `msgs`; "" when there is none."""
    for i, (_mid, role, content, ts) in enumerate(msgs):
        if role != "user" or content != row["text"]:
            continue
        if abs(ts - row["ms"] / 1000) > REPLY_WINDOW_S:
            continue
        later = (m[2] for m in msgs[i + 1 :] if m[1] == "assistant" and m[2].strip())
        return next(later, "")
    return ""


def reply_to(row, replies):
    """The first non-empty assistant reply to session `row` in `replies`, or ""."""
    for sid, msgs in replies.items():
        reply = reply_in(row, msgs) if voice_session_near(sid, row) else ""
        if reply:
            return reply
    return ""


def is_clarifying(reply):
    """True when `reply` is a question asking to repeat or clarify."""
    low = reply.strip().lower()
    return low.endswith("?") and any(p in low for p in CLARIFY_PHRASES)


def mine(cfg, days, now_ms):
    """The session rows of the last `days` days with outcome, clarified and ignored set."""
    since_ms = now_ms - int(days * 86_400_000)
    rows = spooled_sessions(cfg.data_dir, since_ms)
    events = journal_events(cfg, since_ms / 1000 - CLOCK_SKEW_S)
    replies = None
    for row in rows:
        row["outcome"] = outcome_of(row, events)
        row["clarified"] = row["ignored"] = False
        if row["outcome"] != "hermes":
            continue
        if replies is None:
            replies = hermes_replies(cfg.state_db, since_ms / 1000)
        reply = reply_to(row, replies)
        row["clarified"] = is_clarifying(reply)
        row["ignored"] = "[IGNORE]" in reply
    return rows


def write_rows(path, rows):
    """Write `rows` to `path` as JSON lines, private to this user."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)  # nosafe: SAFE401
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")


def load_rows(path):
    """The rows of a JSON-lines file, oldest first."""
    with open(path, encoding="utf-8") as f:
        rows = [json.loads(line) for line in f if line.strip()]
    return sorted(rows, key=lambda r: r["ms"])


# ---- pairs and proposals -------------------------------------------------------------------


def failed_attempt(row):
    """True for a wake or follow session that got no useful answer."""
    if row["origin"] not in CONVERSATION:
        return False
    if row["outcome"] == "hermes":
        return bool(row.get("clarified") or row.get("ignored"))
    return row["outcome"] in BAD_OUTCOMES


def find_pairs(rows, intents):
    """Repair pairs: a failed attempt A, then within PAIR_WINDOW_MS the next session B (a
    filler-only skip does not count) when B ran a local or repaired command. Dicts with
    heard (A normalised), intent, b_text, a_ms, b_ms."""
    pairs = []
    for i, a in enumerate(rows):
        if not failed_attempt(a):
            continue
        b = next((r for r in rows[i + 1 :] if r["outcome"] != "skipped"), None)
        if b is None or b["ms"] - a["ms"] > PAIR_WINDOW_MS:
            continue
        kind, _, intent = b["outcome"].partition(":")
        if kind not in ("local", "repair") or not intent:
            continue
        pairs.append(
            {
                "heard": intents.normalize(a["text"]),
                "intent": intent,
                "b_text": b["text"],
                "a_ms": a["ms"],
                "b_ms": b["ms"],
            }
        )
    return pairs


def propose(pairs, intents):
    """Proposed learned entries from `pairs`: short utterances the matcher does not know yet,
    for a safe intent, seen with only one intent. Dicts with heard, to, intent, while_playing,
    count, most-seen first."""
    safe = canonical_phrases(intents)
    counts = {}
    for p in pairs:
        key = (p["heard"], p["intent"])
        counts[key] = counts.get(key, 0) + 1
    seen_intents = {}
    for heard, intent in counts:
        seen_intents.setdefault(heard, set()).add(intent)
    out = []
    for (heard, intent), n in counts.items():
        words = len(heard.split())
        if not 0 < words <= MAX_WORDS or intent not in safe:
            continue
        if len(seen_intents[heard]) > 1 or handled(intents, heard) is not None:
            continue
        phrase, while_playing = safe[intent]
        out.append(
            {
                "heard": heard,
                "to": phrase,
                "intent": intent,
                "while_playing": while_playing,
                "count": n,
            }
        )
    return sorted(out, key=lambda p: (-p["count"], p["heard"]))


# ---- the learned file ----------------------------------------------------------------------


def learned_path(cfg):
    """The learned file, in the data directory (the relay reads it from there)."""
    return pathlib.Path(cfg.data_dir) / LEARNED_NAME


def legacy_learned_path(cfg):
    """Where earlier versions kept it, beside iris_intents.py in a PATH directory: read when
    the data directory has no file, never written."""
    return pathlib.Path(cfg.relay_dir) / LEARNED_NAME


def read_learned(path, legacy=None):
    """The learned file as a dict with a "learned" list: `path`, else `legacy` when that is
    given and exists, else a fresh one. A LearnError when the file read is malformed (it is
    never overwritten then)."""
    if legacy is not None and not pathlib.Path(path).exists():
        path = legacy
    try:
        data = json.loads(pathlib.Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"about": LEARNED_ABOUT, "learned": []}
    except (OSError, ValueError) as e:
        raise LearnError(f"{LEARNED_NAME} is unreadable ({type(e).__name__})") from e
    if not isinstance(data, dict) or not isinstance(data.get("learned"), list):
        raise LearnError(f"{LEARNED_NAME} has no learned list")
    return data


def save_learned(path, data):
    """Write `data` to `path` through a temporary file and a rename, mode 0644."""
    path = pathlib.Path(path)
    tmp = path.with_name("." + path.name + ".tmp")
    tmp.write_text(
        json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


def apply_proposals(cfg, intents, proposals, min_count, dry_run, today):
    """Add the proposals seen at least `min_count` times to the learned file (never a `heard`
    already there or one the matcher already handles); the entries added (or, with
    `dry_run`, that would be)."""
    path = learned_path(cfg)
    data = read_learned(path, legacy_learned_path(cfg))
    have = {e.get("heard") for e in data["learned"] if isinstance(e, dict)}
    added = []
    for p in proposals:
        if p["count"] < min_count or p["heard"] in have:
            continue
        if handled(intents, p["heard"]) is not None:
            continue
        entry = {
            "heard": p["heard"],
            "to": p["to"],
            "while_playing": p["while_playing"],
            "count": p["count"],
            "added": today,
        }
        added.append(entry)
        have.add(p["heard"])
    if added and not dry_run:
        data["learned"].extend(added)
        save_learned(path, data)
    return added


def forget(cfg, intents, heard):
    """Remove the learned entry for `heard`; True when there was one."""
    path = learned_path(cfg)
    data = read_learned(path, legacy_learned_path(cfg))
    key = intents.normalize(heard)
    keep = [
        e
        for e in data["learned"]
        if not (isinstance(e, dict) and e.get("heard") in (heard, key))
    ]
    if len(keep) == len(data["learned"]):
        return False
    data["learned"] = keep
    save_learned(path, data)
    return True


# ---- report --------------------------------------------------------------------------------


def wav_minutes(path):
    """The length of a wav file in minutes, 0 when it cannot be read."""
    try:
        with contextlib.closing(wave.open(path, "rb")) as w:  # nosafe: SAFE401
            return w.getnframes() / max(w.getframerate(), 1) / 60
    except (wave.Error, EOFError, OSError) as e:
        log(f"wav unreadable ({type(e).__name__})")
        return 0.0


def corpus_minutes(data_dir):
    """Minutes of audio the speech corpus index lists (rows with "s" seconds)."""
    path = pathlib.Path(data_dir) / "corpus" / "index.jsonl"
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return 0.0
    total = 0.0
    for line in lines:
        try:
            total += float(json.loads(line).get("s", 0))
        except (ValueError, AttributeError, TypeError):
            log("corpus index has an unreadable line")
    return total / 60


def follow_chains(rows):
    """How many runs of MIN_CHAIN or more follow sessions each within CHAIN_GAP_MS of the
    one before."""
    chains, run, last = 0, 0, None
    for r in sorted(
        (r for r in rows if r["origin"] == "follow"), key=lambda r: r["ms"]
    ):
        run = run + 1 if last is not None and r["ms"] - last <= CHAIN_GAP_MS else 1
        chains += run == MIN_CHAIN
        last = r["ms"]
    return chains


def share(n, total):
    return f"{n} ({round(100 * n / total)}%)" if total else "0"


def report(cfg, rows, applied, days, today):
    """The plain-text weekly report: counts and the learned phrases, no other transcript."""
    total = len(rows)
    origins = {}
    for r in rows:
        origins[r["origin"]] = origins.get(r["origin"], 0) + 1
    local = sum(r["outcome"].split(":")[0] in ("local", "repair") for r in rows)
    hermes = sum(r["outcome"] == "hermes" for r in rows)
    by_origin = ", ".join(f"{k} {v}" for k, v in sorted(origins.items())) or "none"
    wake_min = sum(
        wav_minutes(r["wav"]) for r in rows if r["origin"] in CONVERSATION and r["wav"]
    )
    lines = [
        f"Iris weekly learning report, {today}",
        f"Window: last {days} days",
        f"Sessions: {total}",
        f"By origin: {by_origin}",
        f"Handled locally: {share(local, total)}",
        f"Sent to Hermes: {share(hermes, total)}",
        f"Asked to clarify: {sum(bool(r.get('clarified')) for r in rows)}",
        f"Ignored by Hermes: {sum(bool(r.get('ignored')) for r in rows)}",
        f"Follow chains of {MIN_CHAIN}+: {follow_chains(rows)}",
        f"Learned this run: {len(applied)}",
    ]
    for e in applied:
        lines.append(f'  "{e["heard"]}" means "{e["to"]}" (seen {e["count"]} times)')
        lines.append(f'  undo: iris-learn forget "{e["heard"]}"')
    lines.append(
        f"Training audio: {wake_min:.1f} min from wake and follow sessions this week, "
        f"{corpus_minutes(cfg.data_dir):.1f} min in the speech corpus"
    )
    return "\n".join(lines)


OWNER_TARGET = re.compile(r"[a-z][a-z0-9_]{0,31}(:[^\s\x00-\x1f\x7f]+)?")


def owner_target_of(value):
    """`value` when it fits the outbox's target grammar, `matrix` when it is empty, else
    `matrix` with a note on stderr (a value is never passed on unchecked)."""
    value = (value or "").strip()
    if not value:
        return "matrix"
    if OWNER_TARGET.fullmatch(value):
        return value
    log("IRIS_OWNER_TARGET / --owner-target is not a valid target, using matrix")
    return "matrix"


def post(cfg, text):
    """Send `text` to the owner target with the matrix client; a LearnError on failure."""
    target = cfg.owner_target or "matrix"
    if target == "matrix":
        try:
            room = (pathlib.Path(cfg.data_dir) / "voice-notes-room").read_text().strip()
        except OSError as e:
            raise LearnError(f"no voice notes room ({type(e).__name__})") from e
        target = f"matrix:{room}"
    try:
        # The report quotes what was heard, so it goes on stdin and is posted as it is: a
        # MEDIA: line in it uploads nothing, a leading dash is no option (--text-only -).
        r = subprocess.run(
            [cfg.matrix_send, "-q", "--to", target, "--text-only", "-"],
            input=text,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        raise LearnError(f"post failed ({type(e).__name__})") from e
    if r.returncode:
        raise LearnError(f"post failed (exit {r.returncode})")


# ---- command line --------------------------------------------------------------------------


def run_weekly(cfg, args, now_ms):
    """mine, pairs, propose, apply and report; posted when asked. Returns the report text."""
    intents = load_intents(cfg.relay_dir, cfg.data_dir)
    rows = mine(cfg, args.days, now_ms)
    proposals = propose(find_pairs(rows, intents), intents)
    today = today_of(now_ms)
    applied = apply_proposals(cfg, intents, proposals, args.min_count, False, today)
    text = report(cfg, rows, applied, args.days, today)
    if args.post:
        post(cfg, text)
    return text


def print_jsonl(items, out=None):
    """Print `items` as JSON lines, or write them to `out`."""
    if out:
        write_rows(out, items)
        return
    for item in items:
        print(json.dumps(item, ensure_ascii=False))


def today_of(now_ms):
    """The ISO date of the unix ms `now_ms` in local time."""
    return (
        datetime.datetime.fromtimestamp(now_ms / 1000).astimezone().date().isoformat()
    )


def cmd_apply(args, cfg, intents, pairs, today):
    """apply: add the proposals seen often enough and print each."""
    proposals = propose(pairs, intents)
    added = apply_proposals(
        cfg, intents, proposals, args.min_count, args.dry_run, today
    )
    prefix = "would add" if args.dry_run else "added"
    for e in added:
        print(f'{prefix}: "{e["heard"]}" -> "{e["to"]}" (seen {e["count"]} times)')
    log(f"{len(added)} entries, {prefix} above")
    return 0


def cmd_forget(args, cfg, intents):
    """forget: remove one learned entry; 1 when there is none."""
    gone = forget(cfg, intents, args.heard)
    print("removed" if gone else "no such entry")
    return 0 if gone else 1


def cmd_rows(args, cfg, now_ms):
    """pairs, propose, apply and report: the commands that start from a rows file."""
    intents = load_intents(cfg.relay_dir, cfg.data_dir)
    rows = load_rows(args.rows)
    pairs = find_pairs(rows, intents)
    today = today_of(now_ms)
    if args.cmd == "pairs":
        print_jsonl(pairs)
    elif args.cmd == "propose":
        print_jsonl(propose(pairs, intents))
    elif args.cmd == "apply":
        return cmd_apply(args, cfg, intents, pairs, today)
    else:
        print(report(cfg, rows, [], args.days, today))
    return 0


def dispatch(args, cfg):
    """Run the subcommand in `args`; the process exit code."""
    now_ms = args.now_ms or int(time.time() * 1000)
    if args.cmd == "weekly":
        print(run_weekly(cfg, args, now_ms))
        return 0
    if args.cmd == "mine":
        rows = mine(cfg, args.days, now_ms)
        print_jsonl(rows, args.out)
        log(f"{len(rows)} sessions")
        return 0
    if args.cmd == "forget":
        return cmd_forget(args, cfg, load_intents(cfg.relay_dir, cfg.data_dir))
    return cmd_rows(args, cfg, now_ms)


def path_flags():
    """The parent parser with the path and tool flags every subcommand takes."""
    paths = argparse.ArgumentParser(add_help=False)
    home = str(HOME)
    paths.add_argument(
        "--data-dir",
        default=os.environ.get("IRIS_DATA_DIR", home + "/.local/share/iris"),
        help="the Iris data dir (env IRIS_DATA_DIR)",
    )
    paths.add_argument(
        "--hermes-state",
        default=os.environ.get("HERMES_STATE", home + "/.hermes/state.db"),
        help="Hermes's SQLite database, opened read-only (env HERMES_STATE)",
    )
    paths.add_argument(
        "--relay-dir",
        default=os.environ.get("IRIS_RELAY_DIR", home + "/.local/bin"),
        help="where iris_intents.py lives (env IRIS_RELAY_DIR)",
    )
    paths.add_argument(
        "--journalctl",
        default=os.environ.get("IRIS_JOURNALCTL", "journalctl"),
        help="the journalctl binary (env IRIS_JOURNALCTL)",
    )
    paths.add_argument(
        "--matrix-send",
        default=os.environ.get(
            "IRIS_MATRIX_SEND", home + "/.local/bin/iris-matrix-send"
        ),
        help="the Matrix client for --post (env IRIS_MATRIX_SEND)",
    )
    paths.add_argument(
        "--owner-target",
        default=os.environ.get("IRIS_OWNER_TARGET", ""),
        help="where --post sends the report: matrix (the voice notes room, the default), "
        "push (the Hermes app) or another gateway platform, <platform>[:<chat_id>] "
        "(env IRIS_OWNER_TARGET)",
    )
    paths.add_argument(
        "--now-ms", type=int, default=0, help="the clock in unix ms (tests)"
    )
    return paths


def build_parser():
    paths = path_flags()
    parser = argparse.ArgumentParser(
        prog="iris-learn", description=__doc__.split("\n\n")[0]
    )
    sub = parser.add_subparsers(dest="cmd", required=True)
    mine_p = sub.add_parser(
        "mine", parents=[paths], help="one row per session in the window"
    )
    mine_p.add_argument("--days", type=float, default=7)
    mine_p.add_argument(
        "--out", help="write the rows here (JSON lines) instead of stdout"
    )
    for name, text in (
        ("pairs", "repair pairs from the rows"),
        ("propose", "proposed learned aliases from the rows"),
        ("apply", "add the proposals seen often enough to aliases.learned.json"),
        ("report", "the plain-text weekly report for the rows"),
    ):
        p = sub.add_parser(name, parents=[paths], help=text)
        p.add_argument("--rows", required=True, help="the rows file written by mine")
        p.add_argument(
            "--days", type=float, default=7, help="the window the rows cover"
        )
        p.add_argument("--min-count", type=int, default=2)
        p.add_argument("--dry-run", action="store_true", help="show what would change")
    forget_p = sub.add_parser(
        "forget", parents=[paths], help="remove one learned entry"
    )
    forget_p.add_argument("heard", help="the entry's heard text")
    weekly_p = sub.add_parser("weekly", parents=[paths], help="the whole weekly job")
    weekly_p.add_argument("--days", type=float, default=7)
    weekly_p.add_argument("--min-count", type=int, default=2)
    weekly_p.add_argument(
        "--post", action="store_true", help="send the report to the owner target"
    )
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    cfg = Config(
        pathlib.Path(args.data_dir),
        pathlib.Path(args.hermes_state),
        pathlib.Path(args.relay_dir),
        args.journalctl,
        args.matrix_send,
        owner_target_of(args.owner_target),
    )
    try:
        return dispatch(args, cfg)
    except (LearnError, OSError, ValueError, sqlite3.Error) as e:
        detail = str(e) if isinstance(e, LearnError) else type(e).__name__
        log(f"failed: {detail}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
