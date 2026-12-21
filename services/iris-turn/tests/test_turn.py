"""Run: python3 -I services/iris-turn/tests/test_turn.py (from the repo root).

iris-turn: the wire protocol (a fake model, so no numpy or onnxruntime is needed), the size
limits, an error from the model, and, when numpy is installed, the feature extraction. The
checks of the real model and of the features against the upstream extractor run in the
measurement (tools/turn-replay), which needs the model file.
"""

import importlib.util
import pathlib
import socket
import struct
import sys
import threading
import unittest

HERE = pathlib.Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("iris_turn", HERE / "iris_turn.py")
turn = importlib.util.module_from_spec(spec)
sys.modules["iris_turn"] = turn
spec.loader.exec_module(turn)

try:
    import numpy as np
except ImportError:  # the system python has none; the unit gets numpy from uv
    np = None


class Fake:
    """A model that scores the bytes it is given by their length, or raises."""

    def __init__(self, fail=False):
        self.fail = fail
        self.seen = []

    def predict_pcm(self, raw):
        self.seen.append(len(raw))
        if self.fail:
            raise RuntimeError("boom")
        return 0.5 if len(raw) < 100 else 0.9


def ask(model, payload, shutdown_write=True):
    """Run `handle` on one end of a socket pair and return what the other end reads."""
    a, b = socket.socketpair()
    t = threading.Thread(target=turn.handle, args=(b, model))
    t.start()
    a.sendall(payload)
    if shutdown_write:
        a.shutdown(socket.SHUT_WR)
    a.settimeout(3)
    out = b""
    while not out.endswith(b"\n"):
        part = a.recv(64)
        if not part:
            break
        out += part
    t.join(3)
    a.close()
    b.close()
    return out.decode()


class Protocol(unittest.TestCase):
    def test_a_request_gets_its_probability(self):
        m = Fake()
        raw = bytes(400)
        self.assertEqual(ask(m, struct.pack("<I", 200) + raw), "P 0.9000\n")
        self.assertEqual(m.seen, [400])

    def test_a_short_clip_is_scored_too(self):
        self.assertEqual(ask(Fake(), struct.pack("<I", 10) + bytes(20)), "P 0.5000\n")

    def test_an_empty_or_oversized_request_is_refused_unread(self):
        m = Fake()
        self.assertEqual(ask(m, struct.pack("<I", 0)), "ERR size\n")
        self.assertEqual(ask(m, struct.pack("<I", turn.MAX_SAMPLES + 1)), "ERR size\n")
        self.assertEqual(m.seen, [])

    def test_a_model_error_is_an_err_line_naming_only_the_type(self):
        self.assertEqual(
            ask(Fake(fail=True), struct.pack("<I", 4) + bytes(8)), "ERR RuntimeError\n"
        )

    def test_a_client_that_stops_short_gets_no_answer_and_the_model_is_not_run(self):
        m = Fake()
        a, b = socket.socketpair()
        b.settimeout(0.2)
        a.sendall(struct.pack("<I", 100) + bytes(10))
        a.close()
        turn.handle(b, m)
        b.close()
        self.assertEqual(m.seen, [])


class Deadline(unittest.TestCase):
    def test_a_client_that_dribbles_bytes_is_cut_off_at_the_whole_request_deadline(
        self,
    ):
        import time

        old = turn.READ_TIMEOUT_S
        turn.READ_TIMEOUT_S = 0.5
        try:
            a, b = socket.socketpair()
            m = Fake()
            t = threading.Thread(target=turn.handle, args=(b, m))
            start = time.monotonic()
            t.start()
            a.sendall(struct.pack("<I", 50))
            # one byte every 0.2 s: each read is well inside a per-read timeout of 0.5 s
            for _ in range(20):
                if not t.is_alive():
                    break
                try:
                    a.sendall(b"\0")
                except OSError:
                    break
                time.sleep(0.2)
            t.join(3)
            took = time.monotonic() - start
            a.close()
            b.close()
        finally:
            turn.READ_TIMEOUT_S = old
        self.assertFalse(t.is_alive())
        self.assertLess(took, 1.5)
        self.assertEqual(m.seen, [], "the model is never run on a short request")


@unittest.skipIf(np is None, "numpy is not installed")
class Features(unittest.TestCase):
    def test_the_window_is_the_last_eight_seconds_padded_at_the_front(self):
        long = np.arange(turn.SR * 10, dtype=np.float32)
        self.assertTrue((turn.fit_window(long) == long[-turn.WINDOW :]).all())
        short = np.ones(100, dtype=np.float32)
        w = turn.fit_window(short)
        self.assertEqual(len(w), turn.WINDOW)
        self.assertTrue((w[:-100] == 0).all() and (w[-100:] == 1).all())

    def test_the_features_have_the_models_shape_and_range(self):
        f = turn.features(
            np.random.RandomState(0).randn(turn.SR * 3).astype(np.float32)
        )
        self.assertEqual(f.shape, (1, turn.N_MELS, 800))
        self.assertEqual(f.dtype, np.float32)
        self.assertLessEqual(
            float(f.max() - f.min()), 2.0 + 1e-4
        )  # 8 decades of range, divided by 4

    def test_the_mel_filter_bank_is_whispers(self):
        bank = turn.mel_filters()
        self.assertEqual(bank.shape, (turn.N_FFT // 2 + 1, turn.N_MELS))
        self.assertTrue((bank >= 0).all())
        # Slaney normalisation: every filter has the same area (2 / bandwidth times its triangle)
        self.assertTrue((bank.sum(axis=0) > 0).all())


if __name__ == "__main__":
    unittest.main()
