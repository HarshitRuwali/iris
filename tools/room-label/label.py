#!/usr/bin/env python3
"""Nightly teacher labelling of the room clips on the GPU host. Standard library only.

    label.py [--room DIR | --wav-dir DIR] [--max-hours 1] [--max-clips N] [--gpu-budget S] [--skip-ids FILE]
             [--dry-run]

Picks the room clips (in the day directories `DIR/YYYY-MM-DD/` the listener writes; clips of
her own speech, `"speaking": true`, are left out) that have no label yet and are not in the
skip file, copies them to the GPU host, has two strong
recognisers (canary-1b-v2 and whisper-large-v3) transcribe them there while the GPU's usual
model is stopped, copies the labels back, appends them to `labels.jsonl` and deletes the
audio on the GPU host. The audio goes to the GPU host over SSH and nowhere else.

The GPU host is named by `--gpu-host` (or ROOM_LABEL_GPU_HOST); `--via` (ROOM_LABEL_VIA) is
an SSH jump host that runs the second `ssh` (for a GPU host this machine cannot key into).
Exit codes: 0 done or nothing to do, 1 failure, 2 usage, 3 failure and the GPU host's model
is not active afterwards.
"""

import argparse
import contextlib
import fcntl
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import wave
from datetime import UTC, datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
DATA = Path(os.environ.get("IRIS_DATA", Path.home() / ".local/share/iris"))
LLAMA_UNIT = "llama-server"


DAY_DIR = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


class Failure(Exception):
    """A step failed; the message says which, for the journal. `bad_ids` are clips the job
    named as the cause (they go to the skip file)."""

    def __init__(self, message, bad_ids=()):
        super().__init__(message)
        self.bad_ids = tuple(bad_ids)


def log(msg):
    print(
        f"{datetime.now(UTC).astimezone():%F %T} room-label: {msg}",
        file=sys.stderr,
        flush=True,
    )


def done_ids(labels):
    """The ids already in `labels.jsonl` (a missing file means none; a torn last line is skipped)."""
    ids = set()
    if Path(labels).exists():
        for line in Path(labels).read_text().splitlines():
            with contextlib.suppress(ValueError, KeyError, TypeError):
                ids.add(str(json.loads(line)["id"]))
    return ids


def load_skip(path):
    """The clip ids listed in the skip file, one per line (`#` starts a comment); none when the
    file is missing."""
    ids = set()
    with contextlib.suppress(OSError):
        for line in Path(path).read_text().splitlines():
            word = line.split("#", 1)[0].split()
            if word:
                ids.add(word[0])
    return ids


def add_skip(path, ids):
    """Append `ids` that are not in the skip file yet; returns how many were added."""
    new = sorted(set(map(str, ids)) - load_skip(path))
    if new:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        with Path(path).open("a") as f:
            f.write(
                "".join(
                    f"{i}  # failed the batch check {datetime.now(UTC):%F}\n"
                    for i in new
                )
            )
    return len(new)


def _wav_seconds(path):
    with wave.open(str(path)) as w:
        return w.getnframes() / w.getframerate()


def _day_clips(room, done):
    """(id, wav path, live transcript, seconds) for the clips of `room`'s day directories,
    oldest first. The json of an id in `done` is never opened, so a fully labelled day costs one
    directory listing. A clip of her own speech (`"speaking": true`) is left out."""
    try:
        days = sorted(
            e.name for e in os.scandir(room) if DAY_DIR.fullmatch(e.name) and e.is_dir()
        )
    except OSError:
        return
    for day in days:
        folder = Path(room) / day
        names = []
        with contextlib.suppress(OSError):
            names = os.listdir(folder)
        stems = sorted(
            (n[:-5] for n in names if n.endswith(".json") and not n.startswith(".")),
            key=lambda x: (len(x), x),
        )
        for stem in stems:
            if stem in done or not (stem.isascii() and stem.isdigit()):
                continue
            with contextlib.suppress(ValueError, KeyError, TypeError, OSError):
                r = json.loads((folder / f"{stem}.json").read_text())
                if r.get("speaking") is True:
                    continue
                wav = folder / str(r.get("wav") or stem + ".wav")
                yield stem, wav, str(r.get("text", "")), float(r["audio_s"])


