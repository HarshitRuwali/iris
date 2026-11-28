#!/usr/bin/env python3
"""Score a replayed take (tools/voice-eval/replay.sh) against its ground-truth script.

    python3 -I tools/voice-eval/score.py <script.jsonl> <outdir>

Reads `<outdir>/events.log` (and `<outdir>/spool/*.json` when present), aligns what the
listener heard to the script lines in order, and prints a summary and a per-line table. It
also writes `<outdir>/score.json` (mode 0600). Standard library only; it reads nothing but
the two inputs and the relay's `iris_intents.py`, and prints nothing but transcripts and
counts (no environment, no paths beyond the two arguments).

Script format: one JSON object per line,
    {"id": 1, "kind": "talk|command|question|hinglish|mention", "text": "...",
     "cmd": "the command part (addressing kinds)", "expect": "<intent>|model|no_wake",
     "ideal": "<intent> (optional)"}
`command`, `question` and `hinglish` lines address Iris and should wake; `talk` and `mention`
lines must not. A `[wait one second]` style marker in `text` is a pause, not a word.

Method. The listener's per-utterance events (`ignored` with text, `WAKE`, `COMMAND`, `HEARD`)
are the hypothesis units; a `SESSION` line closes the units since the last one and gives the
text the relay would receive. All unit words are aligned to all script words with one
word-level edit-distance alignment, so a re-read line (a stumble, then the whole line) costs
nothing: a unit with no aligned word is an extra, listed apart and left out of the WER.
"""

import argparse
import json
import math
import os
import re
import sys
from array import array
from collections import Counter
from pathlib import Path

ADDRESSING = ("command", "question", "hinglish")
KINDS = ADDRESSING + ("talk", "mention")
REQUIRED = ("id", "kind", "text", "expect")
NO_WAKE = "no_wake"
FOLLOW_S = (
    8.0  # the listener's default follow window: a bare wake's command comes within it
)
ATTACH_SHARE = (
    0.25  # a unit belongs to a line that holds at least this share of its words
)
GAP, SUB, SUB_OPTIONAL = 2, 2, 3  # alignment costs; see align()

EVENT = re.compile(r"^t=(\d+(?:\.\d+)?) (\S+)(.*)$")
QUOTED = re.compile(r'(?:text|command)=("(?:[^"\\]|\\.)*")')
ESCAPE = re.compile(r"\\(u\{[0-9a-fA-F]+\}|.)")
MARKER = re.compile(r"\[[^\]]*\]")
RUST_ESCAPES = {"n": "\n", "r": "\r", "t": "\t", "0": "\0"}
ONES = [
    "zero",
    "one",
    "two",
    "three",
    "four",
    "five",
    "six",
    "seven",
    "eight",
    "nine",
    "ten",
    "eleven",
    "twelve",
    "thirteen",
    "fourteen",
    "fifteen",
    "sixteen",
    "seventeen",
    "eighteen",
    "nineteen",
]
TENS = [
    "_",
    "_",
    "twenty",
    "thirty",
    "forty",
    "fifty",
    "sixty",
    "seventy",
    "eighty",
    "ninety",
]


class InputError(Exception):
    """A script or take the scorer cannot use; the message says what to fix."""


def load_intents():
    """The relay's `iris_intents` module, read from this checkout."""
    here = Path(__file__).resolve().parent
    relay = here.parent.parent / "services" / "iris-voice-relay"
    if not (relay / "iris_intents.py").is_file():
        raise InputError(f"cannot find {relay}/iris_intents.py")
    sys.path.insert(0, str(relay))
    import iris_intents

    return iris_intents


# ---- text -----------------------------------------------------------------------------


def unescape(quoted):
    """The string a Rust `{:?}` wrote, without its quotes."""

    def one(m):
        g = m.group(1)
        if g.startswith("u{"):
            return chr(int(g[2:-1], 16))
        return RUST_ESCAPES.get(g, g)

    return ESCAPE.sub(one, quoted[1:-1])


def number_words(n):
    """English words for 0 to 99, else the digits."""
    if n < 20:
        return ONES[n]
    if n < 100:
        tens, ones = divmod(n, 10)
        return TENS[tens] + (" " + ONES[ones] if ones else "")
    return str(n)


