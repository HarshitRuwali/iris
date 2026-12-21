"""Does echo cancellation help the live recogniser on speech over music?

    uv run --no-project --with numpy==2.2.6 --with livekit==1.3.0 python -I evaluate.py synthetic \\
        --out DIR [--backend livekit|webrtc-apm] [--clips 120] [--seed 7] [--mer -10,0,10] [--listen BIN --model DIR --env K=V ...]
    uv run ... python -I evaluate.py real --captures DIR --out DIR [--window-s 8]

`synthetic` mixes owner speech clips (the speech corpus, `--corpus`) with generated music
through a simulated speaker-to-microphone echo path (synth.py), cancels the echo (aec.py),
and decodes three versions of each clip with the live recogniser (`iris-listen
--transcribe`): clean (no music), mixed (music, no cancellation) and cancelled. Corpus clips
carry no transcripts, so the reference is the recogniser's own text on the clean clip: the
table says how much the music costs and how much of that the canceller gives back, not
absolute accuracy. Per music-to-speech ratio it reports WER against the clean text, clips
whose text vanished (lost), and, on music-alone windows, how often text appears (the
false-wake side). Nothing is tuned: the canceller runs with its defaults, so every clip is a
held-out clip.

`real` takes the recordings `capture.py` made, cancels each, cuts both versions into fixed
windows and decodes them side by side, writing `real.jsonl` (one row per window: text from
the microphone, text after cancellation, word counts, whether the name was heard) and a
summary. There are no labels for room audio: the rows are for listening and for the
silver-label committee of `tools/asr-bench`, not a WER by themselves.

No audio is written: the mixes live in memory. `--out` (results only) is created 0700 and must
not be inside a git checkout. Run it at nice 15 under
`flock ~/.cache/iris-bench.lock` on a machine that shares the CPU with the voice loop.
"""

import argparse
import glob
import json
import os
import random
import sys
import wave
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "asr-bench"))
import aec
import bench
import synth

RATE = 16000
LEAD_S = 6.0
PRE_S = 0.3
HOME = Path.home()
DEFAULT_MODEL = (
    HOME
    / ".local/share/iris/models/sherpa-onnx-nemo-parakeet-unified-en-0.6b-int8-non-streaming"
)
DEFAULT_ENV = [
    f"HOTWORDS_FILE={HOME}/.local/share/iris/hotwords-iris.txt",
    "HOTWORDS_SCORE=4.0",
    f"BPE_VOCAB={HOME}/.local/share/iris/parakeet-unified-en-0.6b.bpe.vocab",
]


def pcm_bytes(x):
    return (np.clip(x, -1, 1) * 32767.0).round().astype("<i2").tobytes()


def read_mono(path):
    with wave.open(str(path)) as w:
        assert (w.getframerate(), w.getnchannels(), w.getsampwidth()) == (RATE, 1, 2), (
            path
        )
        return (
            np.frombuffer(w.readframes(w.getnframes()), dtype="<i2").astype(np.float32)
            / 32768.0
        )


