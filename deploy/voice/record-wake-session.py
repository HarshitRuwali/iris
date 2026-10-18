#!/usr/bin/env python3
"""Guided recording session for wake-word training: Iris speaks each instruction, beeps,
and the clip after every beep is kept with its label.

Runs on the desk box, where the EMEET mic and speaker are. For the length of the session
it stops iris-listen (else every "Iris" would wake her) and starts it again at the end,
also on Ctrl-C. The mic is recorded as one continuous stream and each block is played as
one audio file, because the EMEET firmware hangs on rapid stream open/close. Clips are cut
from the session recording by the known beep times, with a margin each side.

Output (private voice recordings: never into a repo, the vault or an external service):
  <out>/<UTC stamp>/session.wav    the whole session, 16 kHz mono
  <out>/<UTC stamp>/clips/*.wav    one clip per beep
  <out>/<UTC stamp>/labels.csv     id,file,label,phrase,condition,start_s,end_s

usage: deploy/voice/record-wake-session.py [--dry-run] [--quick] [--condition NAME] [--out DIR]
"""

import argparse
import csv
import json
import math
import os
import pathlib
import re
import socket
import struct
import subprocess
import sys
import tempfile
import time
import wave

SOURCE = os.environ.get(
    "SRC",
    "alsa_input.usb-EMEET_OfficeCore_M0_Plus_EMEET_OfficeCore_M0_Plus_EM140c8d78cae8a613-00.mono-fallback",
)
SINK = os.environ.get(
    "IRIS_SINK",
    "alsa_output.usb-EMEET_OfficeCore_M0_Plus_EMEET_OfficeCore_M0_Plus_EM140c8d78cae8a613-00.analog-stereo",
)
LISTENER = "iris-listen.service"
MIC_RATE = 16000
BEEP_S = 0.12
BEEP_HZ = 880
PAD_BEFORE_S = 0.3  # clip margin before the beep ends (playback latency varies)
PAD_AFTER_S = 0.5
TTS_TIMEOUT_S = 30
REPLY_MAX = 65536
DONE_TEXT = "That's all. Thank you. I'm listening again."

# label, phrase, condition, clips, seconds after each beep, lead-in seconds, instruction
POSITIVE_BLOCKS = [
    ("Iris", "desk", 15, 2.0, 0.8,
     "Wake word training. After each beep, say: Iris. Just the name, in your normal voice."),
    ("Hey Iris", "desk", 15, 2.0, 0.8, "Now after each beep, say: Hey Iris."),
    ("Iris, <request>", "desk", 6, 4.0, 0.8,
     "Now say Iris, then a short request, the way you would really ask. For example: Iris, what time is it."),
    ("Hey Iris, <request>", "desk", 6, 4.0, 0.8, "Now say Hey Iris, then a short request."),
    ("Okay Iris", "desk", 5, 2.0, 0.8, "Now say: Okay Iris."),
    ("Iris", "soft", 6, 2.0, 0.8, "Now quietly, as if someone is asleep nearby. Say: Iris."),
    ("Hey Iris", "soft", 6, 2.0, 0.8, "Still quietly. Say: Hey Iris."),
    ("Iris", "far", 8, 2.5, 10.0,
     "Now walk to the far side of the room, about three metres away. Beeps start in ten seconds. Say: Iris."),
    ("Hey Iris", "far", 8, 2.5, 0.8, "From over there, say: Hey Iris."),
]  # fmt: skip
# words that sound like the name and must not wake her
NEGATIVE_WORDS = [
    "it is",
    "here it is",
    "is it",
    "Irish",
    "virus",
    "I rest",
    "a risk",
    "Alice",
    "eyes",
    "I see",
    "Paris",
]
NEGATIVE_INTRO = (
    "Come back to the desk. Now some words that must not wake me. Repeat each one. "
)


def plan(quick):
    """The session's blocks as dicts. --quick keeps two clips per block and two negatives."""
    blocks = [
        {"label": "positive", "phrase": p, "condition": c, "count": 2 if quick else k,
         "window": w, "lead_s": lead, "instruction": text}
        for p, c, k, w, lead, text in POSITIVE_BLOCKS
    ]  # fmt: skip
    words = (
        NEGATIVE_WORDS[:2] if quick else [w for w in NEGATIVE_WORDS for _ in range(2)]
    )
    for i, word in enumerate(words):
        intro = NEGATIVE_INTRO if i == 0 else ""
        blocks.append({"label": "negative", "phrase": word, "condition": "desk", "count": 1,
                       "window": 2.0, "lead_s": 0.4, "instruction": f"{intro}Say: {word}."})  # fmt: skip
    return blocks


