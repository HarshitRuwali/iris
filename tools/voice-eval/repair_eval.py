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

and judges each repair: the old column with the relay's guards from before the vocabulary
rule (only_drops, repair_ok, grounded_repair), the new column with the relay's cap as it runs
now (repaired_text, the vocabulary rule included): accepted, or discarded.

Local only. The model is the fast tier's, at IRIS_FAST_URL (or --url); only a loopback,
private (RFC 1918), tailnet (100.64.0.0/10), localhost or *.ts.net host is allowed (the
t3-digest job's rule; a name must resolve to such addresses), anything else is refused, the
call uses no proxy and follows no redirect, and nothing else is contacted. The transcripts are his voice: the
report goes under ~/.local/share/iris/eval/ (directory 0700 when the tool creates it, files 0600) and nowhere else, never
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
import socket
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
RELAY_DIR = REPO / "services" / "iris-voice-relay"
T3_DIGEST = REPO / "hermes" / "jobs" / "t3-digest" / "t3_digest.py"
BEFORE_S = 900  # earlier requests this recent are given as context
BEFORE_MAX = 3
CALL_TIMEOUT_S = 60.0


class EvalError(Exception):
    """A usage or input problem, reported without a traceback."""


def load(name, path=None):
    """A module of the relay directory (or of `path`), loaded by path. The relay reads its
    settings from the environment when it is imported, so its data directory is a throwaway
    one."""
    spec = importlib.util.spec_from_file_location(
        name, path or RELAY_DIR / (name + ".py")
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def load_relay():
    os.environ["IRIS_DATA_DIR"] = tempfile.mkdtemp(prefix="repair-eval-")
    sys.path.insert(0, str(RELAY_DIR))
    relay = load("iris_voice_relay")
    relay.log = lambda *_: None
    return relay


def local_host(host, private_host, resolve=socket.getaddrinfo):
    """True when `host` is a local or private address or name: `private_host` (the t3-digest
    job's rule: localhost, *.ts.net, a loopback, private or tailnet address) says so, or it
    is a name whose every address, resolved now, is one. A name that does not resolve is
    not local."""
    host = host.lower().rstrip(".")
    if not host:
        return False
    if private_host(host):
        return True
    try:
        found = {info[4][0] for info in resolve(host, None)}
    except OSError:
        return False
    return bool(found) and all(private_host(a.split("%")[0]) for a in found)


def check_url(url, resolve=socket.getaddrinfo):
    """`url` when it is an http(s) URL of a local or private model server (see local_host),
    else EvalError. An allowlist: anything else, a hosted service or a public address, is
    refused, so the transcripts stay on this network."""
    parts = urllib.parse.urlsplit(url or "")
    host = (parts.hostname or "").lower().rstrip(".")
    if parts.scheme not in ("http", "https") or not host:
        raise EvalError(
            "the fast tier's URL is not an http(s) URL (set IRIS_FAST_URL or --url)"
        )
    digest = load("t3_digest", T3_DIGEST)
    if not local_host(host, digest.private_host, resolve):
        raise EvalError(
            "refusing a URL that is not local or private (loopback, private, tailnet "
            "or *.ts.net): the transcripts stay on this network"
        )
    return url


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """A model server that answers with a redirect is not followed: the target was never
    checked."""

    def redirect_request(self, *args, **kwargs):
        return None


def opener():
    """The URL opener of the model call: no proxy (the http(s)_proxy variables would send
    the transcripts elsewhere) and no redirect."""
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect)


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
        with opener().open(req, timeout=timeout) as resp:  # URL checked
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


def old_guards(relay, raw, request, origin):
    """True when the relay's guards from before the vocabulary rule (only_drops, repair_ok,
    grounded_repair) let the repair `request` of `raw` stand: what the old column means."""
    request = relay.squash(request)
    if not request or relay.same_words(request, raw):
        return False
    return bool(
        relay.only_drops(raw, request)
        or relay.repair_ok(raw, request)
        or relay.grounded_repair(raw, request, origin)
    )


def judge(relay, raw, origin, reply, context):
    """What one reply means for the repair: {"route", "repair", "accepted", "widened"}.
    `repair` is the model's request text for a hermes or lookup route ("" otherwise);
    `accepted` is whether the relay would keep it: with a `context` (the new column) by
    repaired_text, with None (the old column) by the old guards alone, never the vocabulary
    rule; `widened` whether only the vocabulary rule let it stand."""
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
    old = old_guards(relay, raw, request, origin)
    if context is None:
        out["accepted"] = old
    else:
        out["accepted"] = relay.repaired_text(raw, request, origin, context) is not None
        out["widened"] = out["accepted"] and not old
    return out


def evaluate(relay, requests, start, terms, call):
    """The report rows for `requests[start:]` (the ones before it are only context), asking
    `call(system, user)` for each reply (None in a dry run). The system prompt is the
    relay's own fast_prompt, the same for both columns; the new column's user message
    carries the reference block ahead of his words, as fast_input places it."""
    repair = relay.iris_repair
    system = relay.fast_prompt()
    rows = []
    for i in range(start, len(requests)):
        name, raw, origin, _ = requests[i]
        lines = earlier_lines(requests, i)
        ctx = repair.Context(terms, lines)
        new_user = f"{ctx.block}\n\n{raw}" if ctx.block else raw
        row = {"file": name, "origin": origin, "raw": raw}
        for label, user, context in (
            ("old", raw, None),
            ("new", new_user, ctx),
        ):
            try:
                reply = call(system, user) if call else ""
            except EvalError as e:
                row[label] = {"error": str(e)}
                continue
            row[label] = (
                judge(relay, raw, origin, reply, context)
                if call
                else {"prompt_chars": len(system) + len(user)}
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
    """`path` created (with parents) and, when this call created it, made mode 0700. A
    directory that was there is left as it is (its files are written 0600 either way)."""
    existed = path.is_dir()
    path.mkdir(parents=True, exist_ok=True)
    if not existed:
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
