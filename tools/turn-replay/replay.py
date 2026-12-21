#!/usr/bin/env python3
"""turn-replay: measure the semantic end-of-turn check (iris-turn) on saved voice sessions.

Subcommands (each `--help` lists its flags):

  collect   run the listener's pause detection (Silero VAD, 100 ms chunks) and the Smart Turn
            model over saved captures; write one JSON line of numbers per capture
  analyse   from those lines, for one setting (--pause-s, --threshold), print how much earlier
            requests close than the fixed timers do, how many requests the check would cut
            in the middle, and a grid of settings (--grid)
  latency   time the scorer: in process, and over its unix socket the way the listener calls it

Inputs are the listener's own saved captures (`SAVE_DIR`, files named `<unix ms>-wake.wav` or
`<unix ms>-command.wav`, 16 kHz mono 16-bit, each ending in the quiet that closed it). A request
is a chain of captures that today's timers would join into one session: the next capture's
speech starts before `END_SILENCE_S + DISPATCH_S` (and the decode) after the last speech.

What is counted (see docs/voice/turn.md, "Measuring it"):

  early    the check fires at the first pause of `--pause-s` at the end of a request: the
           session is written that long after his last word instead of `END_SILENCE_S` plus
           `DISPATCH_S` after it. A request the model does not close on keeps today's timers.
  cut      the check fires at a pause that his speech continues after (inside a capture, or
           between two captures of one request): the request would be split in two.

Privacy: audio never leaves the machine and nothing here stores it. The `collect` output holds
only per-capture numbers (names, lengths, VAD flags, model scores); keep it outside the repo.
"""

from __future__ import annotations

import argparse
import glob
import itertools
import json
import os
import re
import socket
import statistics
import struct
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
TURN_DIR = os.path.join(HERE, "..", "..", "services", "iris-turn")
CHUNK_S = 0.1
CHUNK = 1600
MAX_CHECK = (
    6  # chunks into a pause that are scored (0.6 s, the END_SILENCE_S of the unit)
)
NAME = re.compile(r"(\d+)(?:-(wake|command))?\.wav$")


# ---------------------------------------------------------------- pure helpers


def quiet_runs(flags: list[bool]) -> list[tuple[int, int, bool]]:
    """The runs of quiet chunks after the first speech chunk: (first index, length, is_final).

    Quiet before the first speech is the lead-in, not a pause. A run reaching the end of the
    capture is the final one (the quiet that closed it)."""
    runs: list[tuple[int, int, bool]] = []
    spoke = False
    i = 0
    n = len(flags)
    while i < n:
        if flags[i]:
            spoke = True
            i += 1
            continue
        j = i
        while j < n and not flags[j]:
            j += 1
        if spoke:
            runs.append((i, j - i, j == n))
        i = j
    return runs


def first_speech(flags: list[bool]) -> int | None:
    """Index of the first speech chunk, or None."""
    return next((i for i, f in enumerate(flags) if f), None)


def request_chains(caps: list[dict], join_s: float) -> list[list[dict]]:
    """Group captures (sorted by time) into the requests today's timers would join.

    Capture B joins A when B's first speech comes less than `join_s` after A's last speech.
    The saved name is the time the capture was written (its end plus the decode), so the gap is
    (ts_B - ts_A) - dur_B + first_speech_B + trailing_quiet_A, the decode times cancelling."""
    chains: list[list[dict]] = []
    for cap in caps:
        if chains:
            prev = chains[-1][-1]
            gap = (
                (cap["ts"] - prev["ts"]) / 1000.0
                - cap["dur"]
                + cap["first"] * CHUNK_S
                + prev["tail"] * CHUNK_S
            )
            if gap < join_s:
                cap["gap_after_prev"] = gap
                chains[-1].append(cap)
                continue
        chains.append([cap])
    return chains


def fires(run: dict, pause_chunks: int, threshold: float, min_s: float = 0.0) -> bool:
    """Whether the check closes the capture at this pause: the capture was at least `min_s`
    long when the pause began (`TURN_MIN_S`: "Iris," alone is no request), the pause is long
    enough to be scored and the model's P(complete) at `pause_chunks` into it reaches
    `threshold`."""
    p = run["p"].get(str(pause_chunks))
    return p is not None and p >= threshold and run["start"] * CHUNK_S >= min_s