def slug(text):
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-") or "x"


def tts_socket_path():
    runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    return os.environ.get("IRIS_TTS_SOCKET") or os.path.join(runtime, "iris-tts.sock")


def read_reply(conn):
    """The first line `conn` sends, at most REPLY_MAX bytes."""
    data = b""
    for _ in range(REPLY_MAX // 4096 + 1):
        chunk = conn.recv(4096)
        data += chunk
        if not chunk or b"\n" in data:
            break
    return data.split(b"\n", 1)[0]


def synthesize(text, out):
    """Speak `text` into the WAV file `out` with the resident iris-tts; exits when it cannot."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(TTS_TIMEOUT_S)
        conn.connect(tts_socket_path())  # nosafe: SAFE401
        conn.sendall(json.dumps({"text": text, "out": str(out)}).encode() + b"\n")
        reply = json.loads(read_reply(conn) or b"{}")
    if not (isinstance(reply, dict) and reply.get("ok") is True):
        sys.exit(f"iris-tts failed: {str(reply)[:200]}")


def read_pcm(path):
    """(rate, mono 16-bit samples as bytes) of a WAV file."""
    with wave.open(str(path)) as w:
        if w.getsampwidth() != 2 or w.getnchannels() != 1:
            sys.exit(f"{path}: expected mono 16-bit audio")
        return w.getframerate(), w.readframes(w.getnframes())


def write_wav(path, rate, pcm):
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm)


def tone(rate, seconds, hz):
    """A sine beep with 10 ms fades, as 16-bit samples."""
    n = int(rate * seconds)
    fade = max(1, int(rate * 0.01))
    env = [min(1.0, i / fade, (n - 1 - i) / fade) for i in range(n)]
    return b"".join(
        struct.pack("<h", int(12000 * env[i] * math.sin(2 * math.pi * hz * i / rate)))
        for i in range(n)
    )


def silence(rate, seconds):
    return b"\x00\x00" * int(rate * seconds)


def build_block(b, speech, rate):
    """The block's audio (instruction, lead-in, then beep + window per clip) and the offsets
    in seconds from its start at which each beep ends."""
    audio = speech + silence(rate, b["lead_s"])
    ends = []
    beep = tone(rate, BEEP_S, BEEP_HZ)
    for _ in range(b["count"]):
        audio += beep
        ends.append(len(audio) / 2 / rate)
        audio += silence(rate, b["window"])
    return audio, ends


def render(blocks, tmp):
    """Each block as a WAV file in `tmp`, with its beep offsets, plus the closing line.
    Done before the listener is touched, so a TTS failure changes nothing."""
    rendered = []
    for i, b in enumerate(blocks):
        synthesize(b["instruction"], tmp / f"say-{i}.wav")
        rate, speech = read_pcm(tmp / f"say-{i}.wav")
        audio, ends = build_block(b, speech, rate)
        write_wav(tmp / f"block-{i}.wav", rate, audio)
        rendered.append((b, tmp / f"block-{i}.wav", ends))
    synthesize(DONE_TEXT, tmp / "done.wav")
    return rendered, tmp / "done.wav"


def systemctl(*args):
    return subprocess.run(
        ["systemctl", "--user", *args], check=False, capture_output=True, text=True
    )


def play_blocks(rendered, t0):
    """Play every block; the (block, beep end in session seconds) of each clip."""
    items = []
    for b, path, ends in rendered:
        start = time.monotonic() - t0
        subprocess.run(["pw-play", "--target", SINK, str(path)], check=True)
        items.extend((b, start + end) for end in ends)
        sys.stdout.write(f"  done: {b['condition']} {b['phrase']} x{b['count']}\n")
        sys.stdout.flush()
    return items


def record_session(rendered, done, raw):
    """Stop the listener, record the mic to `raw` while the blocks play, start it again."""
    was_active = systemctl("is-active", LISTENER).stdout.strip() == "active"
    rec = None
    try:
        if was_active:
            systemctl("stop", LISTENER)
        cmd = [
            "pw-record",
            "--target",
            SOURCE,
            "--raw",
            "--rate",
            str(MIC_RATE),
            "--channels",
            "1",
            "--format",
            "s16",
        ]
        rec = subprocess.Popen([*cmd, str(raw)], stdin=subprocess.DEVNULL)
        t0 = time.monotonic()
        time.sleep(1.0)
        items = play_blocks(rendered, t0)
        subprocess.run(["pw-play", "--target", SINK, str(done)], check=False)
        time.sleep(0.5)
    finally:
        if rec is not None:
            rec.terminate()
            rec.wait(timeout=10)
        if was_active:
            systemctl("start", LISTENER)
    return items


def cut_clips(session, pcm, items, condition):
    """Write clips/*.wav and labels.csv from the session audio."""
    with open(session / "labels.csv", "w", newline="") as f:
        out = csv.writer(f)
        out.writerow(["id", "file", "label", "phrase", "condition", "start_s", "end_s"])
        for n, (b, beep_end) in enumerate(items, 1):
            s = max(0.0, beep_end - PAD_BEFORE_S)
            e = beep_end + b["window"] + PAD_AFTER_S
            cond = b["condition"] + (f"+{condition}" if condition else "")
            name = f"{n:03d}-{b['label']}-{cond}-{slug(b['phrase'])}.wav"
            write_wav(
                session / "clips" / name,
                MIC_RATE,
                pcm[int(s * MIC_RATE) * 2 : int(e * MIC_RATE) * 2],
            )
            out.writerow(
                [
                    n,
                    f"clips/{name}",
                    b["label"],
                    b["phrase"],
                    cond,
                    f"{s:.2f}",
                    f"{e:.2f}",
                ]
            )


def describe(blocks):
    total = sum(b["count"] for b in blocks)
    pos = sum(b["count"] for b in blocks if b["label"] == "positive")
    secs = sum(
        b["count"] * (BEEP_S + b["window"])
        + b["lead_s"]
        + 1
        + len(b["instruction"]) / 15
        for b in blocks
    )
    lines = [
        f"{len(blocks)} blocks, {total} clips ({pos} positive, {total - pos} negative), about {secs / 60:.0f} min"
    ]
    lines += [
        f"  {b['label']:8} {b['condition']:5} x{b['count']:<2} {b['window']}s  {b['phrase']}"
        for b in blocks
    ]
    return "\n".join(lines)


def new_session(out, condition):
    root = pathlib.Path(out).expanduser()
    root.mkdir(parents=True, exist_ok=True)
    os.chmod(root, 0o700)
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + (
        f"-{slug(condition)}" if condition else ""
    )
    (root / stamp / "clips").mkdir(parents=True, mode=0o700)
    return root / stamp


def main():
    ap = argparse.ArgumentParser(
        description="Guided wake-word recording session (runs on the desk box)."
    )
    ap.add_argument(
        "--dry-run", action="store_true", help="print the plan, record and play nothing"
    )
    ap.add_argument(
        "--quick",
        action="store_true",
        help="two clips per block (a test run, about two minutes)",
    )
    ap.add_argument(
        "--condition",
        default="",
        help="label added to every clip's condition, e.g. tv-on",
    )
    ap.add_argument(
        "--out",
        default="~/.local/share/iris/wake-sessions",
        help="parent folder of the session",
    )
    a = ap.parse_args()
    blocks = plan(a.quick)
    sys.stdout.write(describe(blocks) + "\n")
    if a.dry_run:
        return
    session = new_session(a.out, a.condition)
    with tempfile.TemporaryDirectory(prefix="wake-session-") as tmp:
        rendered, done = render(blocks, pathlib.Path(tmp))
        items = record_session(rendered, done, session / "session.raw")
    pcm = (session / "session.raw").read_bytes()
    write_wav(session / "session.wav", MIC_RATE, pcm)
    (session / "session.raw").unlink()
    cut_clips(session, pcm, items, a.condition)
    sys.stdout.write(
        f"{len(items)} clips, {len(pcm) / 2 / MIC_RATE:.0f} s recorded: {session}\n"
    )


if __name__ == "__main__":
    main()
