"""Synthetic music and a simulated speaker-to-microphone echo path, for testing the pipeline
before real music-time recordings exist. NumPy only; everything is seeded.

The music is made of notes, not recordings: chords of harmonic tones, a bass line, a kick, a
snare and hats. It is a stand-in with a music-like spectrum and rhythm, not real songs, so
results on it say the machinery works, not how much real music hurts.

The echo path is a room impulse response (a strong direct path, early reflections and a
decaying noise tail) between a speaker and a microphone in one device, a mild speaker
nonlinearity and a fixed playback latency: what the reference stream carries reaches the
microphone `latency_ms` later.
"""

import numpy as np

RATE = 16000


def _tone(f, n, rng):
    t = np.arange(n) / RATE
    x = sum(
        np.sin(2 * np.pi * f * k * t + rng.uniform(0, 6.28)) / k**1.2
        for k in range(1, 7)
    )
    env = np.minimum(1, t / 0.01) * np.exp(-t * 2.5)
    return x * env


def music(seconds, seed):
    """Float32 mono in [-1, 1], RMS about 0.1."""
    rng = np.random.default_rng(seed)
    n = int(seconds * RATE)
    out = np.zeros(n + RATE)
    bpm = rng.uniform(85, 135)
    beat = int(60 / bpm * RATE)
    root = rng.integers(40, 52)
    scale = [0, 2, 3, 5, 7, 8, 10] if rng.random() < 0.6 else [0, 2, 4, 5, 7, 9, 11]
    hz = lambda m: 440.0 * 2 ** ((m - 69) / 12)
    for bar, s in enumerate(range(0, n, beat * 4)):
        deg = rng.integers(0, 7)
        triad = [
            root + 12 + scale[(deg + i) % 7] + 12 * ((deg + i) // 7) for i in (0, 2, 4)
        ]
        for m in triad:
            tone = _tone(hz(m), beat * 4, rng) * 0.25
            out[s : s + len(tone)] += tone[: len(out) - s]
        bass = _tone(hz(triad[0] - 12), beat * 2, rng) * 0.6
        for off in (0, 2 * beat):
            if s + off < n:
                out[s + off : s + off + len(bass)] += bass[: len(out) - s - off]
        for b in range(4):
            p = s + b * beat
            if p >= n:
                break
            if b % 2 == 0:  # kick
                k = np.arange(beat // 2) / RATE
                kick = np.sin(
                    2 * np.pi * (50 * k + 90 * (1 - np.exp(-k * 30)) / 30)
                ) * np.exp(-k * 18)
                out[p : p + len(kick)] += kick[: len(out) - p] * 0.9
            else:  # snare
                sn = (
                    rng.standard_normal(beat // 3)
                    * np.exp(-np.arange(beat // 3) / RATE * 25)
                    * 0.5
                )
                out[p : p + len(sn)] += sn[: len(out) - p]
            for h in (0, beat // 2):  # hats
                hat = rng.standard_normal(beat // 8) * np.exp(
                    -np.arange(beat // 8) / RATE * 120
                )
                q = p + h
                out[q : q + len(hat)] += np.diff(hat, prepend=0)[: len(out) - q] * 0.25
    out = out[:n]
    out /= np.sqrt(np.mean(out**2)) + 1e-9
    return (out * 0.1).astype(np.float32)


def impulse_response(seed, rt60=0.35, direct_ms=4.0, tail_db=-14.0, length_s=0.6):
    rng = np.random.default_rng(seed)
    n = int(length_s * RATE)
    h = np.zeros(n)
    d = int(direct_ms * RATE / 1000)
    h[d] = 1.0
    t = np.arange(n) / RATE
    tail = rng.standard_normal(n) * np.exp(-6.9 * t / rt60)
    tail[: d + int(0.006 * RATE)] = 0
    tail *= (
        10 ** (tail_db / 20)
        / (np.sqrt(np.mean(tail[d:] ** 2)) + 1e-9)
        * np.sqrt(1 / n)
        * 8
    )
    h += tail
    for ms, g in ((7, 0.35), (11, 0.25), (19, 0.18)):  # early reflections
        h[int(ms * RATE / 1000)] += g * rng.choice([-1, 1])
    return h


def speaker(x, drive=2.0):
    """Mild loudspeaker: soft clipping and a 150 Hz to 7 kHz band."""
    y = np.tanh(drive * x) / drive
    spec = np.fft.rfft(y)
    f = np.fft.rfftfreq(len(y), 1 / RATE)
    spec[(f < 150) | (f > 7000)] *= 0.1
    return np.fft.irfft(spec, len(y)).astype(np.float32)


def echo(ref, seed, latency_ms=70.0, **ir):
    """What the microphone picks up of the reference: speaker, room path, latency."""
    y = speaker(ref)
    h = impulse_response(seed, **ir)
    size = 1 << (len(y) + len(h)).bit_length()
    z = np.fft.irfft(np.fft.rfft(y, size) * np.fft.rfft(h, size), size)[: len(y)]
    k = int(latency_ms * RATE / 1000)
    out = np.zeros(len(y), dtype=np.float32)
    out[k:] = z[: len(y) - k]
    return out


def rms(x):
    return float(np.sqrt(np.mean(np.square(x))) + 1e-12)


def mix(speech, ref, seed, lead_s, mer_db, noise_dbfs=-62.0, latency_ms=70.0):
    """(mic, reference) for a scene: `lead_s` of music alone, then `speech` over the music.

    `mer_db` is the echo's RMS over the speech's RMS (music-to-speech ratio at the
    microphone); `ref` must be at least as long as the scene."""
    n = int(lead_s * RATE) + len(speech) + RATE // 2
    ref = ref[:n]
    e = echo(ref, seed, latency_ms)
    e *= rms(speech) * 10 ** (mer_db / 20) / rms(e)
    rng = np.random.default_rng(seed + 1)
    mic = e + rng.standard_normal(n).astype(np.float32) * 10 ** (noise_dbfs / 20)
    s = int(lead_s * RATE)
    mic[s : s + len(speech)] += speech
    return mic.astype(np.float32), ref.astype(np.float32)