def judge_request(
    chain: list[dict],
    pause_chunks: int,
    threshold: float,
    end_silence_s: float,
    dispatch_s: float,
    min_s: float = 0.0,
) -> dict:
    """What the check does to one request: cut in the middle, closed early (saving seconds), or
    left to the timers."""
    cut = False
    for i, cap in enumerate(chain):
        last = i == len(chain) - 1
        for run in cap["runs"]:
            if run["final"] and last:
                continue
            if run["final"] and cap.get("bare"):
                # "Iris." and then the command: the listener keeps the wake open for it, so
                # closing the capture early cuts nothing
                continue
            if fires(run, pause_chunks, threshold, min_s):
                cut = True
    if cut:
        return {"outcome": "cut", "saving": None}
    final = (
        chain[-1]["runs"][-1]
        if chain[-1]["runs"] and chain[-1]["runs"][-1]["final"]
        else None
    )
    if final and fires(final, pause_chunks, threshold, min_s):
        return {
            "outcome": "early",
            "saving": (end_silence_s - pause_chunks * CHUNK_S) + dispatch_s,
        }
    return {"outcome": "timers", "saving": 0.0}


BARE_WORDS = {"iris", "friday", "hey", "hi", "okay", "ok", "yo"}


def is_bare_wake(text: str) -> bool:
    """True for a capture that holds only her name and openers ("Iris.", "Okay, Iris"): the text
    is read to classify the capture and is never printed or stored."""
    words = re.findall(r"[a-z']+", text.lower())
    return (
        bool(words)
        and all(w in BARE_WORDS for w in words)
        and any(w in ("iris", "friday") for w in words)
    )


def capture_name(c: dict) -> str:
    """The saved file name of a capture record."""
    return f"{c['ts']}.wav" if c["kind"] == "session" else f"{c['ts']}-{c['kind']}.wav"


def load_texts(path: str) -> dict[str, str]:
    """File name to saved transcript: from a listener `index.jsonl` (`file`, `text`) or from a
    directory of the relay's `<ms>.json` notes (`audio`, `text`). Only used to classify
    captures; the text is never printed or stored."""
    texts = {}
    if os.path.isdir(path):
        for f in glob.glob(os.path.join(path, "*.json")):
            d = read_json_note(f)
            if isinstance(d, dict) and d.get("audio"):
                texts[d["audio"]] = d.get("text", "")
        return texts
    with open(path) as fh:
        for line in fh:
            d = json.loads(line)
            texts[d["file"]] = d.get("text", "")
    return texts


def read_json_note(path: str):
    """One relay note, or None when the file is unreadable or not JSON."""
    try:
        with open(path) as fh:
            return json.load(fh)
    except (OSError, ValueError) as e:
        print(
            f"skipped {os.path.basename(path)} ({e.__class__.__name__})",
            file=sys.stderr,
        )
        return None


def mark_bare(caps: list[dict], index_path: str) -> int:
    """Set `bare` on the captures the saved texts say are a bare wake; returns how many."""
    texts = load_texts(index_path)
    n = 0
    for c in caps:
        t = texts.get(capture_name(c))
        c["bare"] = bool(t is not None and is_bare_wake(t))
        n += c["bare"]
    return n


def load_matcher(intents_dir: str):
    """The relay's `iris_intents.match` from `intents_dir` (services/iris-voice-relay)."""
    d = os.path.abspath(os.path.expanduser(intents_dir))
    sys.path.insert(0, d)
    try:
        import iris_intents
    finally:
        sys.path.remove(d)
    return iris_intents.match


def intent_chains(chains: list[list[dict]], index_path: str, match) -> list[list[dict]]:
    """The requests whose whole text (the captures' saved transcripts, joined) is a command the
    relay runs locally: requests known to be complete, whatever the recogniser made of the
    rest. The text is only passed to the matcher, never printed or stored."""
    texts = load_texts(index_path)
    out = []
    for chain in chains:
        parts = [texts.get(capture_name(c)) for c in chain]
        if (
            all(t is not None for t in parts)
            and match(" ".join(parts), "wake") is not None
        ):
            out.append(chain)
    return out