def words(text):
    """Normalised words: lower case, no punctuation or apostrophes, digits spelled out."""
    t = MARKER.sub(" ", text).lower().replace("\u2019", "'").replace("'", "")
    t = re.sub(r"[^\w\s]|_", " ", t)
    out = []
    for w in t.split():
        out.extend(number_words(int(w)).split() if w.isdigit() else [w])
    return out


def edit_distance(a, b):
    """Word-level Levenshtein distance."""
    prev = list(range(len(b) + 1))
    for i, x in enumerate(a, 1):
        cur = [i]
        for j, y in enumerate(b, 1):
            cur.append(min(prev[j - 1] + (x != y), prev[j] + 1, cur[j - 1] + 1))
        prev = cur
    return prev[-1]


# ---- the script -----------------------------------------------------------------------


def parse_script_line(raw, where):
    """One validated script line; raises InputError naming `where`."""
    try:
        d = json.loads(raw)
    except ValueError as e:
        raise InputError(f"{where}: not JSON ({e})") from None
    if not isinstance(d, dict):
        raise InputError(f"{where}: not a JSON object")
    for key in REQUIRED:
        if key not in d:
            raise InputError(f"{where}: missing key {key!r}")
    if d["kind"] not in KINDS:
        raise InputError(f"{where}: kind {d['kind']!r} is not one of {KINDS}")
    check_expect(d, where)
    d["addressing"] = d["kind"] in ADDRESSING
    d["cmd"] = d.get("cmd") or d["text"]
    return d


def check_expect(d, where):
    """`no_wake` goes with the quiet kinds and only with them."""
    if d["kind"] in ADDRESSING and d["expect"] == NO_WAKE:
        raise InputError(f"{where}: a {d['kind']} line needs an intent or 'model'")
    if d["kind"] not in ADDRESSING and d["expect"] != NO_WAKE:
        raise InputError(f"{where}: a {d['kind']} line must expect {NO_WAKE!r}")


def load_script(path):
    """The script lines, validated; raises InputError naming the line that is wrong."""
    lines, seen = [], set()
    for no, raw in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), 1):
        if not raw.strip():
            continue
        d = parse_script_line(raw, f"{path}:{no}")
        if d["id"] in seen:
            raise InputError(f"{path}:{no}: duplicate id {d['id']!r}")
        seen.add(d["id"])
        lines.append(d)
    if not lines:
        raise InputError(f"{path}: no script lines")
    return lines


# ---- the listener's events ------------------------------------------------------------


def quoted_after(rest):
    """(text, the rest of the line after it) of the first text= or command= field."""
    m = QUOTED.search(rest)
    if not m:
        return None, rest
    return unescape(m.group(1)), rest[m.end() :]


def add_unit(state, t, kind, text, bare=False):
    """Record one utterance; a wake or follow-up also joins the session still open."""
    unit = {"t": t, "kind": kind, "text": text, "bare": bare, "session": None}
    state["units"].append(unit)
    if kind in ("wake", "command"):
        state["pending"].append(len(state["units"]) - 1)


def ev_kws(state, t, rest):
    state["info"]["kws"] += 1


def ev_ignored(state, t, rest):
    text, _ = quoted_after(rest)
    if text is None:
        state["info"]["ignored_without_text"] += 1
    else:
        add_unit(state, t, "ignored", text)


def ev_wake(state, t, rest):
    text, _ = quoted_after(rest)
    add_unit(state, t, "wake", text or "", bare=text is None)


def ev_command(state, t, rest):
    text, _ = quoted_after(rest)
    add_unit(state, t, "command", text or "")


def ev_heard(state, t, rest):
    text, _ = quoted_after(rest)
    add_unit(state, t, "heard", text or "")


def ev_session(state, t, rest):
    """A SESSION line: it closes the wake and follow-up units since the last one."""
    text, tail = quoted_after(rest)
    origin = re.search(r"origin=(\w+)", tail)
    session = {
        "t": t,
        "text": text or "",
        "origin": origin.group(1) if origin else "wake",
        "bare": " bare=yes" in tail,
        "units": state["pending"][:],
    }
    for u in state["pending"]:
        state["units"][u]["session"] = len(state["sessions"])
    state["sessions"].append(session)
    state["pending"].clear()