def recogniser(a):
    ns = argparse.Namespace(cmd=None, model=str(a.model), env=a.env, listen=a.listen)
    argv, env = bench.recogniser_command(ns)
    rec = bench.Recogniser(argv, env, 15)
    rec.transcribe(b"\0\0" * (RATE // 2))  # warm-up, also reads the READY line
    return rec


def words(text):
    return bench.normalize(text)


def wer_row(ref, hyp):
    r, h = words(ref), words(hyp)
    return bench.edit_distance(r, h), len(r), (len(h) == 0 and len(r) > 0)


def summarize(rows, key):
    edits = sum(r[key][0] for r in rows)
    n = sum(r[key][1] for r in rows)
    lost = sum(1 for r in rows if r[key][2])
    return {"wer": round(edits / max(n, 1), 3), "lost": lost}


def scene_row(rec, speech, clean_text, seed, mers, backend="livekit"):
    """Per music-to-speech ratio: the text of the mixed and of the cancelled scene."""
    row = {}
    ref = synth.music(LEAD_S + len(speech) / RATE + 2, seed=seed)
    s0 = int((LEAD_S - PRE_S) * RATE)
    s1 = int(LEAD_S * RATE) + len(speech) + RATE // 2
    lead = int(LEAD_S * RATE)
    for mer in mers:
        mic, refd = synth.mix(speech, ref, seed, LEAD_S, mer)
        y, info = aec.cancel(mic, refd, backend=backend)
        t_mix = rec.transcribe(pcm_bytes(mic[s0:s1]))
        t_aec = rec.transcribe(pcm_bytes(y[s0:s1]))
        row[f"mer{mer:g}"] = {
            "mixed": t_mix,
            "aec": t_aec,
            "delay_ms": info["delay_ms"],
            "erle_music_only_db": round(aec.erle_db(mic[:lead], y[:lead], 3.0), 1),
            "wer_mixed": wer_row(clean_text, t_mix),
            "wer_aec": wer_row(clean_text, t_aec),
        }
    # control: no echo at all, the reference still plays; does cancelling alone hurt speech?
    mic, refd = synth.mix(speech, ref, seed, LEAD_S, -200.0)
    y, _ = aec.cancel(mic, refd, backend=backend)
    t_ctl = rec.transcribe(pcm_bytes(y[s0:s1]))
    t_plain = rec.transcribe(pcm_bytes(mic[s0:s1]))  # same scene, no cancelling either
    row["no_echo"] = {
        "aec": t_ctl,
        "wer_aec": wer_row(clean_text, t_ctl),
        "plain": t_plain,
        "wer_plain": wer_row(clean_text, t_plain),
    }
    return row


def music_only_windows(rec, seed, n, mers, backend="livekit"):
    """Ten seconds of music alone at the echo level that speech of RMS 0.05 would sit under:
    does the recogniser write text, before and after cancellation?"""
    windows = []
    for j in range(n):
        ref = synth.music(10.0, seed=seed * 7919 + j)
        e = synth.echo(ref, seed * 7919 + j)
        noise = np.random.default_rng(j).standard_normal(len(e)).astype(np.float32)
        for mer in mers:
            mic = (
                e * 0.05 * 10 ** (mer / 20) / synth.rms(e) + noise * 10 ** (-62 / 20)
            ).astype(np.float32)
            y, _ = aec.cancel(mic, ref, backend=backend)
            s0 = int(4 * RATE)
            windows.append(
                {
                    "mer": mer,
                    "mixed": rec.transcribe(pcm_bytes(mic[s0:])),
                    "aec": rec.transcribe(pcm_bytes(y[s0:])),
                }
            )
    return windows


def build_report(rows, windows, mers, a, ready):
    report = {"clips": len(rows), "seed": a.seed, "ready": ready, "by_mer": {}}
    for mer in mers:
        k = f"mer{mer:g}"
        sel = [{"mixed": r[k]["wer_mixed"], "aec": r[k]["wer_aec"]} for r in rows]
        ww = [w for w in windows if w["mer"] == mer]
        report["by_mer"][k] = {
            "mixed": summarize(sel, "mixed"),
            "aec": summarize(sel, "aec"),
            "aec_better_clips": sum(1 for s in sel if s["aec"][0] < s["mixed"][0]),
            "aec_worse_clips": sum(1 for s in sel if s["aec"][0] > s["mixed"][0]),
            "median_delay_ms": float(np.median([r[k]["delay_ms"] for r in rows])),
            "median_erle_music_only_db": float(
                np.median([r[k]["erle_music_only_db"] for r in rows])
            ),
            "music_only_windows": len(ww),
            "text_on_music_only_mixed": sum(1 for w in ww if words(w["mixed"])),
            "text_on_music_only_aec": sum(1 for w in ww if words(w["aec"])),
            "words_on_music_only_mixed": sum(len(words(w["mixed"])) for w in ww),
            "words_on_music_only_aec": sum(len(words(w["aec"])) for w in ww),
        }
    report["clean_words"] = sum(len(words(r["clean"])) for r in rows)
    report["backend"] = a.backend
    ctl = [
        {"aec": r["no_echo"]["wer_aec"], "plain": r["no_echo"]["wer_plain"]}
        for r in rows
    ]
    report["no_echo_control"] = {
        "aec": summarize(ctl, "aec"),
        "plain": summarize(ctl, "plain"),
    }
    return report


def run_synthetic(a):
    out = bench.private_dir(a.out)
    rng = random.Random(a.seed)
    idx = [
        json.loads(line) for line in (a.corpus / "index.jsonl").read_text().splitlines()
    ]
    idx = [r for r in idx if 1.5 <= r["s"] <= 8.0 and r["score"] >= 0.6]
    picks = rng.sample(idx, min(a.clips, len(idx)))
    mers = [float(x) for x in a.mer.split(",")]
    rec = recogniser(a)
    rows = []
    try:
        for i, c in enumerate(picks):
            speech = read_mono(a.corpus / "clips" / f"{c['ms']}.wav")
            clean_text = rec.transcribe(pcm_bytes(speech))
            row = {"clip": i, "ms": c["ms"], "secs": c["s"], "clean": clean_text}
            row.update(
                scene_row(rec, speech, clean_text, a.seed * 1000 + i, mers, a.backend)
            )
            rows.append(row)
            if (i + 1) % 20 == 0:
                print(f"{i + 1}/{len(picks)} clips", flush=True)
        windows = music_only_windows(rec, a.seed, a.windows, mers, a.backend)
    finally:
        rec.close()
    report = build_report(rows, windows, mers, a, rec.ready)
    (out / "synthetic.json").write_text(json.dumps(report, indent=1))
    (out / "synthetic-rows.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in rows)
    )
    os.chmod(out / "synthetic.json", 0o600)
    os.chmod(out / "synthetic-rows.jsonl", 0o600)
    print(json.dumps(report["by_mer"], indent=1))


def run_real(a):
    out = bench.private_dir(a.out)
    rec = recogniser(a)
    rows = []
    win = int(a.window_s * RATE)
    try:
        for wav in sorted(glob.glob(str(Path(a.captures) / "*-music.wav"))):
            mic, ref = aec.read_stereo(wav)
            y, info = aec.cancel(mic, ref, backend=a.backend)
            for s in range(0, len(mic) - win + 1, win):
                t_m = rec.transcribe(pcm_bytes(mic[s : s + win]))
                t_a = rec.transcribe(pcm_bytes(y[s : s + win]))
                rows.append(
                    {
                        "capture": os.path.basename(wav),
                        "start_s": s / RATE,
                        "mic": t_m,
                        "aec": t_a,
                        "delay_ms": info["delay_ms"],
                        "name_mic": "iris" in " ".join(words(t_m)),
                        "name_aec": "iris" in " ".join(words(t_a)),
                    }
                )
    finally:
        rec.close()
    with open(out / "real.jsonl", "w") as f:
        f.writelines(json.dumps(r) + "\n" for r in rows)
    os.chmod(out / "real.jsonl", 0o600)
    summary = {
        "windows": len(rows),
        "text_mic": sum(1 for r in rows if words(r["mic"])),
        "text_aec": sum(1 for r in rows if words(r["aec"])),
        "words_mic": sum(len(words(r["mic"])) for r in rows),
        "words_aec": sum(len(words(r["aec"])) for r in rows),
        "name_mic": sum(r["name_mic"] for r in rows),
        "name_aec": sum(r["name_aec"] for r in rows),
    }
    print(json.dumps(summary))


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in ("synthetic", "real"):
        s = sub.add_parser(name)
        s.add_argument("--out", required=True)
        s.add_argument("--listen", default=str(HOME / ".local/bin/iris-listen"))
        s.add_argument("--model", default=str(DEFAULT_MODEL))
        s.add_argument("--env", action="append", default=None)
        s.add_argument(
            "--backend", choices=("livekit", "webrtc-apm"), default="livekit"
        )
        if name == "synthetic":
            s.add_argument(
                "--corpus", type=Path, default=HOME / ".local/share/iris/corpus"
            )
            s.add_argument("--clips", type=int, default=120)
            s.add_argument("--windows", type=int, default=40)
            s.add_argument("--seed", type=int, default=7)
            s.add_argument(
                "--mer",
                default="-10,0,10",
                help="echo over speech RMS in dB, comma separated",
            )
        else:
            s.add_argument("--captures", required=True)
            s.add_argument("--window-s", type=float, default=8.0)
    a = p.parse_args(argv)
    a.env = a.env if a.env is not None else DEFAULT_ENV
    {"synthetic": run_synthetic, "real": run_real}[a.cmd](a)
    return 0


if __name__ == "__main__":
    sys.exit(main())