def pctl(xs: list[float], q: float) -> float:
    """The q-quantile (0..1) of xs by nearest rank; 0 for an empty list."""
    if not xs:
        return 0.0
    s = sorted(xs)
    return s[min(len(s) - 1, max(0, round(q * (len(s) - 1))))]


def summarise(
    chains: list[list[dict]],
    pause_chunks: int,
    threshold: float,
    end_silence_s: float,
    dispatch_s: float,
    min_s: float = 0.0,
) -> dict:
    """The numbers for one setting over all requests."""
    verdicts = [
        judge_request(c, pause_chunks, threshold, end_silence_s, dispatch_s, min_s)
        for c in chains
    ]
    n = len(verdicts)
    cut = sum(v["outcome"] == "cut" for v in verdicts)
    early = sum(v["outcome"] == "early" for v in verdicts)
    savings = [v["saving"] for v in verdicts if v["saving"] is not None]
    fired = [s for s in savings if s > 0]
    return {
        "requests": n,
        "cut": cut,
        "cut_rate": cut / n if n else 0.0,
        "early": early,
        "early_rate": early / n if n else 0.0,
        "saving_median": statistics.median(savings) if savings else 0.0,
        "saving_p90": pctl(savings, 0.9),
        "saving_median_when_early": statistics.median(fired) if fired else 0.0,
    }


# ------------------------------------------------------------- collection (VAD + model)


def build_vad(model: str):
    """The listener's Silero settings (threshold 0.5, 512 window, 0.1 s hold, 1 thread)."""
    import sherpa_onnx as so

    cfg = so.VadModelConfig()
    cfg.silero_vad.model = model
    cfg.silero_vad.threshold = 0.5
    cfg.silero_vad.min_silence_duration = 0.1
    cfg.silero_vad.min_speech_duration = 0.1
    cfg.silero_vad.window_size = 512
    cfg.silero_vad.max_speech_duration = 60.0
    cfg.sample_rate = 16000
    cfg.num_threads = 1
    return so.VoiceActivityDetector(cfg, 30.0)


def chunk_flags(vad, audio) -> list[bool]:
    """Speech or not for each 100 ms chunk, as the listener's `is_speech` reports it."""
    vad.reset()
    out = []
    for i in range(0, len(audio) - CHUNK + 1, CHUNK):
        vad.accept_waveform(audio[i : i + CHUNK])
        while not vad.empty():
            vad.pop()
        out.append(bool(vad.is_speech_detected()))
    return out


def collect_one(path: str, vad, model, lo: int, hi: int) -> dict | None:
    import iris_turn

    m = NAME.search(path)
    if not m:
        return None
    audio = iris_turn.read_wav(path)
    flags = chunk_flags(vad, audio)
    first = first_speech(flags)
    if first is None:
        return None
    runs = quiet_runs(flags)
    out_runs = []
    for start, length, final in runs:
        scores = {}
        for k in range(lo, min(length, hi) + 1):
            scores[str(k)] = round(model.predict(audio[: (start + k) * CHUNK]), 4)
        out_runs.append({"start": start, "len": length, "final": final, "p": scores})
    tail = runs[-1][1] if runs and runs[-1][2] else 0
    return {
        "ts": int(m.group(1)),
        "kind": m.group(2) or "session",
        "dur": len(audio) / 16000,
        "first": first,
        "tail": tail,
        "runs": out_runs,
    }


def cmd_collect(a) -> int:
    sys.path.insert(0, a.turn_dir)
    import iris_turn

    files = []
    for g in a.inputs:
        files += (
            glob.glob(os.path.join(os.path.expanduser(g), "*.wav"))
            if os.path.isdir(os.path.expanduser(g))
            else glob.glob(os.path.expanduser(g))
        )
    files = sorted(
        f
        for f in files
        if NAME.search(f) and int(NAME.search(f).group(1)) >= a.since_ms
    )
    if a.limit:
        files = files[: a.limit]
    vad = build_vad(a.vad_model)
    model = iris_turn.TurnModel(a.model)
    done = 0
    with open(a.out, "w") as out:
        for f in files:
            try:
                rec = collect_one(f, vad, model, a.min_check, MAX_CHECK)
            except (EOFError, ValueError, OSError):
                rec = None  # a truncated or foreign WAV is skipped, not fatal
            if rec:
                out.write(json.dumps(rec) + "\n")
                done += 1
            if done % 100 == 0 and done:
                print(f"collected {done}/{len(files)}", file=sys.stderr, flush=True)
    print(f"wrote {done} captures to {a.out}")
    return 0


