#!/usr/bin/env python3
"""iris-turn: is the speaker's turn finished? A semantic end-of-turn scorer for the listener.

    iris-turn serve MODEL SOCKET      answer scoring requests on a unix socket (the unit runs this)
    iris-turn score MODEL WAV...      print P(complete) and the path of each WAV file, then exit

The model is Pipecat's open Smart Turn v3 (Whisper Tiny encoder and a linear head, int8
ONNX, BSD-2-Clause). Input: the last 8 s of the turn's audio, 16 kHz mono, zero padded at the
front, scaled to zero mean and unit variance, then Whisper log-mel features (80 bins, 400
sample window, hop 160, 800 frames). Output: one sigmoid, P(the turn is complete). This is the
upstream inference code (pipecat-ai/smart-turn, inference.py with transformers'
WhisperFeatureExtractor) written with numpy only, so the service needs onnxruntime and numpy.

Wire protocol, one request per connection: the client sends a little-endian u32 N, then N
signed 16-bit little-endian mono 16 kHz samples. The server answers one line, `P <0..1>`, or
`ERR <reason>`. A request of more than MAX_SAMPLES is refused unread; one of more than 8 s is
scored on its last 8 s. Nothing is kept or logged except start-up and errors; no audio or text
is written anywhere.
"""

from __future__ import annotations

import os

# One thread everywhere, set before numpy loads: the scorer shares the CPU with the listener.
for _var in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
    os.environ.setdefault(_var, "1")

import socket
import struct
import sys
import time
import wave
from functools import lru_cache

SR = 16000
WINDOW_S = 8
WINDOW = SR * WINDOW_S
N_FFT = 400
HOP = 160
N_MELS = 80
# A client may send at most a minute; one longer than that is refused unread.
MAX_SAMPLES = SR * 60
# The whole request (header and samples) must arrive within this many seconds.
READ_TIMEOUT_S = 2.0


def _hz_to_mel(f):
    """Slaney mel scale: linear below 1 kHz, logarithmic above."""
    import numpy as np

    f = np.asarray(f, dtype=np.float64)
    log_step = np.log(6.4) / 27.0
    return np.where(
        f >= 1000.0,
        15.0 + np.log(np.maximum(f, 1e-9) / 1000.0) / log_step,
        f / (200.0 / 3.0),
    )


def _mel_to_hz(m):
    import numpy as np

    m = np.asarray(m, dtype=np.float64)
    log_step = np.log(6.4) / 27.0
    return np.where(
        m >= 15.0, 1000.0 * np.exp(log_step * (m - 15.0)), (200.0 / 3.0) * m
    )