EVENTS = {
    "KWS": ev_kws,
    "ignored": ev_ignored,
    "WAKE": ev_wake,
    "COMMAND": ev_command,
    "HEARD": ev_heard,
    "SESSION": ev_session,
}


def parse_events(path):
    """(units, sessions, info) from an events.log."""
    state = {"units": [], "sessions": [], "pending": [], "info": Counter()}
    for raw in Path(path).read_text(encoding="utf-8", errors="replace").splitlines():
        m = EVENT.match(raw)
        handler = EVENTS.get(m.group(2)) if m else None
        if handler:
            handler(state, float(m.group(1)), m.group(3))
    return state["units"], state["sessions"], state["info"]


def read_json(path):
    """The JSON in a file, or None when it is not valid JSON."""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        entry = None
    return entry


def load_spool(outdir):
    """The listener's spool json files, oldest first (unreadable ones left out)."""
    found = [read_json(p) for p in sorted(Path(outdir, "spool").glob("*.json"))]
    return [e for e in found if isinstance(e, dict)]


def spool_index(queue, session):
    """Index in `queue` of the spool entry written for `session`, or None."""
    for k, entry in enumerate(queue):
        if (
            entry.get("text") == session["text"]
            and entry.get("origin") == session["origin"]
        ):
            return k
    return None


def attach_spool(sessions, spool):
    """Give each session the `intent` and `wake` the listener wrote for it, in order."""
    queue = list(spool)
    for s in sessions:
        k = spool_index(queue, s)
        if k is None:
            continue
        intent = queue[k].get("intent")
        s["listener_intent"] = intent.get("name") if isinstance(intent, dict) else None
        s["listener_wake"] = queue[k].get("wake")
        del queue[: k + 1]


# ---- alignment ------------------------------------------------------------------------


def fill_matrix(ref, hyp, optional):
    """The edit-cost matrix, one row per reference word."""
    skip = [0 if o else GAP for o in optional]
    sub = [SUB_OPTIONAL if o else SUB for o in optional]
    rows = [array("I", range(0, GAP * len(hyp) + 1, GAP))]
    for i in range(1, len(ref) + 1):
        prev = rows[-1]
        cur = array("I", [prev[0] + skip[i - 1]]) + array("I", [0]) * len(hyp)
        for j in range(1, len(hyp) + 1):
            diag = prev[j - 1] + (0 if ref[i - 1] == hyp[j - 1] else sub[i - 1])
            cur[j] = min(diag, prev[j] + skip[i - 1], cur[j - 1] + GAP)
        rows.append(cur)
    return rows, skip, sub


def trace_step(model, i, j):
    """The operation that ends the best alignment of ref[:i] and hyp[:j]."""
    rows, ref, hyp, skip, sub = model
    d = rows[i][j]
    if i > 0 and j > 0:
        cost = 0 if ref[i - 1] == hyp[j - 1] else sub[i - 1]
        if d == rows[i - 1][j - 1] + cost:
            return ("=" if cost == 0 else "S", i - 1, j - 1)
    if i > 0 and d == rows[i - 1][j] + skip[i - 1]:
        return ("D", i - 1, None)
    return ("I", None, j - 1)


def align(ref, hyp, optional):
    """Operations that turn `ref` into `hyp`: ('=' or 'S', ref idx, hyp idx), ('D', ref idx,
    None) or ('I', None, hyp idx), in order. `optional[i]` marks a reference word the
    listener need not print (the words before and after the command part of an addressing
    line): deleting it is free and substituting it costs more than a gap, so a stumble
    before a command is never matched to "Iris". Gaps and substitutions cost 2, a match
    costs 0; on a tie a match is preferred to a gap, so a line read twice aligns its last,
    whole copy."""
    rows, skip, sub = fill_matrix(ref, hyp, optional)
    model = (rows, ref, hyp, skip, sub)
    ops, i, j = [], len(ref), len(hyp)
    while i > 0 or j > 0:
        op = trace_step(model, i, j)
        ops.append(op)
        i = i - 1 if op[1] is not None else i
        j = j - 1 if op[2] is not None else j
    ops.reverse()
    return ops


