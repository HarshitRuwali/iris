#!/usr/bin/env python3
"""Replay past requests through the fast tier's old and new repair prompt, against the local
model only, and write a private report.

Usage:
  python3 -I tools/voice-eval/repair_eval.py [--notes DIR] [--out DIR] [--limit N]
                                             [--origins wake,follow] [--context-dir DIR]
                                             [--url URL] [--timeout S] [--dry-run]

Each request is a session json the relay moved to voice-notes (`text`, `origin`; test
sessions are skipped). For each one the tool asks the model twice, with the relay's own
prompt code:

  old  the prompt as it was before the repair got context: names in the prompt, nothing else
  new  the same prompt plus the reference block (iris_repair.Context): the owner's vocabulary
       now (T3 projects and threads, lamp looks and party modes, learned phrases, the place)
       and, as "He said" lines, the requests of the 15 minutes before it (the session jsons
       keep no replies)

and judges each repair with the relay's cap (repaired_text): accepted, or discarded.

Local only. The model is the fast tier's, at IRIS_FAST_URL (or --url); a URL whose host is a
hosted service is refused, and nothing else is contacted. The transcripts are his voice: the
report goes under ~/.local/share/iris/eval/ (directory 0700, files 0600) and nowhere else, never
the repository. The tool prints counts and file names, never a transcript. `--dry-run` builds
every prompt and calls no model. Run it with the desk quiet and `--limit` small: the model is
shared with the voice loop.

The vocabulary is the one of today, not the one of the day a request was said, and the player's
tracks are left out; both make the new column a little unlike what the live relay saw.

Output (in --out, default ~/.local/share/iris/eval/repair-<UTC time>):
  report.jsonl   one object per request: file, origin, raw, and for old and new: route, repair,
                 accepted (the cap let it stand), widened (only the vocabulary rule did)
  summary.json   the counts
"""

import argparse
import contextlib
import importlib.util
import json
import os
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
RELAY_DIR = REPO / "services" / "iris-voice-relay"
HOSTED = (
    "openai.com",
    "anthropic.com",
    "googleapis.com",
    "azure.com",
    "mistral.ai",
    "cohere.ai",
)
BEFORE_S = 900  # earlier requests this recent are given as context
BEFORE_MAX = 3
CALL_TIMEOUT_S = 60.0


class EvalError(Exception):
    """A usage or input problem, reported without a traceback."""


