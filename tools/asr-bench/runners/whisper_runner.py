#!/usr/bin/env python3
"""faster-whisper behind the listener's `--transcribe` protocol, for silver labels.

Reads requests on stdin (a line with a byte count, then 16 kHz mono s16le PCM) and answers
`TEXT <transcript>` for each; prints `READY <model>` once loaded. English only, beam 5, no
prompt, no previous-text conditioning. Whisper writes text on silence ("Thank you."), so a
segment is dropped when `no_speech_prob >= 0.6` and `avg_logprob <= -1.0`, or when
`avg_logprob <= -1.5` (the gate found for these clips in earlier wake-data work).

Needs `faster-whisper` (CTranslate2); run it in a container, see runners/Containerfile.
"""

import argparse
import sys
from array import array

import numpy as np
from faster_whisper import WhisperModel


def keep(seg):
    """Whether a segment looks like speech rather than a hallucination on noise."""
    if seg.no_speech_prob >= 0.6 and seg.avg_logprob <= -1.0:
        return False
    return seg.avg_logprob > -1.5


def requests(inp):
    """PCM requests from `inp` until it ends: a byte-count line, then that many bytes."""
    for header in iter(inp.readline, b""):
        yield inp.read(int(header))


def transcript(model, pcm, beam):
    """English text of one request, without segments that look like hallucinations."""
    s = array("h")
    s.frombytes(pcm)
    audio = np.asarray(s, dtype=np.float32) / 32768.0
    segs, _ = model.transcribe(
        audio,
        language="en",
        beam_size=beam,
        condition_on_previous_text=False,
        without_timestamps=True,
        vad_filter=False,
    )
    return " ".join(seg.text.strip() for seg in segs if keep(seg))


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument(
        "model", help="faster-whisper model name or directory (e.g. large-v3)"
    )
    p.add_argument("--threads", type=int, default=8)
    p.add_argument("--compute-type", default="int8")
    p.add_argument("--beam", type=int, default=5)
    a = p.parse_args()
    model = WhisperModel(
        a.model, device="cpu", compute_type=a.compute_type, cpu_threads=a.threads
    )
    print(f"READY {a.model}", flush=True)
    for pcm in requests(sys.stdin.buffer):
        text = transcript(model, pcm, a.beam)
        print("TEXT " + " ".join(text.split()), flush=True)


if __name__ == "__main__":
    main()