def find_run(text, cmd):
    """Start index of the word list `cmd` inside `text`, or -1."""
    for start in range(len(text) - len(cmd) + 1):
        if text[start : start + len(cmd)] == cmd:
            return start
    return -1


def reference_words(line):
    """[(word, optional)] for a script line. For an addressing line the words outside the
    command part are optional (the listener drops what comes before a leading wake phrase)."""
    text = words(line["text"])
    cmd = words(line["cmd"])
    start = find_run(text, cmd) if line["addressing"] and cmd else -1
    if start < 0:
        return [(w, False) for w in text]
    return [(w, not start <= i < start + len(cmd)) for i, w in enumerate(text)]


def tally(ops, ref, hyp):
    """Per hypothesis unit, the script lines its words aligned to; per script line, the
    (hyp position, word) pairs aligned to it; and the (hyp position, unit) of insertions."""
    hits = Counter()
    placed = {}
    inserted = []
    for op, i, j in ops:
        if op == "I":
            inserted.append((j, hyp[j][1]))
        elif op != "D":
            hits[(hyp[j][1], ref[i][1])] += 1
            placed.setdefault(ref[i][1], []).append((j, hyp[j][0]))
    return hits, placed, inserted


def holders(counts, primary, need):
    """The lines of one unit's `counts` that hold `need` of its words, and its primary."""
    return [k for k, n in counts.items() if k == primary or n >= need]


def attach_units(hits, hyp, n_units):
    """({unit: primary line}, {line: [units]}): a unit belongs to the line holding most of
    its words and to any other holding at least ATTACH_SHARE of them."""
    per_unit = [Counter() for _ in range(n_units)]
    for (u, k), n in hits.items():
        per_unit[u][k] = n
    size = Counter(u for _, u in hyp)
    primary, attached = {}, {}
    for u, c in enumerate(per_unit):
        if not c:
            continue
        primary[u] = max(c, key=lambda k: (c[k], -k))
        need = max(1, math.ceil(ATTACH_SHARE * size[u]))
        for k in holders(c, primary[u], need):
            attached.setdefault(k, []).append(u)
    return primary, attached


def next_worded(units, u, primary):
    """The nearest later unit with aligned words that follows unit `u` within the follow
    window, or None."""
    for v in range(u + 1, len(units)):
        if units[v]["t"] - units[u]["t"] > FOLLOW_S:
            return None
        if v in primary:
            return v
    return None


def place_empty_wakes(units, attached, primary):
    """A bare wake has no words: it belongs to the line of the next unit that has, if that
    comes within the follow window."""
    for u, unit in enumerate(units):
        if unit["kind"] != "wake" or words(unit["text"]):
            continue
        v = next_worded(units, u, primary)
        if v is not None:
            attached.setdefault(primary[v], []).append(u)
    for line in attached.values():
        line.sort()


def align_units(lines, units):
    """Align every unit word to every script word. Returns the units attached to each
    line, the hypothesis words charged to each line, and the units that fit no line."""
    ref, optional = [], []
    for k, line in enumerate(lines):
        for w, opt in reference_words(line):
            ref.append((w, k))
            optional.append(opt)
    hyp = [(w, u) for u, unit in enumerate(units) for w in words(unit["text"])]
    ops = align([w for w, _ in ref], [w for w, _ in hyp], optional)
    hits, placed, inserted = tally(ops, ref, hyp)
    primary, attached = attach_units(hits, hyp, len(units))
    for j, u in inserted:
        if u in primary:
            placed.setdefault(primary[u], []).append((j, hyp[j][0]))
    place_empty_wakes(units, attached, primary)
    extras = [
        u for u, unit in enumerate(units) if words(unit["text"]) and u not in primary
    ]
    return attached, placed, extras


# ---- per-line results -----------------------------------------------------------------


