#!/usr/bin/env python3
"""Records the desk microphone and the speaker's own playback together, only while music plays.

    capture.py [--out DIR] [--mic SOURCE] [--sink SINK] [--pause-file FILE]
               [--keep-days 7] [--max-gb 2] [--segment-s 120] [--min-s 1] [--dry-run]

Echo cancellation needs the signal the speaker played (the reference) next to what the
microphone heard. This is the collector for that pair. While Soloist is the active Connect
device and plays, it opens two PipeWire capture streams at 16 kHz mono s16: the EMEET
microphone (`--mic`, default $SRC) and the monitor of the EMEET playback sink (`--sink`,
default $IRIS_SINK), whose monitor carries exactly what is sent to the speaker, Iris's own
voice included. Nothing is opened while no music plays, and a stretch of music is closed
`--grace-s` after the music stops.

Output (private: directory 0700, files 0600), one pair per segment of at most `--segment-s`:

    <epoch ms>-music.wav    stereo 16 kHz s16, channel 0 the microphone, channel 1 the reference
    <epoch ms>-music.json   {"start_ms", "frames", "mic_open_s", "ref_open_s", ...}

The two streams are one PipeWire graph on one USB clock, so the samples stay aligned from the
first frame; what is not known is the offset at the start (each `pw-record` starts a few
milliseconds apart) and the playback-to-microphone delay, which `aec.py` estimates offline.
`mic_open_s` and `ref_open_s` (CLOCK_MONOTONIC, seconds) are the moments each stream delivered
its first byte.

Everything in the room is recorded while music plays, not only the owner's voice, so this is
not the speech corpus (`iris-corpus`, owner only). Rules kept here:

- `--pause-file` (default ~/.config/iris/corpus-paused): while it exists nothing is recorded
  and an open segment is closed. `touch` it to pause, delete it to resume.
- Clips older than `--keep-days` (7) are deleted, and the oldest are deleted until the
  directory is under `--max-gb` (2). Both run at start and after every segment.
- The audio never leaves the machine; nothing here uploads it.

Standard library only. Exit codes: 0 stopped by a signal, 2 usage.
"""

import argparse
import json
import os
import queue
import signal
import subprocess
import sys
import threading
import time
import wave

RATE = 16000
CHUNK_FRAMES = 320  # 20 ms
CHUNK_BYTES = CHUNK_FRAMES * 2
HOME = os.path.expanduser("~")
DEFAULT_OUT = os.path.join(HOME, ".local/share/iris/echo-capture")
DEFAULT_PAUSE = os.path.join(HOME, ".config/iris/corpus-paused")