def _candidates(room, wav_dir, done=()):
    """(id, wav path, live transcript, seconds) for each clip, oldest first; clips whose length
    or file cannot be read are skipped."""
    if wav_dir:
        live = {}
        index = Path(wav_dir) / "index.jsonl"
        if index.exists():
            for line in index.read_text().splitlines():
                with contextlib.suppress(ValueError, KeyError, TypeError):
                    r = json.loads(line)
                    live[r["file"]] = str(r.get("text", ""))
        for wav in sorted(Path(wav_dir).glob("*.wav")):
            if wav.stem in done:
                continue
            with contextlib.suppress(wave.Error, EOFError, OSError, ZeroDivisionError):
                yield wav.stem, wav, live.get(wav.name, ""), _wav_seconds(wav)
        return
    yield from _day_clips(room, done)


def pick(room, labels, min_s=0.4, max_hours=1.0, max_clips=None, wav_dir=None, skip=()):
    """The clips to label tonight, oldest first: long enough (`min_s`), with the wav present,
    not in `labels` or `skip`, and at most `max_hours` of audio (and `max_clips` clips) in total. A clip
    that would cross the cap ends the pick, so nothing later jumps the queue."""
    done = done_ids(labels) | set(skip)
    cap, total, out = max_hours * 3600.0, 0.0, []
    for cid, wav, live, secs in _candidates(room, wav_dir, done):
        if cid in done or secs < min_s or not Path(wav).is_file():
            continue
        if total + secs > cap or (max_clips and len(out) >= max_clips):
            break
        total += secs
        out.append({"id": cid, "wav": Path(wav), "live": live, "secs": secs})
    return out


class Gpu:
    """Commands and copies to the GPU host, through the jump host when there is one."""

    def __init__(self, host, via=None):
        self.host, self.via = host, via

    def argv(self, remote):
        """Local argv that runs the shell command `remote` on the GPU host."""
        if self.via:
            return ["ssh", self.via, "ssh", self.host, shlex.quote(remote)]
        return ["ssh", self.host, remote]

    def run(self, *args, check=True, timeout=120):
        r = subprocess.run(
            self.argv(shlex.join(args)),
            capture_output=True,
            text=True,
            timeout=timeout,
            stdin=subprocess.DEVNULL,
            check=False,
        )
        if check and r.returncode:
            raise Failure(
                f"remote {args[0]} failed ({r.returncode}): {r.stderr.strip()[-300:]}"
            )
        return r

    def rsync(self, src, dst, *extra):
        """rsync `src` (local, or `host:` prefixed with HOST) to `dst`; both are given with the
        literal word HOST where the GPU host goes."""
        ssh = f"ssh {self.via} ssh" if self.via else "ssh"
        spec = [
            a.replace("HOST", self.host + ":", 1) if a.startswith("HOST") else a
            for a in (src, dst)
        ]
        cmd = ["rsync", "-a", "--partial", "-e", ssh, *extra, *spec]
        r = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=3600,
            stdin=subprocess.DEVNULL,
            check=False,
        )
        if r.returncode:
            raise Failure(f"rsync failed ({r.returncode}): {r.stderr.strip()[-300:]}")


def stage(clips, dest):
    """Fill `dest` with symlinks to the clips' wavs and a manifest.jsonl for teach.py."""
    with (Path(dest) / "manifest.jsonl").open("w") as m:
        for c in clips:
            name = f"{c['id']}.wav"
            os.symlink(c["wav"], Path(dest) / name)
            m.write(
                json.dumps(
                    {"id": c["id"], "wav": name, "live": c["live"]}, ensure_ascii=False
                )
                + "\n"
            )


def append_labels(labels, lines, ids):
    """Append the result `lines` whose id is in `ids` and not yet labelled; returns the count."""
    have = done_ids(labels)
    new = []
    for line in lines:
        row = json.loads(line)
        if str(row["id"]) in ids and str(row["id"]) not in have:
            have.add(str(row["id"]))
            new.append(line.strip() + "\n")
    Path(labels).parent.mkdir(parents=True, exist_ok=True)
    with Path(labels).open("a") as f:
        f.write("".join(new))
        f.flush()
        os.fsync(f.fileno())
    return len(new)


def llama_state(gpu):
    """`systemctl is-active` of the GPU host's model service."""
    try:
        return (
            gpu.run(
                "systemctl", "is-active", LLAMA_UNIT, check=False, timeout=60
            ).stdout.strip()
            or "unknown"
        )
    except subprocess.SubprocessError:
        return "unreachable"


