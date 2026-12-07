"""Properties of iris_lamp: the daemon socket is published only when it listens, and a
scan child is always stopped.

Run: python3 -I services/iris-lamp/tests/test_properties.py (prop.py explains the seed).
Nothing opens Bluetooth: no Bluetooth program runs, the child is a fake, and the
sockets are bound in a temporary directory.
"""

import importlib.util
import os
import pathlib
import socket
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = pathlib.Path(__file__).resolve().parent
sys.path[:0] = [str(HERE)]
from prop import forall

spec = importlib.util.spec_from_file_location("iris_lamp", HERE.parent / "iris_lamp.py")
lamp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lamp)
RealSocket = socket.socket


# --- 61d092d: the socket file exists only while it accepts -------------------------------


class ObservedSocket(RealSocket):
    """A socket that records what the path looks like when listen() is called, and can fail."""

    watch = None  # {"path", "seen", "fail"}

    def listen(self, *args):
        state = type(self).watch
        if state is not None:
            path = state["path"]
            state["seen"] = (
                os.path.lexists(path),
                os.lstat(path).st_ino if os.path.lexists(path) else None,
            )
            if state["fail"] == "listen":
                raise OSError("listen failed")
        return super().listen(*args)


def gen_bind(rng):
    return (
        rng.choice(("none", "stale", "file")),
        rng.choice((None, None, None, "listen", "chmod", "rename")),
        rng.choice(("lamp.sock", "a b.sock", "-x.sock")),
    )


def check_bind(case):
    state, fault, name = case
    with tempfile.TemporaryDirectory(prefix="il") as tmp:
        directory = pathlib.Path(tmp)
        path = directory / name
        if state == "stale":
            old = RealSocket(socket.AF_UNIX, socket.SOCK_STREAM)
            old.bind(str(path))
            old.close()  # a file nobody listens on
        elif state == "file":
            path.write_text("left behind")
        before = (path.exists(), path.lstat().st_ino if path.exists() else None)
        entries = sorted(p.name for p in directory.iterdir())
        ObservedSocket.watch = {"path": path, "seen": None, "fail": fault}
        patches = [mock.patch.object(lamp.socket, "socket", ObservedSocket)]
        real_chmod, real_rename = os.chmod, os.rename
        if fault == "chmod":
            patches.append(
                mock.patch.object(lamp.os, "chmod", side_effect=OSError("chmod failed"))
            )
        if fault == "rename":
            patches.append(
                mock.patch.object(
                    lamp.os, "rename", side_effect=OSError("rename failed")
                )
            )
        server = None
        try:
            for patch in patches:
                patch.start()
            try:
                server = lamp.Daemon().bind(path)
                raised = False
            except OSError:
                raised = True
        finally:
            for patch in reversed(patches):
                patch.stop()
            seen = ObservedSocket.watch["seen"]
            ObservedSocket.watch = None
        assert real_chmod is os.chmod and real_rename is os.rename
        assert raised == bool(fault), (raised, fault)
        if seen is not None:
            assert seen == before, (
                f"the path changed before the socket listened: {seen} vs {before}"
            )
        try:
            if fault:
                assert sorted(p.name for p in directory.iterdir()) == entries, (
                    "a failed bind left files"
                )
                assert (
                    path.exists(),
                    path.lstat().st_ino if path.exists() else None,
                ) == before
            else:
                assert sorted(p.name for p in directory.iterdir()) == sorted(
                    {*entries, name}
                ), "temp name left"
                assert (
                    stat.S_ISSOCK(path.lstat().st_mode)
                    and stat.S_IMODE(path.lstat().st_mode) == 0o600
                )
                with RealSocket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                    client.settimeout(2)
                    client.connect(str(path))  # nosafe: SAFE401
        finally:
            if server is not None:
                server.close()


class DaemonBindTest(unittest.TestCase):
    def test_the_socket_path_names_a_socket_only_once_it_listens_and_failures_leave_nothing(
        self,
    ):
        """For every starting state and failing step: path unchanged until listen, no litter."""
        forall(gen_bind, check_bind, cases=120)


# --- 61d092d: the scan child is always stopped and reaped ---------------------------------

OUTCOMES = ("dies", "ignored", "gone", "denied")


class FakeChild:
    args = ("bluetoothctl", "scan")

    def __init__(self, term, kill):
        self.script = {"terminate": term, "kill": kill}
        self.sent, self.waits = [], []
        self.alive = True

    def signal(self, name):
        self.sent.append(name)
        outcome = self.script[name]
        if outcome == "gone":
            self.alive = False  # Popen swallows a vanished process: nothing is raised
        elif outcome == "denied":
            raise PermissionError()
        elif outcome == "dies":
            self.alive = False

    def terminate(self):
        self.signal("terminate")

    def kill(self):
        self.signal("kill")

    def wait(self, timeout=None):
        self.waits.append(timeout)
        if self.alive:
            raise subprocess.TimeoutExpired("bluetoothctl", timeout)
        return 0


def gen_child(rng):
    return rng.choice(OUTCOMES), rng.choice(OUTCOMES)


def check_child(case):
    term, kill = case
    proc = FakeChild(term, kill)
    with mock.patch.object(lamp, "log", lambda *_: None):
        lamp.stop_child(proc)  # must not raise
    assert proc.sent[0] == "terminate" and len(set(proc.sent)) == len(proc.sent), (
        proc.sent
    )
    assert all(w == lamp.CHILD_STOP_S for w in proc.waits), "an unbounded wait"
    if term in ("dies", "gone"):
        assert proc.sent == ["terminate"] and len(proc.waits) == 1 and not proc.alive
    elif term == "denied":
        assert proc.sent == ["terminate"] and proc.waits == [], (
            "kept going after denial"
        )
    else:
        assert proc.sent[:2] == ["terminate", "kill"], (
            "kill must follow an ignored terminate"
        )
        if kill in ("dies", "gone"):
            assert len(proc.waits) == 2 and not proc.alive, "no wait after kill"


class StopChildTest(unittest.TestCase):
    def test_stop_child_escalates_term_kill_waits_after_each_and_never_raises(self):
        """For every way a child ignores or dies on each signal: bounded, ordered, reaped."""
        forall(gen_child, check_child, cases=60)


if __name__ == "__main__":
    unittest.main()