def wake_stray(units, attached):
    """Wake units that belong to no script line (a stumble before a re-read)."""
    used = {u for line in attached.values() for u in line}
    return [
        u for u, unit in enumerate(units) if unit["kind"] == "wake" and u not in used
    ]


def outcome_of(units, mine):
    """woke, followed, heard, ignored or missing, by the strongest unit attached."""
    kinds = {units[u]["kind"] for u in mine}
    for kind, label in (("wake", "woke"), ("command", "followed"), ("heard", "heard")):
        if kind in kinds:
            return label
    return "ignored" if kinds else "missing"


def session_for(mine, units, sessions):
    """(text, origin, session index) the relay would get for a woken line, or None when
    the listener never closed that session."""
    for u in mine:
        unit = units[u]
        if unit["kind"] not in ("wake", "command", "heard") or not words(unit["text"]):
            continue
        if unit["kind"] == "heard":
            return unit["text"], "heard", None
        s = unit["session"]
        return None if s is None else (sessions[s]["text"], sessions[s]["origin"], s)
    return ("", "wake", None)


def resolve_intent(intents, text, origin):
    """What the relay does with a session: an intent name, or 'model' (it goes to Hermes)."""
    if not words(text):
        return "none"
    hit = intents.match(text, origin)
    if hit is not None and intents.allowed(hit, origin):
        return hit.name
    return "model"


def line_wer(line, outcome, hyp_words):
    """(errors, reference word count): a woken line is judged against the command part or the
    whole text, whichever the listener's words fit better (a name inside a sentence makes the
    listener keep the whole sentence)."""
    refs = [words(line["text"])]
    if outcome == "woke" and line["addressing"]:
        refs.append(words(line["cmd"]))
    best = min(refs, key=lambda r: edit_distance(r, hyp_words))
    return edit_distance(best, hyp_words), len(best)


def fill_intent(row, line, mine, ctx):
    """The intent the relay's matcher gives the session of a woken addressing line."""
    units, sessions = ctx["units"], ctx["sessions"]
    found = session_for(mine, units, sessions)
    if found is None:
        row["got"] = "no_session"
    else:
        text, origin, s = found
        row["session_text"], row["origin"] = text, origin
        row["got"] = resolve_intent(ctx["intents"], text, origin)
        if s is not None:
            row["listener_intent"] = sessions[s].get("listener_intent")
            row["merged"] = any(u not in mine for u in sessions[s]["units"])
    row["intent_ok"] = row["got"] == line["expect"]
    if line.get("ideal"):
        row["ideal_ok"] = row["got"] == line["ideal"]


def build_row(line, k, ctx):
    """The per-line result."""
    units = ctx["units"]
    mine = ctx["attached"].get(k, [])
    outcome = outcome_of(units, mine)
    hyp_words = [w for _, w in sorted(ctx["placed"].get(k, []))]
    errors, ref_n = line_wer(line, outcome, hyp_words)
    spoken = [units[u]["text"].strip() for u in mine]
    row = {
        "id": line["id"],
        "kind": line["kind"],
        "expect": line["expect"],
        "ideal": line.get("ideal"),
        "outcome": outcome,
        "heard": " ".join(t for t in spoken if t),
        "t": units[mine[0]]["t"] if mine else None,
        "wer_errors": errors,
        "wer_words": ref_n,
        "got": None,
        "intent_ok": None,
        "ideal_ok": None,
        "session_text": None,
        "origin": None,
        "merged": False,
    }
    if outcome == "woke" and line["addressing"]:
        fill_intent(row, line, mine, ctx)
    return row


# ---- the summary ----------------------------------------------------------------------


def ratio(num, den):
    """num/den rounded to 4 places, or None for an empty denominator."""
    return round(num / den, 4) if den else None


def wer_block(rows):
    """Errors, reference words and WER over `rows`."""
    errors = sum(r["wer_errors"] for r in rows)
    n = sum(r["wer_words"] for r in rows)
    return {
        "lines": len(rows),
        "errors": errors,
        "ref_words": n,
        "wer": ratio(errors, n),
    }


