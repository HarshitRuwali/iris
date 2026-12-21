#!/usr/bin/env python3
"""Runs a wake-model job on the GPU host. Standard library only.

    gpu.py setup                              build the Python environment there (no GPU taken)
    gpu.py teach --batch DIR --audio DIR      teacher transcripts of the clips the manifest in DIR names
    gpu.py features --batch DIR --audio DIR --models DIR   embeddings of every clip, augmented (CPU only)
    gpu.py train --batch DIR [--args "..."]   train and score the heads on the features of the batch
    gpu.py clean                              delete everything this tool put on the GPU host

`DIR` is a local folder with the files the job reads (`teach`: `manifest.jsonl` and the wavs it names;
`train`: the feature shards `features.py` wrote). It is copied to the GPU host, the job runs there
as a transient system unit (`run-gpu.sh`, which stops the model server for the run and always
starts it again), the results come back into `DIR/results/` and the copy of the batch is deleted.
The training data goes to the GPU host over SSH and nowhere else.

The GPU host is named by `--gpu-host` (WAKE_MODEL_GPU_HOST) and `--via` (WAKE_MODEL_VIA) is the SSH
jump host that runs the second `ssh`.
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
JOB_FILES = {
    "teach": ["teach.py"],
    "train": ["train.py", "heads.py"],
    "features": ["features.py"],
    "setup": [],
}
COMMON = ["run-gpu.sh", "requirements-gpu.lock"]
RESULTS = {"teach": ["teacher.jsonl"], "features": [], "train": ["results"]}


class Gpu:
    def __init__(self, host: str, via: str):
        self.host, self.via = host, via
        self.home = self.run("echo $HOME").strip()
        self.w = f"{self.home}/iris-wake-model"

    def _ssh(self, remote: str) -> list[str]:
        if self.via:
            return ["ssh", self.via, "ssh", self.host, shlex.quote(remote)]
        return ["ssh", self.host, remote]

    def run(self, remote: str, check: bool = True, timeout: int = 600) -> str:
        r = subprocess.run(
            self._ssh(remote),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        if check and r.returncode != 0:
            raise SystemExit(
                f"remote command failed ({r.returncode}): {remote}\n{r.stderr[-500:]}"
            )
        return r.stdout

    def rsync(self, src: str, dst: str, *extra: str) -> None:
        ssh = f"ssh {self.via} ssh" if self.via else "ssh"
        spec = (
            [src, dst.replace("HOST", f"{self.host}:", 1)]
            if dst.startswith("HOST")
            else [
                src.replace("HOST", f"{self.host}:", 1),
                dst,
            ]
        )
        r = subprocess.run(
            ["rsync", "-a", "--partial", "-e", ssh, *extra, *spec],
            capture_output=True,
            text=True,
            check=False,
        )
        if r.returncode != 0:
            raise SystemExit(f"rsync failed ({r.returncode}): {r.stderr[-400:]}")


def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("job", choices=["setup", "teach", "features", "train", "clean"])
    ap.add_argument("--batch", type=Path)
    ap.add_argument(
        "--audio",
        type=Path,
        help="folder of the clips' audio, kept on the GPU host until `clean`",
    )
    ap.add_argument(
        "--models",
        type=Path,
        help="features: the folder with the two openWakeWord models",
    )
    ap.add_argument("--args", default="", help="extra arguments for the job's script")
    ap.add_argument("--gpu-host", default=os.environ.get("WAKE_MODEL_GPU_HOST", ""))
    ap.add_argument("--via", default=os.environ.get("WAKE_MODEL_VIA", ""))
    ap.add_argument(
        "--cpu",
        action="store_true",
        help="run on the CPU, the GPU and the model server untouched (smoke test)",
    )
    ap.add_argument("--wait-min", type=int, default=30)
    ap.add_argument(
        "--max-min", type=int, default=90, help="stop waiting for the job after this"
    )
    return ap


def _upload(gpu: Gpu, a: argparse.Namespace, ap: argparse.ArgumentParser) -> str:
    """Copy the job's scripts, batch, audio and models; returns the batch name."""
    gpu.run(f"mkdir -p {shlex.quote(gpu.w)}/batches")
    for f in COMMON + JOB_FILES[a.job]:
        gpu.rsync(str(HERE / f), f"HOST{gpu.w}/{f}")
    batch_name = ""
    if a.job in ("teach", "features", "train"):
        if not a.batch or not a.batch.is_dir():
            ap.error("--batch DIR is required")
        batch_name = a.batch.resolve().name
        gpu.rsync(
            f"{a.batch.resolve()}/",
            f"HOST{gpu.w}/batches/{batch_name}/",
            "-L",
            "--exclude=results",
        )
    if a.audio:
        gpu.rsync(f"{a.audio.resolve()}/", f"HOST{gpu.w}/audio/", "-L")
    if a.job == "features":
        gpu.rsync(f"{Path(a.models).resolve()}/", f"HOST{gpu.w}/models/")
    return batch_name


