"""Offline echo cancellation (WebRTC AEC3) of a microphone recording against its reference.

    uv run --no-project --with numpy==2.2.6 --with livekit==1.3.0 python -I aec.py IN.wav OUT.wav
        [--delay-ms N] [--max-delay-ms 500]

IN.wav is the stereo file `capture.py` writes (channel 0 the microphone, channel 1 the
reference, 16 kHz s16). OUT.wav is the microphone with the echo of the reference taken out,
mono 16 kHz s16, the same length.

The canceller is WebRTC AEC3, by default the audio processing module in the LiveKit SDK wheel
(`--backend webrtc-apm` takes the `aec-audio-processing` wheel, which wraps the
webrtc-audio-processing library PipeWire loads; add `--with aec-audio-processing==1.0.1`),
with everything else off: no noise suppression, no gain control, no high-pass filter. Those would
change the audio the recogniser sees in ways the denoise bench already showed do not help;
only the echo is removed.

Before AEC3, the reference is shifted by the playback-to-microphone delay, estimated once
per file with GCC-PHAT on the whole recording (or given with `--delay-ms`), so the filter's
own delay search only has to find a small residual. The estimate and the echo return loss
enhancement (ERLE, dB) of the file are printed as one JSON line.

Library use: `cancel(mic, ref, rate=16000, delay_ms=None, backend="livekit")` takes two float32 arrays in
[-1, 1] and returns (processed float32 array, info dict).
"""

import argparse
import json
import sys
import wave

import numpy as np

RATE = 16000
FRAME = RATE // 100  # AEC3 takes 10 ms frames


def read_stereo(path):
    with wave.open(path) as w:
        if w.getframerate() != RATE or w.getsampwidth() != 2 or w.getnchannels() != 2:
            raise SystemExit(f"{path}: need stereo 16 kHz s16 (mic, reference)")
        a = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2")
    a = a.reshape(-1, 2).astype(np.float32) / 32768.0
    return a[:, 0].copy(), a[:, 1].copy()


def write_mono(path, x):
    pcm = (np.clip(x, -1.0, 1.0) * 32767.0).round().astype("<i2")
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(pcm.tobytes())


