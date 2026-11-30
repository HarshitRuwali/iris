#!/usr/bin/env python3
"""Record one continuous reading take of a script, for the voice-eval harness or for training.

Iris says the take is starting and beeps; the owner reads the script aloud at their own pace;
the take ends when the stop file is created (`touch <session>/stop`), on SIGTERM or SIGINT,
or after --max-min minutes. A double beep and a spoken line close it.

Runs on the desk box. For the length of the take it stops iris-listen (else every "Iris" in
the script would wake her) and iris-corpus (so a held-out test take never reaches the
training corpus), and starts both again at the end, also on a signal or an error. Run it as
a transient user unit so it outlives the shell that started it:

  systemd-run --user --unit iris-read-take -p KillMode=mixed \
      python3 -I deploy/voice/record-reading.py --script <script.jsonl> --out <dir>

Output (private voice recordings: never into a repo, the vault or an external service):
  <out>/<UTC stamp>/take.wav    from the starting beep to the stop, 16 kHz mono 16-bit
  <out>/<UTC stamp>/meta.json   script, condition, start time, seconds, why it stopped

usage: deploy/voice/record-reading.py --script FILE [--out DIR] [--condition NAME]
                                      [--max-min N] [--dry-run]
"""

import argparse
import importlib.util
import json
import logging
import pathlib
import signal
import subprocess
import sys
import tempfile
import time

LOG = logging.getLogger("record-reading")
HERE = pathlib.Path(__file__).resolve().parent
SERVICES = ("iris-listen.service", "iris-corpus.service")
POLL_S = 0.2
DOUBLE_BEEP_GAP_S = 0.12
TAIL_TRIM_S = 0.3  # dropped from the end: the reaction time before the stop
START_TEXT = "Recording the {name} reading. Start after the beep, and take your time."
DONE_TEXT = "Got it, the reading is saved. I'm listening again."