def remote_job(gpu, a, clips, name):
    """Copy the batch over, run run-gpu.sh as a unit, wait, fetch the labels. Returns the
    result lines and the meta dict; raises Failure."""
    home = gpu.run("sh", "-c", "echo $HOME").stdout.strip()
    work = f"{home}/build/iris-room-label"
    batch = f"{work}/batches/{name}"
    unit = f"iris-room-label-{name}"
    gpu.run("mkdir", "-p", batch)
    # Audio left by a run that died before its cleanup (the lock means no other run uses it).
    gpu.run("find", f"{work}/batches", "-name", "*.wav", "-delete", check=False)
    try:
        return _run_batch(gpu, a, clips, name, work, batch, unit)
    finally:
        # Nothing stays on the GPU host but the job's log, status and timings, whatever failed
        # (an ssh that broke too: best effort, and the next run sweeps the batches again).
        with contextlib.suppress(subprocess.SubprocessError, OSError):
            gpu.run(
                "find", batch, "-type", "f", "!", "-name", "log", "!", "-name", "status.json",
                "!", "-name", "meta.json", "-delete", check=False,
            )  # fmt: skip


def _run_batch(gpu, a, clips, name, work, batch, unit):
    """The body of `remote_job`: copy, run, wait, fetch."""
    gpu.rsync(
        str(HERE) + "/",
        f"HOST{work}/",
        "--include=teach.py",
        "--include=run-gpu.sh",
        "--exclude=*",
    )
    metrics = (
        HERE / "textmetrics.py"
    )  # installed beside the script, else the repository's tools/
    gpu.rsync(
        str(metrics if metrics.exists() else HERE.parent / "textmetrics.py"),
        f"HOST{work}/textmetrics.py",
    )
    stagedir = Path(tempfile.mkdtemp(prefix="iris-room-label-"))
    try:
        stage(clips, stagedir)
        log(f"copying {len(clips)} clips to the GPU host")
        gpu.rsync(f"{stagedir}/", f"HOST{batch}/", "-L")
    finally:
        shutil.rmtree(stagedir, ignore_errors=True)
    # TimeoutStopSec: run-gpu.sh's exit trap waits up to 300 s for the model to load again.
    gpu.run(
        "sudo", "-n", "systemd-run", f"--unit={unit}", "--collect", "--property=TimeoutStopSec=360",
        f"--setenv=W={work}", f"--setenv=BATCH={name}", f"--setenv=GPU_BUDGET_S={a.gpu_budget}", f"--setenv=VENV={a.venv or work + '/../iris-asr-ft/venv'}",
        "bash", f"{work}/run-gpu.sh",
    )  # fmt: skip
    status = wait_status(gpu, unit, f"{batch}/status.json", a.timeout)
    if status.get("state") != "ok":
        tail = gpu.run("tail", "-n", "15", f"{batch}/log", check=False).stdout.strip()
        raise Failure(
            f"GPU job failed (rc {status.get('rc')}); log tail:\n{tail}",
            bad_ids=bad_ids(gpu, batch, {c["id"] for c in clips}),
        )
    out = Path(tempfile.mkdtemp(prefix="iris-room-label-out-"))
    try:
        gpu.rsync(f"HOST{batch}/out.jsonl", f"{out}/out.jsonl")
        gpu.rsync(f"HOST{batch}/meta.json", f"{out}/meta.json")
        lines = (out / "out.jsonl").read_text().splitlines()
        meta = json.loads((out / "meta.json").read_text())
    finally:
        shutil.rmtree(out, ignore_errors=True)
    return lines, meta


def bad_ids(gpu, batch, wanted):
    """The clip ids `teach.py check` wrote to the batch's bad.json (only ids of this batch);
    none when the job named no clip or the file cannot be read."""
    with contextlib.suppress(
        subprocess.SubprocessError, OSError, ValueError, KeyError, TypeError
    ):
        r = gpu.run("cat", f"{batch}/bad.json", check=False)
        if r.returncode == 0:
            return sorted({str(i) for i in json.loads(r.stdout)["bad"]} & wanted)
    return []


def wait_status(gpu, unit, status_file, timeout):
    """Poll until the unit has written its status file; stop the unit (its trap restores the
    model) on timeout or when the unit vanished without one."""
    t0, gone = time.time(), 0
    while time.time() - t0 < timeout:
        time.sleep(15)
        r = gpu.run("cat", status_file, check=False)
        if r.returncode == 0 and r.stdout.strip():
            return json.loads(r.stdout)
        active = gpu.run("systemctl", "is-active", unit, check=False).stdout.strip()
        gone = gone + 1 if active in ("inactive", "failed") else 0
        if (
            gone >= 3
        ):  # three polls without a status file: the unit died before its trap
            raise Failure(f"unit {unit} is {active} and wrote no status")
    gpu.run("sudo", "-n", "systemctl", "stop", unit, check=False, timeout=300)
    raise Failure(f"GPU job still running after {timeout} s; unit stopped")