# ------------------------------------------------------------------------------ analyse


def load(path: str, since_ms: int) -> list[dict]:
    with open(path) as fh:
        caps = [json.loads(line) for line in fh]
    caps = [c for c in caps if c["ts"] >= since_ms]
    caps.sort(key=lambda c: c["ts"])
    return caps


def fmt(s: dict) -> str:
    return (
        f"requests={s['requests']} early={s['early']} ({s['early_rate']:.1%}) cut={s['cut']} ({s['cut_rate']:.2%}) "
        f"saving_median={s['saving_median']:.2f}s p90={s['saving_p90']:.2f}s median_when_early={s['saving_median_when_early']:.2f}s"
    )


def cmd_analyse(a) -> int:
    caps = load(a.data, a.since_ms)
    if a.index:
        print(f"bare wake captures: {mark_bare(caps, os.path.expanduser(a.index))}")
    chains = [[c] for c in caps] if a.sessions else request_chains(caps, a.join_s)
    short = [c for c in chains if sum(x["dur"] for x in c) <= a.short_s]
    groups = [("all", chains), ("short", short)]
    if a.intents_dir:
        if not a.index:
            raise SystemExit("--intents-dir needs --index")
        local = intent_chains(
            chains, os.path.expanduser(a.index), load_matcher(a.intents_dir)
        )
        groups.append(("local", local))
    print(
        f"captures={len(caps)} requests={len(chains)} (<= {a.short_s:.0f} s of audio: {len(short)}"
        + (
            f"; whole text a local command: {len(groups[-1][1])}"
            if a.intents_dir
            else ""
        )
        + f") join_s={a.join_s}"
    )
    if a.grid:
        for pause, thr, min_s in itertools.product(
            a.grid_pauses, a.grid_thresholds, a.grid_min_s
        ):
            for name, group in groups:
                s = summarise(
                    group,
                    round(pause / CHUNK_S),
                    thr,
                    a.end_silence_s,
                    a.dispatch_s,
                    min_s,
                )
                print(
                    f"pause={pause:.1f} thr={thr:.2f} min_s={min_s:.1f} {name:5s} {fmt(s)}"
                )
        return 0
    pc = round(a.pause_s / CHUNK_S)
    for name, group in groups:
        print(
            f"{name:8s}",
            fmt(
                summarise(
                    group, pc, a.threshold, a.end_silence_s, a.dispatch_s, a.min_s
                )
            ),
        )
    return 0


# ----------------------------------------------------------------------------- latency