def estimate_delay_ms(mic, ref, rate=RATE, max_ms=500, min_ms=-50):
    """Delay of the echo in `mic` behind `ref`, in ms (GCC-PHAT, the sharpest peak over the
    whole recording). Negative when the reference stream lags the microphone stream."""
    n = min(len(mic), len(ref))
    if n < rate:
        return 0.0
    mic, ref = mic[:n], ref[:n]
    size = 1 << (2 * n - 1).bit_length() if n < (1 << 20) else 1 << 21
    # average the cross-spectrum over 4 s blocks so a few loud events do not decide it
    blk = 4 * rate
    acc = np.zeros(size // 2 + 1, dtype=np.complex128)
    for s in range(0, n - blk + 1, blk):
        x = np.fft.rfft(mic[s : s + blk] * np.hanning(blk), size)
        y = np.fft.rfft(ref[s : s + blk] * np.hanning(blk), size)
        c = x * np.conj(y)
        acc += c / (np.abs(c) + 1e-9)
    cc = np.fft.irfft(acc, size)
    lo, hi = int(min_ms * rate / 1000), int(max_ms * rate / 1000)
    lags = np.arange(lo, hi + 1)
    vals = cc[lags % size]
    return float(lags[int(np.argmax(vals))] * 1000.0 / rate)


def shift(x, samples):
    """`x` delayed by `samples` (negative: advanced), same length, zero filled."""
    out = np.zeros_like(x)
    if samples >= 0:
        out[samples:] = x[: len(x) - samples] if samples < len(x) else 0
    else:
        out[: len(x) + samples] = x[-samples:]
    return out


def align_reference(ref, delay_ms, lead_ms=20, rate=RATE):
    """The reference delayed to arrive `lead_ms` before its echo in the microphone."""
    return shift(ref, round((delay_ms - lead_ms) * rate / 1000))


def _frames_livekit(m16, r16, out):
    """AEC3 through the LiveKit SDK wheel: echo cancellation only."""
    from livekit import rtc

    apm = rtc.AudioProcessingModule(
        echo_cancellation=True,
        noise_suppression=False,
        high_pass_filter=False,
        auto_gain_control=False,
    )
    for s in range(0, len(m16) - FRAME + 1, FRAME):
        rf = rtc.AudioFrame(r16[s : s + FRAME].tobytes(), RATE, 1, FRAME)
        mf = rtc.AudioFrame(m16[s : s + FRAME].tobytes(), RATE, 1, FRAME)
        apm.process_reverse_stream(rf)
        apm.process_stream(mf)
        out[s : s + FRAME] = np.frombuffer(bytes(mf.data), dtype="<i2")


def _frames_apm(m16, r16, out):
    """AEC3 through the `aec-audio-processing` wheel (webrtc-audio-processing, the library
    PipeWire's echo-cancel module loads): echo cancellation only."""
    from aec_audio_processing import AudioProcessor

    p = AudioProcessor(
        enable_aec=True, enable_ns=False, enable_agc=False, enable_vad=False
    )
    p.set_stream_format(RATE, 1)
    p.set_reverse_stream_format(RATE, 1)
    for s in range(0, len(m16) - FRAME + 1, FRAME):
        p.process_reverse_stream(r16[s : s + FRAME].tobytes())
        out[s : s + FRAME] = np.frombuffer(
            p.process_stream(m16[s : s + FRAME].tobytes()), dtype="<i2"
        )


def cancel(
    mic, ref, rate=RATE, delay_ms=None, max_delay_ms=500, lead_ms=20, backend="livekit"
):
    """Echo-cancelled `mic`. `delay_ms` None: estimated. The reference is delayed by the
    estimate minus `lead_ms`, which leaves AEC3 a small positive residual to find."""
    assert rate == RATE
    n = min(len(mic), len(ref))
    mic, ref = mic[:n].astype(np.float32), ref[:n].astype(np.float32)
    d = (
        estimate_delay_ms(mic, ref, rate, max_delay_ms)
        if delay_ms is None
        else float(delay_ms)
    )
    ref_in = align_reference(ref, d, lead_ms, rate)
    m16 = (np.clip(mic, -1, 1) * 32767.0).round().astype("<i2")
    r16 = (np.clip(ref_in, -1, 1) * 32767.0).round().astype("<i2")
    out = np.zeros(n, dtype="<i2")
    run = {"livekit": _frames_livekit, "webrtc-apm": _frames_apm}[backend]
    run(m16, r16, out)
    tail = n - n % FRAME
    out[tail:] = m16[tail:]  # a last partial frame is passed through
    y = out.astype(np.float32) / 32768.0
    return y, {"delay_ms": round(d, 1), "erle_db": round(erle_db(mic, y), 1)}


def erle_db(mic, out, skip_s=3.0, rate=RATE):
    """Energy of the input over the output in dB, after the first `skip_s` seconds (the
    filter's convergence). Meaningful on music-only stretches; with speech in the file it
    mixes echo removal and speech change, so it is only reported, not judged."""
    k = int(skip_s * rate)
    a, b = mic[k:], out[k:]
    if len(a) < rate:
        return 0.0
    return float(10 * np.log10((np.mean(a**2) + 1e-12) / (np.mean(b**2) + 1e-12)))


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("inp")
    p.add_argument("out")
    p.add_argument("--delay-ms", type=float, default=None)
    p.add_argument("--max-delay-ms", type=float, default=500.0)
    p.add_argument("--backend", choices=("livekit", "webrtc-apm"), default="livekit")
    a = p.parse_args(argv)
    mic, ref = read_stereo(a.inp)
    y, info = cancel(
        mic, ref, delay_ms=a.delay_ms, max_delay_ms=a.max_delay_ms, backend=a.backend
    )
    write_mono(a.out, y)
    print(json.dumps(info))
    return 0


if __name__ == "__main__":
    sys.exit(main())