@lru_cache(maxsize=1)
def mel_filters():
    """The (N_FFT//2+1, N_MELS) Slaney-normalised mel filter bank Whisper uses."""
    import numpy as np

    fft_freqs = np.linspace(0.0, SR / 2.0, N_FFT // 2 + 1)
    filt_freqs = _mel_to_hz(
        np.linspace(_hz_to_mel(0.0), _hz_to_mel(SR / 2.0), N_MELS + 2)
    )
    diff = np.diff(filt_freqs)
    slopes = filt_freqs[None, :] - fft_freqs[:, None]
    down = -slopes[:, :-2] / diff[:-1]
    up = slopes[:, 2:] / diff[1:]
    bank = np.maximum(0.0, np.minimum(down, up))
    enorm = 2.0 / (filt_freqs[2 : N_MELS + 2] - filt_freqs[:N_MELS])
    return bank * enorm[None, :]


def fit_window(audio):
    """The last WINDOW samples of `audio`, zero padded at the front when it is shorter."""
    import numpy as np

    audio = np.asarray(audio, dtype=np.float32)
    if len(audio) >= WINDOW:
        return audio[-WINDOW:]
    return np.pad(audio, (WINDOW - len(audio), 0))


def features(audio):
    """Whisper log-mel features of the turn's last 8 s: shape (1, N_MELS, 800), float32."""
    import numpy as np

    x = fit_window(audio).astype(np.float64)
    x = (x - x.mean()) / np.sqrt(x.var() + 1e-7)
    padded = np.pad(x, (N_FFT // 2, N_FFT // 2), mode="reflect")
    n_frames = 1 + (len(padded) - N_FFT) // HOP
    idx = np.arange(N_FFT)[None, :] + HOP * np.arange(n_frames)[:, None]
    hann = 0.5 - 0.5 * np.cos(2.0 * np.pi * np.arange(N_FFT) / N_FFT)
    power = np.abs(np.fft.rfft(padded[idx] * hann, axis=1)) ** 2
    mel = np.maximum(1e-10, power @ mel_filters()).T
    log_spec = np.log10(mel)[:, :-1]
    log_spec = np.maximum(log_spec, log_spec.max() - 8.0)
    return ((log_spec + 4.0) / 4.0).astype(np.float32)[None, :, :]


class TurnModel:
    """The ONNX session: `IRIS_TURN_THREADS` threads (default 2: 30 ms against 52 ms for one on the desk
    box), few enough not to compete with the listener for cores."""

    def __init__(self, path: str):
        import onnxruntime as ort

        so = ort.SessionOptions()
        so.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
        so.inter_op_num_threads = 1
        so.intra_op_num_threads = max(1, int(os.environ.get("IRIS_TURN_THREADS", "2")))
        so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        self.session = ort.InferenceSession(
            path, sess_options=so, providers=["CPUExecutionProvider"]
        )

    def predict(self, audio) -> float:
        """P(the turn is complete) for the last 8 s of `audio` (float32, -1..1)."""
        out = self.session.run(None, {"input_features": features(audio)})
        return float(out[0].reshape(-1)[0])

    def predict_pcm(self, raw: bytes) -> float:
        """The same for s16le mono 16 kHz bytes, as the wire carries them."""
        import numpy as np

        return self.predict(
            np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
        )


def read_exact(conn: socket.socket, n: int, deadline: float) -> bytes | None:
    """Exactly n bytes from `conn`, or None when the peer stops short or `deadline` (a
    `time.monotonic()` value for the whole request, not for each read) passes."""
    buf = bytearray()
    while len(buf) < n:
        left = deadline - time.monotonic()
        if left <= 0:
            return None
        try:
            conn.settimeout(left)
            part = conn.recv(min(65536, n - len(buf)))
        except OSError:
            return None
        if not part:
            return None
        buf += part
    return bytes(buf)


def handle(conn: socket.socket, model) -> None:
    """Answer one request on `conn`; `model` needs `predict_pcm(bytes) -> float`."""
    deadline = time.monotonic() + READ_TIMEOUT_S
    head = read_exact(conn, 4, deadline)
    if head is None:
        return
    (n,) = struct.unpack("<I", head)
    if n == 0 or n > MAX_SAMPLES:
        conn.sendall(b"ERR size\n")
        return
    raw = read_exact(conn, n * 2, deadline)
    if raw is None:
        return
    try:
        p = model.predict_pcm(raw)
    except Exception as e:  # noqa: BLE001  the listener falls back to its timers on any error
        conn.sendall(f"ERR {type(e).__name__}\n".encode())
        return
    conn.sendall(f"P {p:.4f}\n".encode())


def serve(model_path: str, sock_path: str) -> None:
    model = TurnModel(model_path)
    model.predict_pcm(bytes(SR * 2))  # warm up, so the first request is not slow
    if os.path.exists(sock_path):
        os.unlink(sock_path)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as srv:
        old_umask = os.umask(0o077)
        try:
            srv.bind(sock_path)
        finally:
            os.umask(old_umask)
        srv.listen(4)
        print(f"iris-turn ready socket={sock_path}", flush=True)
        while True:
            conn, _ = srv.accept()
            with conn:
                try:
                    handle(conn, model)
                except OSError as e:  # a client that went away mid-answer
                    print(
                        f"iris-turn: request ended ({e.__class__.__name__})",
                        file=sys.stderr,
                        flush=True,
                    )


def read_wav(path: str):
    """A 16 kHz mono 16-bit WAV as float32 samples."""
    import numpy as np

    with wave.open(path, "rb") as w:
        if (w.getframerate(), w.getnchannels(), w.getsampwidth()) != (SR, 1, 2):
            raise ValueError(f"{path}: need 16 kHz mono 16-bit")
        return (
            np.frombuffer(w.readframes(w.getnframes()), dtype="<i2").astype(np.float32)
            / 32768.0
        )


def main(argv: list[str]) -> int:
    if len(argv) == 4 and argv[1] == "serve":
        serve(argv[2], argv[3])
        return 0
    if len(argv) >= 4 and argv[1] == "score":
        model = TurnModel(argv[2])
        for path in argv[3:]:
            print(f"{model.predict(read_wav(path)):.4f}\t{path}")
        return 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
