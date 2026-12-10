#!/usr/bin/env python3
"""Recording session for wake-word and speaker training. Two modes.

Guided (the default): Iris speaks each instruction, beeps, and the clip after every beep
is kept with its label.

Free (--free): a few long takes. Iris speaks the instruction, one beep starts the take,
the mic records for the take's length and a double beep ends it. Each take is cut into
clips automatically at the pauses (an energy detector over 20 ms frames, relative to the
take's noise floor and the silence just before it) and every clip is labelled with the take it came from. The cuts
are not checked: the owner or Whisper must review the clips before they train anything.

Runs on the desk box, where the EMEET mic and speaker are. For the length of the session
it stops iris-listen (else every "Iris" would wake her) and starts it again at the end,
also on Ctrl-C. The mic is recorded as one continuous stream and each block is played as
one audio file, because the EMEET firmware hangs on rapid stream open/close. Guided clips
are cut from the session recording by the known beep times, with a margin each side.

Output (private voice recordings: never into a repo, the vault or an external service):
  <out>/<UTC stamp>/session.wav    the whole session, 16 kHz mono
  <out>/<UTC stamp>/takes/*.wav    --free only: each whole take, <n>-<slug>.wav
  <out>/<UTC stamp>/clips/*.wav    one clip per beep (guided) or per burst or chunk (free)
  <out>/<UTC stamp>/labels.csv     id,file,label,phrase,condition,start_s,end_s,take,note

usage: deploy/voice/record-wake-session.py [--free] [--dry-run] [--quick] [--condition NAME]
                                           [--out DIR]
"""

import argparse
import array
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

# The PipeWire source and sink (SRC and IRIS_SINK, as in ~/.config/iris/env); empty is the
# default device.
SOURCE = os.environ.get("SRC", "")
SINK = os.environ.get("IRIS_SINK", "")


def play_command(path):
    """The pw-play command for `path`, on IRIS_SINK when it is set."""
    return ["pw-play", *(["--target", SINK] if SINK else []), str(path)]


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

# --free: one long take per block. label, phrase, condition, seconds, instruction.
# A "negative" take is cut into 2 to 4 s chunks of talk; the others into one clip per call.
FREE_BLOCKS = [
    ("positive", "Iris", "desk", 120,
     ("Say Iris every two or three seconds, and vary it: normal, louder, tired, quick, drawn out. "
      "Keep going until the double beep.")),
    ("positive", "Hey Iris", "desk", 60,
     ("Now say Hey Iris every two or three seconds, and vary it: normal, louder, tired, quick, "
      "drawn out. Keep going until the double beep.")),
    ("positive", "Iris", "moving", 90,
     "Walk around the room, near and far, and keep saying Iris every few seconds."),
    ("negative", "normal talk", "desk", 180,
     ("Now talk normally without saying my name: read something aloud, describe your day, "
      "anything. Keep going until the double beep.")),
]  # fmt: skip
QUICK_TAKE_S = 15
TAKE_TRIM_S = (
    0.4  # dropped from the start of a take: the beep's tail and playback latency
)
DOUBLE_BEEP_GAP_S = 0.12
QUIET_LEAD_S = (
    2.0  # silence before a take's starting beep; the room's floor is read from it
)
QUIET_SKIP_S = 0.5  # the start of that silence, where the instruction's echo may linger

# Segmentation of a take (pure functions below, tested in test_record_wake_session.py)
FRAME_S = 0.02
FLOOR_PERCENTILE = 0.20  # the noise floor is this quantile of the take's frame levels
FLOOR_MARGIN_DB = 10  # speech is this much above the floor...
MIN_THRESHOLD_DB = -50  # ...but never below this level (dBFS)
MIN_GAP_S = 0.35  # a burst ends after this long below the threshold
MIN_BURST_S = 0.15  # shorter bursts are dropped
CLIP_PAD_S = 0.25  # each side of a clip
LONG_CALL_S = 2.5  # a call burst longer than this is flagged "long"
TALK_MIN_S = (
    2.0  # talk chunks: speech span of at least this much when a pause allows it
)
TALK_TARGET_S = 3.0  # the pause nearest this span is the cut
TALK_MAX_S = 4.0  # speech span at most this; with the padding a clip stays under 5 s
LABEL_COLUMNS = [
    "id",
    "file",
    "label",
    "phrase",
    "condition",
    "start_s",
    "end_s",
    "take",
    "note",
]