def main(argv=None):
    env = os.environ.get
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument(
        "--room",
        default=env("IRIS_ROOM_DIR", str(DATA / "room")),
        help="room clip dir (<ms>.wav + <ms>.json)",
    )
    p.add_argument(
        "--wav-dir",
        help="label a plain dir of wavs instead (live text from its index.jsonl if any)",
    )
    p.add_argument("--labels-dir", default=str(DATA / "room-labels"))
    p.add_argument(
        "--max-hours", type=float, default=1.0, help="audio cap per run (default 1)"
    )
    p.add_argument("--max-clips", type=int, help="clip cap per run")
    p.add_argument(
        "--gpu-budget",
        type=int,
        default=1200,
        help="most seconds the GPU host's model may be stopped for (default 1200)",
    )
    p.add_argument("--min-seconds", type=float, default=0.4)
    p.add_argument(
        "--skip-ids",
        help="file of clip ids to leave out, one per line, # comments (default: skip.txt in "
        "the labels dir; a failed batch check adds the clips it names)",
    )
    p.add_argument("--gpu-host", default=env("ROOM_LABEL_GPU_HOST"))
    p.add_argument(
        "--via",
        default=env("ROOM_LABEL_VIA"),
        help="jump host that runs the ssh to the GPU host",
    )
    p.add_argument(
        "--venv", default=env("ROOM_LABEL_VENV"), help="NeMo venv on the GPU host"
    )
    p.add_argument(
        "--timeout", type=int, default=3600, help="seconds to wait for the GPU job"
    )
    p.add_argument(
        "--pause-file", default=str(Path.home() / ".config/iris/room-label-paused")
    )
    p.add_argument("--dry-run", action="store_true", help="print the pick and stop")
    a = p.parse_args(argv)
    ldir = Path(a.labels_dir)
    labels = ldir / "labels.jsonl"
    a.skip_ids = a.skip_ids or str(ldir / "skip.txt")
    if Path(a.pause_file).exists() and not a.dry_run:
        log(f"paused ({a.pause_file} exists); nothing done")
        return 0
    clips = pick(
        a.room,
        labels,
        a.min_seconds,
        a.max_hours,
        a.max_clips,
        a.wav_dir,
        load_skip(a.skip_ids),
    )
    audio = sum(c["secs"] for c in clips)
    log(f"{len(clips)} clips to label, {audio / 60:.1f} min of audio")
    if a.dry_run or not clips:
        return 0
    if not a.gpu_host:
        print("room-label: set --gpu-host or ROOM_LABEL_GPU_HOST", file=sys.stderr)
        return 2
    ldir.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (ldir / ".lock").open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            log("another run holds the lock; nothing done")
            return 0
        return run_locked(a, clips, ldir)


def run_locked(a, clips, ldir):
    """Label `clips` on the GPU host (the caller holds the lock); the exit code."""
    gpu, name = Gpu(a.gpu_host, a.via), datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    t0, failure = time.time(), None
    before = llama_state(gpu)
    try:
        lines, meta = remote_job(gpu, a, clips, name)
        n = append_labels(ldir / "labels.jsonl", lines, {c["id"] for c in clips})
        with (ldir / "runs.jsonl").open("a") as f:
            f.write(json.dumps({"batch": name, "labelled": n, **meta}) + "\n")
        log(
            f"{n} labels added; {meta['merge']['agree']}/{meta['merge']['clips']} agree; GPU held {meta['gpu_s']} s; {time.time() - t0:.0f} s in all"
        )
    except (Failure, subprocess.SubprocessError, OSError, ValueError, KeyError) as e:
        failure = e
        added = add_skip(a.skip_ids, getattr(e, "bad_ids", ()))
        if added:
            log(f"{added} clips named by the batch check added to {a.skip_ids}")
    state = llama_state(gpu)
    log(f"{LLAMA_UNIT} on the GPU host: {state}")
    if failure:
        print(f"room-label: FAILED: {failure}", file=sys.stderr)
        return 3 if (state != "active" and before == "active") else 1
    return 0 if (state == "active" or before != "active") else 3


if __name__ == "__main__":
    sys.exit(main())