def load(name):
    """A module of the relay directory, loaded by path. The relay reads its settings from
    the environment when it is imported, so its data directory is a throwaway one."""
    spec = importlib.util.spec_from_file_location(name, RELAY_DIR / (name + ".py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def load_relay():
    os.environ["IRIS_DATA_DIR"] = tempfile.mkdtemp(prefix="repair-eval-")
    sys.path.insert(0, str(RELAY_DIR))
    relay = load("iris_voice_relay")
    relay.log = lambda *_: None
    return relay


def check_url(url):
    """`url` when it is an http(s) URL of a local or private model server, else EvalError."""
    parts = urllib.parse.urlsplit(url or "")
    host = (parts.hostname or "").lower()
    if parts.scheme not in ("http", "https") or not host:
        raise EvalError(
            "the fast tier's URL is not an http(s) URL (set IRIS_FAST_URL or --url)"
        )
    if any(host == h or host.endswith("." + h) for h in HOSTED):
        raise EvalError(
            "refusing a hosted service: the transcripts stay on this network"
        )
    return url


def read_requests(notes, origins):
    """The (file name, text, origin, time) of every usable session json in `notes`, oldest
    first: a real (non-test) session of one of `origins` with some words. A file that cannot
    be read is skipped."""
    out = []
    for path in sorted(Path(notes).glob("*.json")):
        d = read_json(path)
        text = d.get("text") if isinstance(d, dict) else None
        if not isinstance(text, str) or not text.strip() or d.get("test"):
            continue
        if d.get("origin") not in origins:
            continue
        stamp = path.stem
        when = int(stamp) / 1000 if stamp.isdigit() and len(stamp) >= 12 else 0.0
        out.append((path.name, " ".join(text.split()), d["origin"], when))
    return out


def read_json(path):
    """The JSON in the file `path`, None when it cannot be read (a half-written session)."""
    with contextlib.suppress(OSError, ValueError):
        return json.loads(Path(path).read_text(encoding="utf-8"))
    return None


def earlier_lines(requests, i):
    """ "He said: ..." lines for the requests just before `requests[i]` (at most BEFORE_MAX, at
    most BEFORE_S earlier), oldest first. Empty for a file whose name carries no time."""
    when = requests[i][3]
    if not when:
        return []
    before = [r for r in requests[:i] if r[3] and 0 < when - r[3] <= BEFORE_S]
    return [f"He said: {r[1]}" for r in before[-BEFORE_MAX:]]


def learned_phrases(path):
    """The command phrases of the learned aliases file `path`; [] when missing or unreadable."""
    try:
        rows = json.loads(Path(path).read_text(encoding="utf-8"))["learned"]
        return [
            r["to"]
            for r in rows
            if isinstance(r, dict) and isinstance(r.get("to"), str)
        ]
    except (OSError, ValueError, KeyError, TypeError):
        return []


def ask(url, model, system, user, timeout):
    """The model's reply to `user` under `system`: one non-streamed chat completion, the
    request the relay sends (same fields) without the stream. Raises EvalError."""
    body = {
        "model": model,
        "stream": False,
        "max_tokens": 200,
        "reasoning_effort": "none",
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
    }
    req = urllib.request.Request(
        url,
        json.dumps(body).encode(),
        {"Content-Type": "application/json", "Authorization": "Bearer iris"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # URL checked
            data = json.load(resp)
        return str(data["choices"][0]["message"]["content"] or "")
    except (
        OSError,
        ValueError,
        KeyError,
        IndexError,
        TypeError,
        urllib.error.URLError,
    ) as e:
        raise EvalError(f"model call failed: {type(e).__name__}") from e


def judge(relay, raw, origin, reply, context):
    """What one reply means for the repair: {"route", "repair", "accepted", "widened"}.
    `repair` is the model's request text for a hermes or lookup route ("" otherwise);
    `accepted` is whether the relay would keep it (repaired_text); `widened` whether only
    the vocabulary rule let it stand."""
    first = reply.strip().split("\n", 1)[0] if reply.strip() else ""
    route, request = (
        relay.parse_header(first)
        if first.lstrip(" '\"`").startswith("=>")
        else ("answer", "")
    )
    out = {"route": route, "repair": "", "accepted": False, "widened": False}
    if route not in ("hermes", "lookup") or not request.strip():
        return out
    out["repair"] = relay.squash(request)
    out["accepted"] = relay.repaired_text(raw, request, origin, context) is not None
    if out["accepted"] and context is not None:
        out["widened"] = relay.repaired_text(raw, request, origin, None) is None
    return out


def evaluate(relay, requests, start, terms, call):
    """The report rows for `requests[start:]` (the ones before it are only context), asking
    `call(system, user)` for each reply (None in a dry run). Prompts are built with the
    relay's own fast_prompt."""
    repair = relay.iris_repair
    old_system = relay.fast_prompt("")
    rows = []
    for i in range(start, len(requests)):
        name, raw, origin, _ = requests[i]
        lines = earlier_lines(requests, i)
        ctx = repair.Context(terms, lines)
        new_system = relay.fast_prompt("", ctx.block)
        row = {"file": name, "origin": origin, "raw": raw}
        for label, system, context in (
            ("old", old_system, None),
            ("new", new_system, ctx),
        ):
            try:
                reply = call(system, raw) if call else ""
            except EvalError as e:
                row[label] = {"error": str(e)}
                continue
            row[label] = (
                judge(relay, raw, origin, reply, context)
                if call
                else {"prompt_chars": len(system)}
            )
        rows.append(row)
    return rows


def summarise(rows):
    """The counts of a report."""
    s = {"requests": len(rows), "errors": 0}
    for label in ("old", "new"):
        part = [r[label] for r in rows if label in r]
        s[label] = {
            "answered": sum(p.get("route") == "answer" for p in part),
            "dropped": sum(p.get("route") == "drop" for p in part),
            "routed": sum(p.get("route") in ("hermes", "lookup") for p in part),
            "repair_differs": sum(
                bool(p.get("repair")) and not _same(p["repair"], r["raw"])
                for p, r in zip(part, rows, strict=False)
            ),
            "accepted": sum(bool(p.get("accepted")) for p in part),
            "errors": sum("error" in p for p in part),
        }
    s["errors"] = s["old"]["errors"] + s["new"]["errors"]
    s["new"]["widened"] = sum(bool(r["new"].get("widened")) for r in rows if "new" in r)
    s["differ_between_old_and_new"] = sum(
        r["old"].get("repair", "") != r["new"].get("repair", "")
        for r in rows
        if "repair" in r.get("old", {}) and "repair" in r.get("new", {})
    )
    return s


def _same(a, b):
    def plain(t):
        return " ".join(t.lower().split()).rstrip(".,;:!? ")

    return plain(a) == plain(b)


def private_dir(path):
    """`path` created (with parents) and made mode 0700."""
    path.mkdir(parents=True, exist_ok=True)
    path.chmod(0o700)
    return path


def write_private(path, text):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)  # nosafe: SAFE401
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)


def parse_args(argv):
    data = Path(os.environ.get("IRIS_DATA_DIR", "~/.local/share/iris")).expanduser()
    p = argparse.ArgumentParser(
        description="Replay past requests through the old and new repair prompt."
    )
    p.add_argument(
        "--notes",
        default=str(data / "voice-notes"),
        help="the session jsons (default: voice-notes)",
    )
    p.add_argument(
        "--out",
        help="report directory (default: ~/.local/share/iris/eval/repair-<time>)",
    )
    p.add_argument("--limit", type=int, help="replay only the newest N requests")
    p.add_argument(
        "--origins",
        default="wake,follow",
        help="session origins to replay (default: wake,follow)",
    )
    p.add_argument(
        "--context-dir", default=str(data / "context"), help="the t3-digest output"
    )
    p.add_argument(
        "--url", help="the model's chat completions URL (default: IRIS_FAST_URL)"
    )
    p.add_argument(
        "--timeout", type=float, default=CALL_TIMEOUT_S, help="seconds per model call"
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="build the prompts, call no model, write no report",
    )
    return p.parse_args(argv)


def main(argv=None):
    args = parse_args(sys.argv[1:] if argv is None else argv)
    data = Path(os.environ.get("IRIS_DATA_DIR", "~/.local/share/iris")).expanduser()
    try:
        url = check_url(args.url or os.environ.get("IRIS_FAST_URL", ""))
        if args.limit is not None and args.limit < 1:
            raise EvalError("--limit must be at least 1")
        relay = load_relay()
        requests = read_requests(args.notes, set(args.origins.split(",")))
        if not requests:
            raise EvalError(f"no usable request in {args.notes}")
        start = max(0, len(requests) - args.limit) if args.limit else 0
        terms = relay.iris_repair.gather(
            args.context_dir,
            relay.iris_intents.LOOKS,
            relay.iris_intents.PARTY_MODES,
            None,
            learned_phrases(data / "aliases.learned.json"),
            os.environ,
        )
        model = os.environ.get("IRIS_FAST_MODEL", "qwen3.8-27b")
        call = (
            None
            if args.dry_run
            else (lambda system, user: ask(url, model, system, user, args.timeout))
        )
        rows = evaluate(
            relay, requests, start, terms, call
        )  # earlier ones are context only
    except EvalError as e:
        print(f"repair_eval: {e}", file=sys.stderr)
        return 2
    summary = summarise(rows)
    summary["terms"] = len(terms)
    if args.dry_run:
        print(
            f"dry run: {len(rows)} prompts built, {len(terms)} vocabulary terms, no model called"
        )
        return 0
    out = private_dir(
        Path(args.out).expanduser()
        if args.out
        else data / "eval" / time.strftime("repair-%Y%m%dT%H%M%SZ", time.gmtime())
    )
    write_private(
        out / "report.jsonl",
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows),
    )
    write_private(out / "summary.json", json.dumps(summary, indent=2) + "\n")
    print(json.dumps(summary, indent=2))
    print(f"report: {out}/report.jsonl")
    return 0


if __name__ == "__main__":
    sys.exit(main())
