#!/usr/bin/env python3
"""transcribe.cpp (handy-computer) behind the listener's `--transcribe` protocol.

Reads requests on stdin (a line with a byte count, then 16 kHz mono s16le PCM) and answers
`TEXT <transcript>` for each, so `bench.py decode -- <this command>` can time and score any
GGUF model transcribe.cpp loads. Prints `READY <model> <mode>` once the model is loaded.

Needs the `transcribe_cpp` Python package (the pure-Python wheel from a transcribe.cpp
release) and its native library (`TRANSCRIBE_LIBRARY=<dir>/libtranscribe.so` from the
matching `transcribe-native-*-cpu-*.tar.gz`). Standard library otherwise.

Modes:
  offline (default)   one `Session.run` per request
  --stream native     the model's own streaming (cache-aware models such as Nemotron)
  --stream L,C,R      buffered streaming with left/chunk/right context in milliseconds
                      (Parakeet Unified presets; 80 ms frames), fed in --feed-ms pieces;
                      the final text is what the stream holds after `finalize`
"""

import argparse
import sys
from array import array

import transcribe_cpp


def floats(pcm):
    """s16le bytes as a float32 array in -1.0 to 1.0."""
    s = array("h")
    s.frombytes(pcm)
    if sys.byteorder != "little":
        s.byteswap()
    return array("f", (x / 32768.0 for x in s))


def stream_text(session, audio, opts, a, vocab):
    """Feed `audio` in `--feed-ms` pieces and return the final text."""
    feed = a.feed_ms * 16
    kw = {"language": a.language}
    if opts:
        kw["family"] = opts
    if vocab:
        kw["vocabulary"] = vocab
    with session.stream(**kw) as st:
        for i in range(0, len(audio), feed):
            st.feed(audio[i : i + feed])
        st.finalize()
        return st.text().full


def requests(inp):
    """PCM requests from `inp` until it ends: a byte-count line, then that many bytes."""
    for header in iter(inp.readline, b""):
        yield inp.read(int(header))


def recognise(session, pcm, opts, a, vocab):
    """The transcript of one request, offline or through a buffered stream."""
    audio = floats(pcm)
    if a.stream:
        return stream_text(session, audio, opts, a, vocab)
    kw = {"timestamps": "none", "language": a.language}
    if vocab:
        kw["vocabulary"] = vocab
    return session.run(audio, **kw).text


def answer(session, pcm, opts, a, vocab):
    """`recognise`, with a clip too short for the model answered as empty text."""
    try:
        return recognise(session, pcm, opts, a, vocab)
    except transcribe_cpp.InputTooShort:
        print(f"too short: {len(pcm)} bytes", file=sys.stderr)
        return ""


def stream_options(spec):
    """ParakeetBufferedStreamOptions from "L,C,R" in milliseconds; None for no streaming or
    for "native" (the model's own streaming defaults, e.g. a cache-aware Nemotron)."""
    if not spec or spec == "native":
        return None
    left, chunk, right = (int(x) for x in spec.split(","))
    return transcribe_cpp.ParakeetBufferedStreamOptions(
        left_ms=left, chunk_ms=chunk, right_ms=right
    )


def parse_args():
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("model", help="GGUF model file")
    p.add_argument("--threads", type=int, default=4)
    p.add_argument(
        "--vocab", default="", help="comma-separated biasing terms, in priority order"
    )
    p.add_argument(
        "--stream", help="L,C,R buffered-stream context in ms (Parakeet Unified)"
    )
    p.add_argument("--feed-ms", type=int, default=80)
    p.add_argument(
        "--backend", default="cpu", help="cpu or vulkan (an integrated GPU counts)"
    )
    p.add_argument("--language", help="language code for multilingual models (e.g. en)")
    return p.parse_args()


def main():
    a = parse_args()
    vocab = [t.strip() for t in a.vocab.split(",") if t.strip()]
    model = transcribe_cpp.Model(a.model, backend=a.backend)
    if vocab and not model.supports("vocabulary"):
        sys.exit(f"{a.model}: this model does not take a vocabulary")
    opts = stream_options(a.stream)
    mode = "stream " + a.stream if a.stream else "offline"
    with model.session(n_threads=a.threads) as session:
        print(f"READY {a.model} {mode} {a.backend} threads={a.threads}", flush=True)
        for pcm in requests(sys.stdin.buffer):
            text = answer(session, pcm, opts, a, vocab)
            print("TEXT " + " ".join(text.split()), flush=True)


if __name__ == "__main__":
    main()