def socket_call(path: str, pcm: bytes, timeout: float = 2.0) -> tuple[float, float]:
    """One request to the scorer; returns (seconds, P)."""
    t0 = time.perf_counter()
    line = b""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(timeout)
        # closed by the with block around it
        s.connect(path)  # nosafe: SAFE401
        s.sendall(struct.pack("<I", len(pcm) // 2) + pcm)
        while not line.endswith(b"\n"):
            part = s.recv(64)
            if not part:
                break
            line += part
    dt = time.perf_counter() - t0
    return dt, float(line.split()[1])


def cmd_latency(a) -> int:
    import numpy as np

    sys.path.insert(0, a.turn_dir)
    import iris_turn

    files = sorted(glob.glob(os.path.join(os.path.expanduser(a.audio_dir), "*.wav")))[
        : a.n
    ]
    if not files:
        print(f"no .wav files in {a.audio_dir}", file=sys.stderr)
        return 1
    pcms = []
    for f in files:
        audio = iris_turn.read_wav(f)
        pcms.append(
            (np.clip(audio[-iris_turn.WINDOW :], -1, 1) * 32767).astype("<i2").tobytes()
        )
    model = iris_turn.TurnModel(a.model)
    times = []
    for p in pcms:
        t0 = time.perf_counter()
        model.predict_pcm(p)
        times.append(time.perf_counter() - t0)
    print(
        f"in process: n={len(times)} median={statistics.median(times) * 1000:.1f} ms p99={pctl(times, 0.99) * 1000:.1f} ms"
    )
    with tempfile.TemporaryDirectory() as d:
        sock = os.path.join(d, "turn.sock")
        proc = subprocess.Popen(
            [
                "nice",
                "-n",
                "5",
                sys.executable,
                os.path.join(a.turn_dir, "iris_turn.py"),
                "serve",
                a.model,
                sock,
            ],
            stdout=subprocess.DEVNULL,
        )
        try:
            for _ in range(100):
                if os.path.exists(sock):
                    break
                time.sleep(0.1)
            socket_call(sock, pcms[0])
            rt = [socket_call(sock, p)[0] for p in pcms]
        finally:
            proc.terminate()
            proc.wait()
    print(
        f"over the socket: n={len(rt)} median={statistics.median(rt) * 1000:.1f} ms p99={pctl(rt, 0.99) * 1000:.1f} ms max={max(rt) * 1000:.1f} ms"
    )
    return 0


# ------------------------------------------------------------------------------- main


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("collect", help="score saved captures")
    c.add_argument(
        "inputs",
        nargs="+",
        help="directories or globs of <ms>-wake.wav / <ms>-command.wav (the listener's SAVE_DIR) or <ms>.wav (the relay's saved sessions)",
    )
    c.add_argument("--model", required=True, help="smart-turn ONNX file")
    c.add_argument("--vad-model", required=True, help="silero_vad.onnx")
    c.add_argument(
        "--out",
        required=True,
        help="JSONL of per-capture numbers (keep it outside the repo)",
    )
    c.add_argument("--since-ms", type=int, default=0)
    c.add_argument("--limit", type=int, default=0)
    c.add_argument(
        "--min-check",
        type=int,
        default=2,
        help="shortest pause, in 100 ms chunks, that is scored",
    )
    c.add_argument("--turn-dir", default=TURN_DIR)
    c.set_defaults(fn=cmd_collect)
    n = sub.add_parser("analyse", help="numbers for a setting, or a grid")
    n.add_argument("data", help="the collect output")
    n.add_argument("--pause-s", type=float, default=0.3)
    n.add_argument("--threshold", type=float, default=0.8)
    n.add_argument(
        "--min-s",
        type=float,
        default=0.0,
        help="the check needs this much capture before the pause (TURN_MIN_S)",
    )
    n.add_argument("--end-silence-s", type=float, default=0.6)
    n.add_argument("--dispatch-s", type=float, default=0.6)
    n.add_argument(
        "--join-s",
        type=float,
        default=1.6,
        help="speech this soon after the last counts as the same request today (END_SILENCE_S + DISPATCH_S + decode)",
    )
    n.add_argument("--short-s", type=float, default=8.0)
    n.add_argument("--since-ms", type=int, default=0)
    n.add_argument(
        "--index",
        help="the saved index.jsonl: captures holding only her name are not counted as cut when the command follows",
    )
    n.add_argument(
        "--intents-dir",
        help="the directory holding the relay's iris_intents.py: adds the requests whose whole text is a local command",
    )
    n.add_argument(
        "--sessions",
        action="store_true",
        help="every record is one whole request (the relay's saved session audio): no joining by time",
    )
    n.add_argument("--grid", action="store_true")
    n.add_argument("--grid-pauses", type=float, nargs="+", default=[0.2, 0.3, 0.4, 0.5])
    n.add_argument(
        "--grid-thresholds",
        type=float,
        nargs="+",
        default=[0.5, 0.7, 0.8, 0.9, 0.95, 0.98],
    )
    n.add_argument("--grid-min-s", type=float, nargs="+", default=[0.0])
    n.set_defaults(fn=cmd_analyse)
    t = sub.add_parser("latency", help="time the scorer")
    t.add_argument("audio_dir")
    t.add_argument("--model", required=True)
    t.add_argument("--n", type=int, default=200)
    t.add_argument("--turn-dir", default=TURN_DIR)
    t.set_defaults(fn=cmd_latency)
    args = ap.parse_args(argv[1:])
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main(sys.argv))