def _job_env(gpu: Gpu, a: argparse.Namespace, batch_name: str) -> str:
    """The `systemd-run --setenv` words that tell run-gpu.sh what to do."""
    env = f"--setenv=W={gpu.w} --setenv=JOB={a.job} --setenv=WAIT_MIN={a.wait_min}"
    if batch_name:
        env += f" --setenv=BATCH={batch_name}"
    if a.cpu:
        env += " --setenv=CPU_ONLY=1"
    job_args = f"--audio /w/audio {a.args}" if a.audio else a.args
    if a.job == "teach":
        job_args = f"--out /w/batches/{batch_name}/teacher.jsonl {job_args}"
    elif a.job == "features":
        job_args = f"build --models /w/models --workers 7 {job_args}"
    elif a.job == "train":
        job_args = f"--out /w/batches/{batch_name}/results {job_args}"
    if job_args.strip():
        env += f" --setenv={shlex.quote('ARGS=' + job_args)}"
    return env


def _wait_status(gpu: Gpu, unit: str, job: str, max_min: int) -> dict:
    """Poll the status file the job writes last; on any failure stop the unit (its trap restores
    the model server) and show the tail of the job's log."""
    deadline = time.time() + max_min * 60
    try:
        while time.time() < deadline:
            time.sleep(15)
            out = gpu.run(
                f"cat {shlex.quote(gpu.w)}/status-{job}.json 2>/dev/null", check=False
            )
            if out.strip():
                return json.loads(out)
        raise SystemExit(
            f"timed out after {max_min} min; stopping the unit (the model server is restored)"
        )
    except BaseException:
        gpu.run(f"sudo -n systemctl stop {unit}", check=False, timeout=400)
        raise
    finally:
        print(
            gpu.run(f"tail -n 25 {shlex.quote(gpu.w)}/log-{job}", check=False),
            file=sys.stderr,
        )


def _collect(gpu: Gpu, a: argparse.Namespace, batch_name: str) -> None:
    """Copy the results back; delete the batch unless a later job reuses it."""
    for r in RESULTS.get(a.job, []):
        gpu.rsync(
            f"HOST{gpu.w}/batches/{batch_name}/{r}", f"{a.batch.resolve()}/", "-r"
        )
    if a.job == "features":
        print(
            "features built; the batch stays on the GPU host for `train`",
            file=sys.stderr,
        )
        return
    gpu.run(f"sudo -n rm -rf {shlex.quote(gpu.w)}/batches/{shlex.quote(batch_name)}")
    print("results copied back, batch deleted on the GPU host", file=sys.stderr)


def main(argv=None) -> int:
    ap = _parser()
    a = ap.parse_args(argv)
    if not a.gpu_host:
        ap.error("--gpu-host (or WAKE_MODEL_GPU_HOST) is required")
    gpu = Gpu(a.gpu_host, a.via)
    if a.job == "clean":
        gpu.run(
            f"sudo -n rm -rf {shlex.quote(gpu.w)}/batches {shlex.quote(gpu.w)}/hf {shlex.quote(gpu.w)}/audio"
        )
        print(
            "batches, audio and caches deleted (the environment is kept)",
            file=sys.stderr,
        )
        return 0
    batch_name = _upload(gpu, a, ap)
    unit = f"iris-wake-model-{a.job}"
    gpu.run(
        f"sudo -n systemctl stop {unit} 2>/dev/null; rm -f {shlex.quote(gpu.w)}/status-{a.job}.json",
        check=False,
    )
    gpu.run(
        f"sudo -n systemd-run --unit={unit} --collect --property=TimeoutStopSec=360 "
        f"{_job_env(gpu, a, batch_name)} bash {shlex.quote(gpu.w)}/run-gpu.sh"
    )
    status = _wait_status(gpu, unit, a.job, a.max_min)
    print(f"status: {status}", file=sys.stderr)
    took_gpu = a.job in ("teach", "train") and not a.cpu
    if (
        took_gpu
        and status.get("llama") not in ("active", None)
        and status.get("state") != "busy"
    ):
        print(
            "WARNING: the model server is not active on the GPU host", file=sys.stderr
        )
        return 3
    if status.get("state") == "ok" and a.batch:
        _collect(gpu, a, batch_name)
    return 0 if status.get("state") == "ok" else 1


if __name__ == "__main__":
    sys.exit(main())