def plan_free(quick):
    """The free session's takes as dicts. --quick shortens every take to QUICK_TAKE_S."""
    return [
        {"label": label, "phrase": phrase, "condition": cond, "count": 1,
         "take_s": QUICK_TAKE_S if quick else secs, "window": QUICK_TAKE_S if quick else secs,
         "lead_s": QUIET_LEAD_S, "instruction": text + " Wait for the beep."}
        for label, phrase, cond, secs, text in FREE_BLOCKS
    ]  # fmt: skip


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


def frame_levels(pcm, rate, frame_s=FRAME_S):
    """RMS level in dBFS of each whole frame of 16-bit mono samples (digital silence is -100)."""
    samples = array.array("h", pcm[: len(pcm) // 2 * 2])
    if sys.byteorder == "big":
        samples.byteswap()
    n = max(1, int(rate * frame_s))
    levels = []
    for i in range(0, len(samples) - n + 1, n):
        rms = math.sqrt(sum(x * x for x in samples[i : i + n]) / n)
        levels.append(20 * math.log10(rms / 32768) if rms > 0 else -100.0)
    return levels


def speech_threshold(levels, quiet=None):
    """The take's own speech threshold: its noise floor plus FLOOR_MARGIN_DB, at least
    MIN_THRESHOLD_DB. The floor is the lower of the FLOOR_PERCENTILE quantile of the take's
    frame levels and the median level of `quiet` (frame levels of the silence just before the
    take, when given). The quantile alone fails on a take with pauses in under that share of
    its frames, such as steady talk: its floor lands on speech and nothing is found."""
    if not levels:
        return MIN_THRESHOLD_DB
    ordered = sorted(levels)
    floor = ordered[min(len(ordered) - 1, int(len(ordered) * FLOOR_PERCENTILE))]
    if quiet:
        floor = min(floor, sorted(quiet)[len(quiet) // 2])
    return max(MIN_THRESHOLD_DB, floor + FLOOR_MARGIN_DB)


def find_bursts(levels, threshold, frame_s=FRAME_S):
    """Speech bursts as (start_s, end_s): runs of frames above `threshold`. A burst ends after
    MIN_GAP_S below it (a shorter dip stays inside the burst); one under MIN_BURST_S is dropped."""
    gap = math.ceil(MIN_GAP_S / frame_s - 1e-9)
    shortest = math.ceil(MIN_BURST_S / frame_s - 1e-9)
    runs = []  # [first voiced frame, one past the last] of each burst so far
    for i in (i for i, level in enumerate(levels) if level > threshold):
        if (
            runs and i - runs[-1][1] < gap
        ):  # fewer than `gap` quiet frames since the last one
            runs[-1][1] = i + 1
        else:
            runs.append([i, i + 1])
    return [(s * frame_s, e * frame_s) for s, e in runs if e - s >= shortest]


def split_long(levels, start, end, frame_s=FRAME_S):
    """`start`..`end` (seconds) as pieces of at most TALK_MAX_S, cut at the quietest frame
    between TALK_MIN_S and TALK_MAX_S after the piece's start (nearest TALK_TARGET_S on a tie)."""
    pieces = []
    while end - start > TALK_MAX_S + 1e-9:
        first = int((start + TALK_MIN_S) / frame_s)
        last = min(len(levels) - 1, int((start + TALK_MAX_S) / frame_s))
        cut = min(
            range(first, last + 1),
            key=lambda i: (levels[i], abs(i * frame_s - start - TALK_TARGET_S)),
        )
        pieces.append((start, cut * frame_s))
        start = cut * frame_s
    pieces.append((start, end))
    return pieces


def chunk_end(pieces, i):
    """Index of the last piece of the talk chunk that starts at piece `i`: the one that gives
    a span nearest TALK_TARGET_S among those of TALK_MIN_S to TALK_MAX_S, else the furthest
    one within TALK_MAX_S."""
    options = []
    for j, piece in enumerate(pieces[i:], i):
        span = piece[1] - pieces[i][0]
        if span > TALK_MAX_S + 1e-9:
            break
        options.append((j, span))
    long_enough = [o for o in options if o[1] >= TALK_MIN_S]
    if not long_enough:
        return options[-1][0]
    return min(long_enough, key=lambda o: abs(o[1] - TALK_TARGET_S))[0]


def talk_chunks(bursts, levels, frame_s=FRAME_S):
    """Normal talk as chunks of speech (start_s, end_s): consecutive bursts grouped so that
    each chunk spans up to TALK_MAX_S, ending at the pause that gives the span nearest
    TALK_TARGET_S among those of at least TALK_MIN_S. A burst longer than TALK_MAX_S is first
    cut at its quietest frame. A chunk that no pause lets reach TALK_MIN_S is kept as it is."""
    pieces = [p for s, e in bursts for p in split_long(levels, s, e, frame_s)]
    chunks = []
    i = 0
    while i < len(pieces):
        j = chunk_end(pieces, i)
        chunks.append((pieces[i][0], pieces[j][1]))
        i = j + 1
    return chunks


def pad_clips(spans, total_s, pad=CLIP_PAD_S):
    """Each (start_s, end_s) widened by `pad` on both sides, clipped to the take 0..total_s."""
    return [(max(0.0, s - pad), min(total_s, e + pad)) for s, e in spans]


def segment_take(pcm, rate, talk, quiet_pcm=b""):
    """Clips of one take as (start_s, end_s, note) in seconds from the take's start. A call
    take (`talk` false) gives one clip per burst, a burst over LONG_CALL_S noted "long"
    (probably two calls run together); a talk take gives chunks from talk_chunks(), a chunk
    under TALK_MIN_S noted "short". `quiet_pcm` is the silence recorded before the take (see
    speech_threshold)."""
    levels = frame_levels(pcm, rate)
    quiet = frame_levels(quiet_pcm, rate) if quiet_pcm else None
    bursts = find_bursts(levels, speech_threshold(levels, quiet))
    spans = talk_chunks(bursts, levels) if talk else bursts
    if talk:
        notes = ["short" if e - s < TALK_MIN_S - 1e-9 else "" for s, e in spans]
    else:
        notes = ["long" if e - s > LONG_CALL_S else "" for s, e in spans]
    padded = pad_clips(spans, len(levels) * FRAME_S)
    return [(s, e, note) for (s, e), note in zip(padded, notes, strict=True)]


def build_take(b, speech, rate):
    """A free take's audio (instruction, lead-in, beep, silence for the take, double beep) and
    the one offset in seconds from its start at which the starting beep ends."""
    beep = tone(rate, BEEP_S, BEEP_HZ)
    audio = speech + silence(rate, b["lead_s"]) + beep
    start = len(audio) / 2 / rate
    audio += silence(rate, b["take_s"]) + beep + silence(rate, DOUBLE_BEEP_GAP_S) + beep
    return audio + silence(rate, 0.3), [start]


def build_block(b, speech, rate):
    """The block's audio (instruction, lead-in, then beep + window per clip) and the offsets
    in seconds from its start at which each beep ends. A free take (`take_s`) has one."""
    if "take_s" in b:
        return build_take(b, speech, rate)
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
        subprocess.run(play_command(path), check=True)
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
            *(["--target", SOURCE] if SOURCE else []),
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
        subprocess.run(play_command(done), check=False)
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
        out.writerow(LABEL_COLUMNS)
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
                    "",
                    "",
                ]
            )


def cut_take(session, pcm, t, item, condition, first_id):
    """One take of a free session: its WAV in takes/, its clips in clips/. The labels.csv rows
    for the clips (id from `first_id`, the take number `t`)."""
    b, beep_end = item
    cond = b["condition"] + (f"+{condition}" if condition else "")
    base = beep_end + TAKE_TRIM_S
    take = pcm[int(base * MIC_RATE) * 2 : int((beep_end + b["take_s"]) * MIC_RATE) * 2]
    q0 = max(0.0, beep_end - BEEP_S - b["lead_s"] + QUIET_SKIP_S)
    q1 = max(q0, beep_end - BEEP_S - 0.1)
    quiet = pcm[int(q0 * MIC_RATE) * 2 : int(q1 * MIC_RATE) * 2]
    tag = f"{b['label']}-{cond}-{slug(b['phrase'])}"
    write_wav(session / "takes" / f"{t}-{tag}.wav", MIC_RATE, take)
    rows = []
    for n, (s, e, note) in enumerate(
        segment_take(take, MIC_RATE, b["label"] == "negative", quiet), first_id
    ):
        name = f"{n:03d}-{tag}.wav"
        clip = take[int(s * MIC_RATE) * 2 : int(e * MIC_RATE) * 2]
        write_wav(session / "clips" / name, MIC_RATE, clip)
        row = [n, f"clips/{name}", b["label"], b["phrase"], cond]
        rows.append([*row, f"{base + s:.2f}", f"{base + e:.2f}", t, note])
    return rows


def cut_takes(session, pcm, items, condition):
    """Write takes/*.wav, clips/*.wav and labels.csv from a free session's audio. `items` are
    (take, session second at which its starting beep ended). Returns the number of clips."""
    n = 0
    with open(session / "labels.csv", "w", newline="") as f:
        out = csv.writer(f)
        out.writerow(LABEL_COLUMNS)
        for t, item in enumerate(items, 1):
            rows = cut_take(session, pcm, t, item, condition, n + 1)
            out.writerows(rows)
            n += len(rows)
    return n


def describe_free(blocks):
    secs = sum(
        len(b["instruction"]) / 15 + b["lead_s"] + b["take_s"] + 2 for b in blocks
    )
    lines = [f"{len(blocks)} free takes, about {secs / 60:.1f} min in all"]
    lines += [
        f"  take {n} {b['label']:8} {b['condition']:6} {b['take_s']:>3}s  {b['phrase']}"
        for n, b in enumerate(blocks, 1)
    ]
    return "\n".join(lines)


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


def new_session(out, condition, free=False):
    root = pathlib.Path(out).expanduser()
    root.mkdir(parents=True, exist_ok=True)
    os.chmod(root, 0o700)
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + (
        f"-{slug(condition)}" if condition else ""
    )
    (root / stamp / "clips").mkdir(parents=True, mode=0o700)
    if free:
        (root / stamp / "takes").mkdir(mode=0o700)
    return root / stamp


def main():
    ap = argparse.ArgumentParser(
        description="Wake-word recording session, guided or free (runs on the desk box)."
    )
    ap.add_argument(
        "--free",
        action="store_true",
        help="a few long takes cut into clips at the pauses, instead of a beep per clip",
    )
    ap.add_argument(
        "--dry-run", action="store_true", help="print the plan, record and play nothing"
    )
    ap.add_argument(
        "--quick",
        action="store_true",
        help="a test run: two clips per block, or with --free 15 s takes",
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
    blocks = plan_free(a.quick) if a.free else plan(a.quick)
    sys.stdout.write((describe_free if a.free else describe)(blocks) + "\n")
    if a.dry_run:
        return
    session = new_session(a.out, a.condition, a.free)
    with tempfile.TemporaryDirectory(prefix="wake-session-") as tmp:
        rendered, done = render(blocks, pathlib.Path(tmp))
        items = record_session(rendered, done, session / "session.raw")
    pcm = (session / "session.raw").read_bytes()
    write_wav(session / "session.wav", MIC_RATE, pcm)
    (session / "session.raw").unlink()
    if a.free:
        clips = cut_takes(session, pcm, items, a.condition)
        sys.stdout.write(
            f"{len(items)} takes, {clips} clips (unchecked: review before training), "
            f"{len(pcm) / 2 / MIC_RATE:.0f} s recorded: {session}\n"
        )
        return
    cut_clips(session, pcm, items, a.condition)
    sys.stdout.write(
        f"{len(items)} clips, {len(pcm) / 2 / MIC_RATE:.0f} s recorded: {session}\n"
    )


if __name__ == "__main__":
    main()