def wake_block(addr):
    """Wake recall over the addressing lines."""
    woke = [r for r in addr if r["outcome"] == "woke"]
    return {
        "addressing": len(addr),
        "woke": len(woke),
        "recall": ratio(len(woke), len(addr)),
        "missed": [r["id"] for r in addr if r["outcome"] != "woke"],
    }


def false_block(quiet, strays):
    """False wakes over the talk and mention lines."""
    false = [r for r in quiet if r["outcome"] == "woke"]
    by_kind = {}
    for kind in ("talk", "mention"):
        of_kind = [r for r in quiet if r["kind"] == kind]
        by_kind[kind] = {
            "lines": len(of_kind),
            "count": sum(1 for r in of_kind if r["outcome"] == "woke"),
        }
    return {
        "lines": len(quiet),
        "count": len(false),
        "rate": ratio(len(false), len(quiet)),
        "by_kind": by_kind,
        "ids": [r["id"] for r in false],
        "leaked_follow_or_heard": [
            r["id"] for r in quiet if r["outcome"] in ("followed", "heard")
        ],
        "stray_wake_units": len(strays),
    }


def intent_block(addr):
    """Intent accuracy over the woken addressing lines."""
    scored = [r for r in addr if r["intent_ok"] is not None]
    ideal = [r for r in addr if r["ideal_ok"] is not None]
    right = sum(r["intent_ok"] for r in scored)
    wrong = [r for r in scored if not r["intent_ok"]]
    return {
        "scored": len(scored),
        "correct": right,
        "accuracy": ratio(right, len(scored)),
        "end_to_end": ratio(right, len(addr)),
        "ideal_scored": len(ideal),
        "ideal_correct": sum(r["ideal_ok"] for r in ideal),
        "wrong": [
            {
                "id": r["id"],
                "expect": r["expect"],
                "got": r["got"],
                "text": r["session_text"],
            }
            for r in wrong
        ],
    }


def summarise(rows, extras, strays, ctx):
    """The score.json body, from the per-line rows."""
    addr = [r for r in rows if r["kind"] in ADDRESSING]
    quiet = [r for r in rows if r["kind"] not in ADDRESSING]
    units = ctx["units"]
    return {
        "lines": len(rows),
        "units": len(units),
        "sessions": len(ctx["sessions"]),
        "wake": wake_block(addr),
        "false_wakes": false_block(quiet, strays),
        "intent": intent_block(addr),
        "wer": {
            "overall": wer_block(rows),
            "by_kind": {
                k: wer_block([r for r in rows if r["kind"] == k]) for k in KINDS
            },
        },
        "extra_units": [
            {"t": units[u]["t"], "kind": units[u]["kind"], "text": units[u]["text"]}
            for u in extras
        ],
        "info": dict(ctx["info"]),
        "rows": rows,
    }


def score(script_path, outdir, intents=None):
    """The full result dict for a script and a replay output directory."""
    events = Path(outdir, "events.log")
    if not events.is_file():
        raise InputError(f"{events} not found (run replay.sh first)")
    lines = load_script(script_path)
    units, sessions, info = parse_events(events)
    if not any(u["kind"] == "ignored" for u in units) and info["ignored_without_text"]:
        raise InputError(
            "events.log has no ignored text: replay with WAKE_DEBUG=1 (replay.sh does)"
        )
    if not units:
        raise InputError("events.log holds no utterance events")
    attach_spool(sessions, load_spool(outdir))
    attached, placed, extras = align_units(lines, units)
    ctx = {
        "units": units,
        "sessions": sessions,
        "info": info,
        "intents": intents or load_intents(),
        "attached": attached,
        "placed": placed,
    }
    rows = [build_row(line, k, ctx) for k, line in enumerate(lines)]
    return summarise(rows, extras, wake_stray(units, attached), ctx)


# ---- output ---------------------------------------------------------------------------


def pct(x):
    """A ratio as a percentage string."""
    return "n/a" if x is None else f"{100 * x:.1f}%"


def clip(text, width):
    """`text` cut to `width` characters."""
    text = text or ""
    return text if len(text) <= width else text[: width - 1] + "~"