def music_playing(timeout=2.0):
    """True when Soloist is the active Connect device and its state is `playing`."""
    try:
        r = subprocess.run(
            ["soloist", "ctl", "now", "--json"],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        d = json.loads(r.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        return False
    return d.get("status") == "playing" and bool(d.get("is_active"))


def mic_argv(source):
    argv = ["pw-record"]
    if source:
        argv += ["--target", source]
    return argv + [
        "--raw",
        "--rate",
        str(RATE),
        "--channels",
        "1",
        "--format",
        "s16",
        "-",
    ]


def monitor_argv(sink):
    """The monitor of a playback sink: what is sent to the speaker, before the hardware."""
    argv = ["pw-record"]
    if sink:
        argv += ["--target", sink]
    argv += ["-P", "stream.capture.sink=true"]
    return argv + [
        "--raw",
        "--rate",
        str(RATE),
        "--channels",
        "1",
        "--format",
        "s16",
        "-",
    ]


class Stream:
    """One child process whose stdout is s16le PCM, read in 20 ms chunks by a thread."""

    def __init__(self, argv):
        self.proc = subprocess.Popen(
            argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
        )
        self.q = queue.Queue(maxsize=500)  # 10 s
        self.first_s = None
        self.dead = False
        threading.Thread(target=self._pump, daemon=True).start()

    def _pump(self):
        out = self.proc.stdout
        while True:
            buf = out.read(CHUNK_BYTES)
            if len(buf) < CHUNK_BYTES:
                self.dead = True
                self.q.put(None)
                return
            if self.first_s is None:
                self.first_s = time.monotonic()
            try:
                self.q.put(buf, timeout=5)
            except queue.Full:
                self.dead = True
                return

    def get(self, timeout):
        try:
            return self.q.get(timeout=timeout)
        except queue.Empty:
            return None

    def close(self):
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        self.proc.stdout.close()


def interleave(mic, ref):
    """Two mono s16le chunks of equal length as one stereo chunk (L mic, R ref)."""
    out = bytearray(len(mic) * 2)
    out[0::4] = mic[0::2]
    out[1::4] = mic[1::2]
    out[2::4] = ref[0::2]
    out[3::4] = ref[1::2]
    return bytes(out)


def dir_files(out):
    """[(path, mtime, size)] of the capture files in `out`, oldest first."""
    rows = []
    for name in os.listdir(out):
        if not name.endswith("-music.wav") and not name.endswith("-music.json"):
            continue
        p = os.path.join(out, name)
        if os.path.exists(p):
            st = os.stat(p)
            rows.append((p, st.st_mtime, st.st_size))
    return sorted(rows, key=lambda r: r[1])


def prune(out, keep_days, max_bytes, now=None, keep=()):
    """Delete files older than `keep_days`, then the oldest until `out` holds at most
    `max_bytes`. Files in `keep` (the open segment) are never touched. Returns the paths."""
    now = time.time() if now is None else now
    gone = []
    rows = [r for r in dir_files(out) if r[0] not in keep]
    for p, mt, _ in rows:
        if now - mt > keep_days * 86400:
            os.unlink(p)
            gone.append(p)
    rows = [r for r in rows if r[0] not in gone]
    total = sum(r[2] for r in rows)
    for p, _, size in rows:
        if total <= max_bytes:
            break
        os.unlink(p)
        gone.append(p)
        total -= size
    return gone


def private_dir(path):
    os.makedirs(path, mode=0o700, exist_ok=True)
    os.chmod(path, 0o700)


class Collector:
    def __init__(self, a, spawn_mic=None, spawn_ref=None, playing=music_playing):
        self.a = a
        self.spawn_mic = spawn_mic or (lambda: Stream(mic_argv(a.mic)))
        self.spawn_ref = spawn_ref or (lambda: Stream(monitor_argv(a.sink)))
        self.playing = playing
        self.stop = False
        self.max_bytes = int(a.max_gb * 1e9)
        self.last_ms = 0

    def paused(self):
        return os.path.exists(self.a.pause_file)

    def should_record(self):
        return not self.paused() and self.playing()

    def next_chunk(self, mic, ref, st):
        """The next stereo chunk, or None when the stretch is over (the music stopped past the
        grace period, a pause, a stop signal, or a stream ended or stalled)."""
        a = self.a
        if self.stop:
            return None
        now = time.monotonic()
        if now - st["checked"] >= a.poll_s:
            st["checked"] = now
            if self.paused():
                return None
            if self.playing():
                st["music"] = now
            elif now - st["music"] > a.grace_s:
                return None
        m, r = mic.get(2.0), ref.get(2.0)
        if m is None or r is None:
            return None
        return interleave(m, r)

    def write_segment(self, first, mic, ref, st):
        """One WAV and its sidecar, from `first` on, until it holds `segment_s` or the
        stretch ends. Returns False when the stretch is over."""
        a = self.a
        self.last_ms = start_ms = max(int(time.time() * 1000), self.last_ms + 1)
        path = os.path.join(a.out, f"{start_ms}-music.wav")
        frames, more = 0, True
        with open(path, "xb") as raw, wave.open(raw, "wb") as w:
            os.fchmod(raw.fileno(), 0o600)
            w.setnchannels(2)
            w.setsampwidth(2)
            w.setframerate(RATE)
            chunk = first
            while chunk is not None:
                w.writeframes(chunk)
                frames += len(chunk) // 4
                if frames >= a.segment_s * RATE:
                    break
                chunk = self.next_chunk(mic, ref, st)
            more = chunk is not None
        meta = {
            "start_ms": start_ms,
            "frames": frames,
            "rate": RATE,
            "channels": ["mic", "reference"],
            "mic_open_s": mic.first_s,
            "ref_open_s": ref.first_s,
        }
        meta_path = path[:-4] + ".json"
        with open(meta_path, "w") as f:
            os.fchmod(f.fileno(), 0o600)
            json.dump(meta, f)
        if frames < a.min_s * RATE:  # the tail of a stretch cut at a segment boundary
            os.unlink(path)
            os.unlink(meta_path)
        else:
            log(f"segment {os.path.basename(path)} {frames / RATE:.1f} s")
        for p in prune(a.out, a.keep_days, self.max_bytes):
            log(f"pruned {os.path.basename(p)}")
        return more

    def record_stretch(self):
        """Records until the music stops (plus the grace period), a pause or a stall."""
        mic, ref = self.spawn_mic(), self.spawn_ref()
        now = time.monotonic()
        st = {"music": now, "checked": 0.0}
        try:
            first = self.next_chunk(mic, ref, st)
            while first is not None and self.write_segment(first, mic, ref, st):
                first = self.next_chunk(mic, ref, st)
        finally:
            mic.close()
            ref.close()

    def run(self):
        private_dir(self.a.out)
        prune(self.a.out, self.a.keep_days, self.max_bytes)
        while not self.stop:
            if self.should_record():
                log("music playing: recording")
                try:
                    self.record_stretch()
                except OSError as e:
                    log(f"capture failed: {e}")
                    self.sleep(
                        30
                    )  # the EMEET firmware hangs on rapid stream open and close
                else:
                    self.sleep(self.a.cool_s)
            else:
                self.sleep(self.a.poll_s)

    def sleep(self, s):
        end = time.monotonic() + s
        while not self.stop and time.monotonic() < end:
            time.sleep(min(0.25, max(0.0, end - time.monotonic())))


def log(msg):
    print(msg, flush=True)


def parser():
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--out", default=os.environ.get("ECHO_CAPTURE_DIR", DEFAULT_OUT))
    p.add_argument(
        "--mic", default=os.environ.get("SRC"), help="PipeWire source (default $SRC)"
    )
    p.add_argument(
        "--sink",
        default=os.environ.get("IRIS_SINK"),
        help="PipeWire sink (default $IRIS_SINK)",
    )
    p.add_argument(
        "--pause-file", default=os.environ.get("CORPUS_PAUSE_FILE", DEFAULT_PAUSE)
    )
    p.add_argument(
        "--min-s", type=float, default=1.0, help="drop segments shorter than this"
    )
    p.add_argument("--keep-days", type=float, default=7.0)
    p.add_argument("--max-gb", type=float, default=2.0)
    p.add_argument("--segment-s", type=float, default=120.0)
    p.add_argument(
        "--poll-s", type=float, default=5.0, help="how often the music state is read"
    )
    p.add_argument(
        "--grace-s",
        type=float,
        default=20.0,
        help="keep recording this long after the music stops",
    )
    p.add_argument(
        "--cool-s", type=float, default=10.0, help="wait between two stretches"
    )
    p.add_argument(
        "--dry-run", action="store_true", help="print the capture commands and exit"
    )
    return p


def main(argv=None):
    a = parser().parse_args(argv)
    if a.dry_run:
        print("mic    :", " ".join(mic_argv(a.mic)))
        print("monitor:", " ".join(monitor_argv(a.sink)))
        print(
            f"out    : {a.out} (0700), keep {a.keep_days} d, cap {a.max_gb} GB, pause file {a.pause_file}"
        )
        return 0
    os.umask(0o077)
    c = Collector(a)

    def stop(_sig, _frm):
        c.stop = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    c.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