def wake_session():
    """The wake recorder's module, for its audio, TTS and systemctl helpers."""
    spec = importlib.util.spec_from_file_location(
        "record_wake_session", HERE / "record-wake-session.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def script_lines(path):
    """The script's lines as dicts; exits on a file that is not JSONL with a `text` per line."""
    lines = []
    for n, raw in enumerate(pathlib.Path(path).read_text().splitlines(), 1):
        if not raw.strip():
            continue
        try:
            d = json.loads(raw)
        except json.JSONDecodeError as e:
            LOG.error("%s:%d: not JSON (%s)", path, n, e.msg)
            sys.exit(1)
        if not isinstance(d, dict) or not isinstance(d.get("text"), str):
            sys.exit(f"{path}:{n}: no text")
        lines.append(d)
    if not lines:
        sys.exit(f"{path}: no lines")
    return lines


def take_span(beep_end_s, stop_s, rate):
    """(first, last) byte offsets of the take inside the session's s16 mono audio: from the
    end of the starting beep to TAIL_TRIM_S before the stop."""
    first = int(beep_end_s * rate) * 2
    last = int(max(beep_end_s, stop_s - TAIL_TRIM_S) * rate) * 2
    return first, last


class Stop:
    """Set by SIGTERM or SIGINT; checked together with the stop file."""

    def __init__(self, flag_file):
        self.flag_file = flag_file
        self.reason = ""
        signal.signal(signal.SIGTERM, self.on_signal)
        signal.signal(signal.SIGINT, self.on_signal)

    def on_signal(self, signum, _frame):
        self.reason = signal.Signals(signum).name

    def due(self):
        if not self.reason and self.flag_file.exists():
            self.reason = "stop file"
        return bool(self.reason)


def wait_for_stop(stop, limit_s):
    for _ in range(int(limit_s / POLL_S)):
        if stop.due():
            return stop.reason
        time.sleep(POLL_S)
    return stop.reason or "time limit"


def render(ws, name, tmp):
    """(start file, beep end offset in it, done file): rendered before any service stops."""
    ws.synthesize(START_TEXT.format(name=name), tmp / "say.wav")
    rate, speech = ws.read_pcm(tmp / "say.wav")
    beep = ws.tone(rate, ws.BEEP_S, ws.BEEP_HZ)
    start = speech + ws.silence(rate, 0.4) + beep
    ws.write_wav(tmp / "start.wav", rate, start)
    ws.synthesize(DONE_TEXT, tmp / "done-say.wav")
    rate, speech = ws.read_pcm(tmp / "done-say.wav")
    gap = ws.silence(rate, DOUBLE_BEEP_GAP_S)
    done = beep + gap + beep + ws.silence(rate, 0.3) + speech
    ws.write_wav(tmp / "done.wav", rate, done)
    return tmp / "start.wav", len(start) / 2 / rate, tmp / "done.wav"


def record(ws, session, files, limit_s):
    """Stop the services, record while the start plays and the owner reads, start them again.
    Returns (beep end, stop time) in session seconds and why it stopped."""
    start_wav, beep_in_start, done_wav = files
    stopped = [
        s for s in SERVICES if ws.systemctl("is-active", s).stdout.strip() == "active"
    ]
    stop = Stop(session / "stop")
    rec = None
    try:
        for s in stopped:
            ws.systemctl("stop", s)
        cmd = ["pw-record", "--target", ws.SOURCE, "--raw", "--rate", str(ws.MIC_RATE),
               "--channels", "1", "--format", "s16", str(session / "session.raw")]  # fmt: skip
        rec = subprocess.Popen(cmd, stdin=subprocess.DEVNULL)
        t0 = time.monotonic()
        time.sleep(1.0)
        played = time.monotonic() - t0
        subprocess.run(["pw-play", "--target", ws.SINK, str(start_wav)], check=True)
        beep_end = played + beep_in_start
        sys.stdout.write(f"recording: {session} (touch {session / 'stop'} to end)\n")
        sys.stdout.flush()
        reason = wait_for_stop(stop, limit_s)
        stop_s = time.monotonic() - t0
        subprocess.run(["pw-play", "--target", ws.SINK, str(done_wav)], check=False)
    finally:
        if rec is not None:
            rec.terminate()
            rec.wait(timeout=10)
        for s in stopped:
            ws.systemctl("start", s)
    return beep_end, stop_s, reason


def new_session(out, condition):
    root = pathlib.Path(out).expanduser()
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    session = root / (stamp + (f"-{condition}" if condition else ""))
    session.mkdir(mode=0o700)
    return session


def main():
    ap = argparse.ArgumentParser(
        description="Record one continuous reading take of a script."
    )
    ap.add_argument(
        "--script", required=True, help="the script read aloud (JSONL, a text per line)"
    )
    ap.add_argument(
        "--out",
        default="",
        help="parent folder of the take (default: <script dir>/takes)",
    )
    ap.add_argument(
        "--condition", default="quiet", help="label for the take, e.g. quiet, tv-on"
    )
    ap.add_argument(
        "--max-min", type=float, default=15.0, help="stop on its own after this long"
    )
    ap.add_argument(
        "--dry-run", action="store_true", help="check the script, record nothing"
    )
    a = ap.parse_args()
    script = pathlib.Path(a.script).expanduser().resolve()
    lines = script_lines(script)
    name = script.parent.name
    words = sum(len(d["text"].split()) for d in lines)
    sys.stdout.write(
        f"{name}: {len(lines)} lines, {words} words, about {words / 120:.0f} min\n"
    )
    if a.dry_run:
        return
    ws = wake_session()
    session = new_session(a.out or script.parent / "takes", a.condition)
    with tempfile.TemporaryDirectory(prefix="reading-") as tmp:
        files = render(ws, name, pathlib.Path(tmp))
        beep_end, stop_s, reason = record(ws, session, files, a.max_min * 60)
    pcm = (session / "session.raw").read_bytes()
    first, last = take_span(beep_end, stop_s, ws.MIC_RATE)
    ws.write_wav(session / "take.wav", ws.MIC_RATE, pcm[first:last])
    (session / "session.raw").unlink()
    meta = {"script": str(script), "name": name, "condition": a.condition,
            "started_utc": session.name[:16], "seconds": round((last - first) / 2 / ws.MIC_RATE, 2),
            "stopped_by": reason}  # fmt: skip
    (session / "meta.json").write_text(json.dumps(meta, indent=1) + "\n")
    sys.stdout.write(
        f"saved {meta['seconds']:.0f} s ({reason}): {session / 'take.wav'}\n"
    )


if __name__ == "__main__":
    main()