def wake_lines(res):
    """Summary lines for wake recall and false wakes."""
    w, f = res["wake"], res["false_wakes"]
    out = [f"wake recall      {w['woke']}/{w['addressing']} ({pct(w['recall'])})"]
    if w["missed"]:
        out.append(f"  missed wakes:  {w['missed']}")
    out.append(f"false wakes      {f['count']}/{f['lines']} ({pct(f['rate'])})")
    out += [f"  {k:8} {c['count']}/{c['lines']}" for k, c in f["by_kind"].items()]
    if f["ids"]:
        out.append(f"  false wake lines: {f['ids']}")
    if f["leaked_follow_or_heard"]:
        out.append(
            f"  quiet lines taken as follow-up or heard: {f['leaked_follow_or_heard']}"
        )
    return out


def intent_lines(res):
    """Summary lines for intent accuracy."""
    i = res["intent"]
    out = [
        f"intent accuracy  {i['correct']}/{i['scored']} of woken lines ({pct(i['accuracy'])})",
        f"  end to end     {pct(i['end_to_end'])} of all addressing lines",
    ]
    if i["ideal_scored"]:
        out.append(f"  ideal reached  {i['ideal_correct']}/{i['ideal_scored']}")
    for w in i["wrong"]:
        out.append(
            f"  wrong: line {w['id']} expected {w['expect']}, got {w['got']} for {w['text']!r}"
        )
    return out


def wer_lines(res):
    """Summary lines for WER and the extra utterances."""
    o = res["wer"]["overall"]
    out = [
        f"WER overall      {pct(o['wer'])} ({o['errors']} errors / {o['ref_words']} words)"
    ]
    for kind, b in res["wer"]["by_kind"].items():
        if b["lines"]:
            out.append(
                f"  {kind:8} {pct(b['wer'])} ({b['errors']}/{b['ref_words']}, {b['lines']} lines)"
            )
    extra = res["extra_units"]
    if extra:
        out.append(
            f"extra utterances (re-reads, stumbles; not in the WER): {len(extra)}"
        )
        out += [f"  t={e['t']:.1f} {e['kind']}: {clip(e['text'], 70)!r}" for e in extra]
    if res["false_wakes"]["stray_wake_units"]:
        out.append(
            f"wake events that belong to no line: {res['false_wakes']['stray_wake_units']}"
        )
    return out


def table_lines(rows):
    """The per-line table."""
    out = [
        "",
        f"{'id':>3} {'kind':8} {'outcome':8} {'expect':12} {'got':12} {'wer':>7}  heard",
    ]
    for r in rows:
        wer = f"{r['wer_errors']}/{r['wer_words']}"
        mark = "" if r["intent_ok"] in (None, True) else " !"
        out.append(
            f"{r['id']:>3} {r['kind']:8} {r['outcome']:8} {r['expect']:12} {r['got'] or '-':12} "
            f"{wer:>7}  {clip(r['heard'], 60)}{mark}"
        )
    return out


def report(res):
    """The whole human report as lines."""
    head = (
        f"lines {res['lines']}, utterances {res['units']}, sessions {res['sessions']}"
    )
    return (
        [head]
        + wake_lines(res)
        + intent_lines(res)
        + wer_lines(res)
        + table_lines(res["rows"])
    )


def write_json(outdir, res):
    """score.json in `outdir`, readable by the owner only."""
    path = Path(outdir, "score.json")
    path.touch(mode=0o600, exist_ok=True)
    os.chmod(path, 0o600)
    path.write_text(
        json.dumps(res, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    return path


def main(argv=None):
    """Command line entry point; returns the exit status."""
    ap = argparse.ArgumentParser(
        description="Score a replayed take against a ground-truth script.",
        epilog="Run tools/voice-eval/replay.sh first. Writes <outdir>/score.json.",
    )
    ap.add_argument("script", help="ground-truth script, JSONL")
    ap.add_argument("outdir", help="replay.sh output directory (events.log, spool/)")
    args = ap.parse_args(argv)
    try:
        res = score(args.script, args.outdir)
    except (InputError, OSError) as e:
        sys.stderr.write(f"score.py: {e}\n")
        return 2
    sys.stdout.write(
        "\n".join(report(res)) + f"\n\nwrote {write_json(args.outdir, res)}\n"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
