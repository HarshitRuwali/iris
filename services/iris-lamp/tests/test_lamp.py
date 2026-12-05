"""Run: python3 -I services/iris-lamp/tests/test_lamp.py (from the repo root).

Checks iris_lamp without a lamp: the packet bytes of every command (the warm look is exact,
brightness stays in 0 to 100, no packet ever carries a dangerous opcode), the look and party
tables, the state file, the daemon's socket protocol and its connection queue against a fake
link, the direct path used when no daemon runs, and the gatttool session itself against a fake
`gatttool` (a small script run under the real `script`), so the pty plumbing is exercised
without Bluetooth. Nothing here opens a Bluetooth socket or touches the real state file:
the module replaces `lamp.Gatt` with a class that fails the run when anything builds it, and
refuses to start a gatttool session unless the program is a fake inside the temporary
directory and the address is the fake one. The temporary directory is removed on exit.
"""

import atexit
import contextlib
import importlib.util
import json
import os
import pathlib
import shutil
import signal
import stat
import tempfile
import threading
import time
from typing import ClassVar

HERE = pathlib.Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("iris_lamp", HERE.parent / "iris_lamp.py")
lamp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lamp)

lamp.SETTLE_S = 0
lamp.GAP_S = 0
TMP = pathlib.Path(tempfile.mkdtemp(prefix="iris-lamp-test-"))


def remove_tmp():
    """Delete the temporary directory, also when a check failed. A daemon thread that is
    still writing can put a file back mid-delete, so try a few times."""
    for _ in range(5):
        shutil.rmtree(TMP, ignore_errors=True)
        if not TMP.exists():
            return
        time.sleep(0.05)


atexit.register(remove_tmp)
FAKE_MAC = "AA:BB:CC:00:00:01"
os.environ["IRIS_LAMP_STATE"] = str(TMP / "state.json")
os.environ["IRIS_LAMP_SOCKET"] = str(TMP / "none.sock")
os.environ["IRIS_LAMP_MAC"] = FAKE_MAC
os.environ["IRIS_LAMP_GATTTOOL"] = str(TMP / "no-gatttool")

# No test may reach a real gatttool. Code that builds `lamp.Gatt` (the daemon's default
# link, the CLI's direct path) gets this class and the run fails; the session tests use
# REAL_GATT, whose start() refuses anything but a fake program and the fake address.
REAL_GATT = lamp.Gatt
REAL_START = REAL_GATT.start
VIOLATIONS = []


def violation(what):
    """Record it (a worker thread's SystemExit would vanish) and fail the run."""
    VIOLATIONS.append(what)
    raise SystemExit(f"FAIL {what}")


class ForbiddenGatt:
    def __init__(self, *args, **kwargs):
        violation("a test built the real Gatt (it would open a Bluetooth connection)")


def guarded_start(self):
    tool = pathlib.Path(os.environ.get("IRIS_LAMP_GATTTOOL", ""))
    if TMP not in tool.parents or self.mac != FAKE_MAC:
        violation(f"gatttool session for {self.mac!r} with {str(tool)!r}, not a fake")
    REAL_START(self)


REAL_GATT.start = guarded_start
lamp.Gatt = ForbiddenGatt
WARM = ["0101", "0264", "03ff7e1e000000"]
UNIX_STREAM = (lamp.socket.AF_UNIX, lamp.socket.SOCK_STREAM)


def check(ok, what):
    if not ok:
        raise SystemExit(f"FAIL {what}")


@contextlib.contextmanager
def env(**changes):
    """Set (or, with None, remove) environment variables for the block, then restore."""
    saved = {k: os.environ.get(k) for k in changes}
    try:
        for key, value in changes.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        yield
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def refused(fn, *args):
    """The LampError that `fn(*args)` raises; the test fails when it raises none."""
    try:
        fn(*args)
    except lamp.LampError as e:
        return e
    raise SystemExit(f"FAIL {getattr(fn, '__name__', fn)}{args} did not raise")


def up(link):
    """Bring a link up (the fake's or gatttool's connect)."""
    link.connect()  # nosafe: SAFE401
    return link


def new_unix_socket():
    """A fresh unix stream socket (the caller closes it)."""
    return lamp.socket.socket(*UNIX_STREAM)  # nosafe: SAFE401


def unix_client(path):
    """A raw client socket connected to the daemon at `path`."""
    raw = new_unix_socket()
    raw.connect(str(path))  # nosafe: SAFE401
    return raw


def hexes(result):
    return [p.hex() for p in result.packets]


def run_all(argvs, state=None):
    """Plan the command lines one after another, each from the state the last one left."""
    state = state or lamp.fresh_state()
    out = []
    for argv in argvs:
        result = lamp.plan(argv, state)
        out.append(result)
        state = result.state
    return out


def all_packets():
    """Every packet any command can produce: each look, mode, level and colour."""
    state = lamp.fresh_state()
    lines = [
        ["on"],
        ["off"],
        ["toggle"],
        ["default"],
        ["music"],
        ["party"],
        ["party", "off"],
    ]
    lines += [["preset", n] for n in list(lamp.PRESETS) + list(lamp.ALIASES)]
    lines += [["party", n] for n in lamp.PARTY_MODES]
    lines += [["brightness", str(n)] for n in range(-5, 300, 7)]
    lines += [["brightness", "up"], ["brightness", "down"], ["music", "250"]]
    lines += [["color", str(a), str(b), "255"] for a in (0, 126, 255) for b in (0, 30)]
    packets = []
    for argv in lines:
        result = lamp.plan(argv, state)
        packets += result.packets
        state = result.state
    return packets


def test_warm_is_exact():
    check(hexes(run_all([["preset", "warm"]])[0]) == WARM, "warm bytes")
    check(lamp.PRESETS["warm"] == (100, (255, 126, 30)), "warm row")
    first = run_all([["on"]])[0]
    check(hexes(first) == WARM, f"first on is warm: {hexes(first)}")
    check(hexes(run_all([["default"]])[0]) == WARM, "default")
    check(hexes(run_all([["preset", "default"]])[0]) == WARM, "preset default")


def test_packet_bytes():
    check(lamp.pkt_power(True) == bytes.fromhex("0101"), "on")
    check(lamp.pkt_power(False) == bytes.fromhex("0100"), "off")
    check(lamp.pkt_brightness(40).hex() == "0228", "brightness 40")
    check(
        lamp.pkt_color(1, 2, 3).hex() == "03010203000000", "colour has six data bytes"
    )
    check(lamp.pkt_mic(0, 50).hex() == "040032", "mic: effect then sensitivity")
    check(lamp.pkt_mic(9, 250).hex() == "040364", "mic is clamped")
    party = lamp.plan(["party"], lamp.fresh_state())
    check(
        party.packets[1].hex() == "0702506407063142" + "50",
        f"party {party.packets[1].hex()}",
    )
    palette = lamp.pkt_palette((2, 3, 4))
    check(
        palette.hex() == "032340" + "0000",
        f"palette(2,3,4) as in vclights: {palette.hex()}",
    )
    disco = lamp.plan(["party", "disco"], lamp.fresh_state()).packets[1]
    check(disco[:4].hex() == "07045f64", f"disco {disco.hex()}")
    chill = lamp.plan(["party", "chill"], lamp.fresh_state()).packets[1]
    check(chill[:4].hex() == "0701" + "0f64", f"chill {chill.hex()}")


def test_brightness_is_clamped_to_0_100():
    for word, want in (
        ("150", 100),
        ("100", 100),
        ("0", 0),
        ("-5", 0),
        ("255", 100),
        ("40%", 40),
    ):
        got = hexes(lamp.plan(["brightness", word], lamp.fresh_state()))[-1]
        check(got == f"02{want:02x}", f"brightness {word}: {got}")
    for word, want in (("150", 100), ("-5", 0), ("255", 100)):
        kept = lamp.plan(["brightness", word], lamp.fresh_state()).state["brightness"]
        check(kept == want, f"the state keeps brightness {word} as {kept}")
    state = dict(lamp.fresh_state(), brightness=90)
    check(
        hexes(lamp.plan(["brightness", "up"], state))[-1] == "0264", "up stops at 100"
    )
    check(
        lamp.plan(["brightness", "up"], state).state["brightness"] == 100, "state 100"
    )
    state = dict(lamp.fresh_state(), brightness=10)
    check(lamp.plan(["brightness", "down"], state).state["brightness"] == 0, "state 0")
    state = dict(lamp.fresh_state(), brightness=10)
    check(
        hexes(lamp.plan(["brightness", "down"], state))[-1] == "0200", "down stops at 0"
    )
    state = dict(lamp.fresh_state(), brightness=50)
    check(hexes(lamp.plan(["brightness", "up"], state))[-1] == "0246", "up is 20")
    check(hexes(lamp.plan(["brightness", "down"], state))[-1] == "021e", "down is 20")
    for bad in ("abc", "", "1.5"):
        check(
            refused(lamp.plan, ["brightness", bad], lamp.fresh_state()).code == 2, bad
        )


def test_no_dangerous_opcode_is_ever_built():
    packets = all_packets()
    check(len(packets) > 200, f"the sweep covered {len(packets)} packets")
    check(all(p[0] in lamp.OPCODES for p in packets), "an opcode outside the list")
    check(not any(p[0] in (0xF0, 0xFE, 0xFF) for p in packets), "a dangerous opcode")
    check(all(p[0] != 0x02 or p[1] <= 100 for p in packets), "brightness above 100")
    for op in (0xF0, 0xFE, 0xFF, 0x0E, 0x0F, 0x12):
        refused(lamp.check_packet, bytes([op, 1]))
    for packet in (b"", bytes([0xFF])):
        refused(lamp.check_packet, packet)


def test_tables():
    check(
        lamp.DEFAULT == "warm" and lamp.ALIASES["default"] == "warm", "default is warm"
    )
    for name, (level, rgb) in lamp.PRESETS.items():
        check(0 <= level <= 100 and len(rgb) == 3, f"{name} level")
        check(all(0 <= v <= 255 for v in rgb), f"{name} rgb")
    check(not set(lamp.ALIASES) & set(lamp.PRESETS), "an alias shadows a preset")
    check(set(lamp.ALIASES.values()) <= set(lamp.PRESETS), "an alias names no preset")
    wanted = "warm cozy night candle white daylight reading sunset ocean forest rose lavender"
    check(set(wanted.split()) <= set(lamp.PRESETS), "a named look is missing")
    plain = "red green blue purple pink orange yellow cyan"
    check(set(plain.split()) <= set(lamp.PRESETS), "a plain colour is missing")
    check(
        lamp.look_name("Cool") == "daylight" and lamp.look_name("dim") == "cozy",
        "aliases",
    )
    check(
        lamp.look_name("focus") == "reading" and lamp.look_name("neutral") == "white",
        "aliases",
    )
    check(lamp.look_name("nonsense") is None, "unknown look")
    check(
        lamp.PRESETS["night"][0] < lamp.PRESETS["cozy"][0] < lamp.PRESETS["warm"][0],
        "levels",
    )
    for name, (mode_id, speed, colors) in lamp.PARTY_MODES.items():
        check(1 <= mode_id <= 4, f"{name}: only the modes both families share")
        check(0 <= speed <= 100 and 1 <= len(colors) <= 8, f"{name} speed or palette")
        check(all(0 <= c <= 7 for c in colors), f"{name} palette index")
        check(len(colors) > 1, f"{name}: a one colour palette is ignored by the lamp")
    check(
        set(lamp.PARTY_MODES) >= {"party", "disco", "chill", "rainbow", "breathe"},
        "modes",
    )
    check("music" in lamp.list_text() and "cozy" in lamp.list_text(), "list text")


def test_state_machine():
    plans = run_all([["preset", "cozy"], ["off"], ["on"]])
    check(
        hexes(plans[2])[1:] == ["021e", "03ff7e1e000000"],
        f"on restores cozy {hexes(plans[2])}",
    )
    check(
        plans[2].state["preset"] == "cozy" and plans[2].state["power"], "state after on"
    )
    plans = run_all([["preset", "ocean"], ["party"], ["on"]])
    check(hexes(plans[2]) == WARM, f"on after a party is warm: {hexes(plans[2])}")
    check(plans[2].state["mode"] is None, "the party ended")
    plans = run_all([["preset", "ocean"], ["party", "disco"], ["party", "off"]])
    check(
        plans[2].packets[1:] == lamp.static_packets(80, (0, 120, 255))[1:],
        "party off: ocean",
    )
    check(
        plans[2].state["mode"] is None and plans[2].state["preset"] == "ocean",
        "back on ocean",
    )
    plans = run_all([["party"], ["party", "stop"]])
    check(
        hexes(plans[1]) == WARM,
        f"party stop with no look chosen is warm: {hexes(plans[1])}",
    )
    plans = run_all([["music"], ["party", "off"]])
    check(
        plans[0].state["mode"] == "music" and plans[1].state["mode"] is None,
        "music off",
    )
    # 90, not 50: 50 reacted too little on the real lamp
    check("04005a" in hexes(plans[0]), f"music defaults to 90: {hexes(plans[0])}")
    check(run_all([["party", "off"]])[0].packets == [], "no party: nothing to send")
    plans = run_all([["on"], ["toggle"], ["toggle"]])
    check(hexes(plans[1]) == ["0100"] and hexes(plans[2]) == WARM, "toggle")
    plans = run_all([["color", "10", "20", "30"], ["off"], ["on"]])
    check(hexes(plans[2])[-1] == "030a141e000000", "on restores a raw colour")
    check(
        hexes(run_all([["color", "red"]])[0])[-1] == "03ff0000000000", "colour by name"
    )
    check(
        hexes(run_all([["color", "300", "0", "0"]])[0])[-1] == "03ff0000000000",
        "clamped",
    )
    state = run_all([["brightness", "30"]])[0].state
    check(state["power"] and state["brightness"] == 30, "brightness turns the lamp on")


def test_commands_that_only_read_send_nothing():
    for argv in (["status"], ["list"]):
        check(
            lamp.plan(argv, lamp.fresh_state()).packets == [], f"{argv} sends nothing"
        )
    check("off" in lamp.plan(["status"], lamp.fresh_state()).message, "status text")


def test_usage_errors():
    for argv in (
        [],
        ["fly"],
        ["preset"],
        ["preset", "nothing"],
        ["color", "1", "2"],
        ["color", "red", "blue"],
        ["color", "nothing"],
        ["party", "nothing"],
        ["music", "loud"],
        ["on", "now"],
        ["brightness"],
    ):
        check(refused(lamp.plan, argv, lamp.fresh_state()).code == 2, f"{argv}: exit 2")


def test_state_file():
    path = TMP / "sub" / "state.json"
    check(lamp.read_state(path) == lamp.fresh_state(), "a missing file is the default")
    state = dict(lamp.fresh_state(), power=True, preset="ocean", brightness=80)
    lamp.write_state(state, path)
    check(stat.S_IMODE(path.stat().st_mode) == 0o600, "state file mode")
    got = lamp.read_state(path)
    check(
        got["preset"] == "ocean" and got["brightness"] == 80 and got["updated"],
        "round trip",
    )
    check(
        not [p for p in path.parent.iterdir() if p != path], "no temporary file is left"
    )
    path.write_text("{not json", encoding="utf-8")
    check(lamp.read_state(path) == lamp.fresh_state(), "a corrupt file is the default")
    path.write_text('["a list"]', encoding="utf-8")
    check(
        lamp.read_state(path) == lamp.fresh_state(), "a non-object file is the default"
    )
    path.write_text('{"preset": "rose", "stray": 1}', encoding="utf-8")
    got = lamp.read_state(path)
    check(got["preset"] == "rose" and "stray" not in got, "unknown keys are dropped")


class FakeLink:
    """A lamp connection that records its writes; `fail` makes connect() fail."""

    links: ClassVar[list] = []
    fail: ClassVar[bool] = False

    def __init__(self):
        self.writes = []
        self.is_up = False
        self.up = threading.Event()
        FakeLink.links.append(self)

    def connect(self):
        if FakeLink.fail:
            raise lamp.LampError("The lamp didn't answer", 1)
        self.is_up = True
        self.up.set()

    def write(self, packet):
        if not self.is_up:
            raise lamp.LampError("the lamp connection is gone", 1)
        self.writes.append(lamp.check_packet(packet).hex())

    def alive(self):
        return self.is_up

    def close(self):
        self.is_up = False


def new_daemon(name):
    FakeLink.links, FakeLink.fail = [], False
    return lamp.Daemon(FakeLink, TMP / f"{name}.json")


def wait_for(cond, what, seconds=5):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if cond():
            return
        time.sleep(0.01)
    raise SystemExit(f"FAIL timed out waiting for {what}")


def test_daemon_writes_when_connected():
    d = new_daemon("conn")
    link = FakeLink()
    up(link)
    d.adopt(link)
    ok, text = d.handle(["preset", "warm"])
    check(ok and text == "warm" and link.writes == WARM, f"{ok} {text} {link.writes}")
    check(
        lamp.read_state(d.state_file)["preset"] == "warm", "the state file was written"
    )
    ok, text = d.handle(["status"])
    check(ok and "lamp link: connected" in text, text)
    ok, text = d.handle(["fly"])
    check(not ok and "unknown command" in text, "a bad command is refused")
    check(link.writes == WARM, "a bad command writes nothing")


def test_daemon_queues_until_connected_then_sends_in_order():
    d = new_daemon("queue")
    ok, _ = d.handle(["preset", "red"])
    ok2, _ = d.handle(["off"])
    check(ok and ok2 and len(d.queue) == 2, "commands wait while connecting")
    ok, text = d.handle(["status"])
    check("lamp link: connecting" in text, text)
    link = FakeLink()
    up(link)
    d.adopt(link)
    check(link.writes == ["0101", "0264", "03ff0000000000", "0100"], f"{link.writes}")
    check(d.queue == [], "the queue is empty")


def test_daemon_drops_stale_and_excess_queue_entries():
    d = new_daemon("stale")
    d.handle(["preset", "red"])
    d.queue[0] = (time.monotonic() - lamp.QUEUE_AGE_S - 5, d.queue[0][1])
    d.handle(["preset", "blue"])
    link = FakeLink()
    up(link)
    d.adopt(link)
    check(
        link.writes[-1] == "030000ff000000" and "03ff0000000000" not in link.writes,
        "stale",
    )
    d = new_daemon("excess")
    for n in range(lamp.QUEUE_MAX + 5):
        d.handle(["brightness", str(n)])
    check(len(d.queue) == lamp.QUEUE_MAX, f"queue holds {len(d.queue)}")


def test_daemon_refuses_when_the_lamp_is_down():
    d = new_daemon("down")
    d.failures = lamp.DOWN_AFTER
    before = lamp.read_state(d.state_file)
    ok, text = d.handle(["preset", "red"])
    check(not ok and text == "The lamp didn't answer", f"{ok} {text}")
    check(
        lamp.read_state(d.state_file)["preset"] == before["preset"], "state unchanged"
    )
    ok, text = d.handle(["status"])
    check(ok and "lamp link: down" in text, text)
    ok, text = d.handle(["list"])
    check(ok and "looks:" in text, "list still works")


def test_a_dropped_link_holds_the_command():
    d = new_daemon("drop")
    link = FakeLink()
    up(link)
    d.adopt(link)
    link.close()
    ok, _ = d.handle(["preset", "pink"])
    check(ok and len(d.queue) == 1, "held for the reconnect")
    fresh = FakeLink()
    up(fresh)
    d.adopt(fresh)
    check(fresh.writes[-1] == "03ff3c8c000000", fresh.writes)


def test_the_connection_loop_reconnects_with_backoff():
    d = new_daemon("loop")
    waits = []
    d.stop.wait = lambda delay: waits.append(delay) or (len(waits) > 6 and d.stop.set())
    FakeLink.fail = True
    d.keep_connected()
    check(waits[:6] == [2, 4, 8, 15, 30, 60], f"backoff {waits}")
    check(d.failures >= 6 and d.link is None, "failures are counted")
    d = new_daemon("loop2")
    link_seen = []

    def stop_after_first(delay):
        link_seen.append(d.link)
        d.stop.set()

    real_alive = FakeLink.alive
    FakeLink.alive = lambda self: len(link_seen) == 0
    try:
        d.stop.wait = stop_after_first
        d.keep_connected()
    finally:
        FakeLink.alive = real_alive
    check(
        d.failures == 0 and len(FakeLink.links) == 1, "a good connect resets the count"
    )


def serve(daemon, sock):
    """Start the daemon's socket and return once it answers a request (a file that exists
    is not enough: a client that connects before listen() is refused)."""
    t = threading.Thread(target=daemon.listen, args=(sock,), daemon=True)
    t.start()
    wait_for(
        lambda: (
            lamp.client_call(["status"], sock, probe=True) is not None
            or not t.is_alive()
        ),
        "the daemon to answer",
    )
    check(t.is_alive(), "the daemon stopped before it served")
    return t


def test_socket_protocol():
    d = new_daemon("sock")
    link = FakeLink()
    up(link)
    d.adopt(link)
    sock = TMP / "d.sock"
    t = serve(d, sock)
    check(stat.S_IMODE(sock.stat().st_mode) == 0o600, "socket mode")
    check(
        lamp.client_call(["preset", "cozy"], sock) == (True, "cozy"),
        "preset over the socket",
    )
    check(link.writes == ["0101", "021e", "03ff7e1e000000"], f"{link.writes}")
    ok, text = lamp.client_call(["party", "disco"], sock)
    check(ok and text == "disco mode" and link.writes[-1].startswith("07045f64"), text)
    ok, text = lamp.client_call(["bogus"], sock)
    check(ok is False and "unknown command" in text, "bad command over the socket")
    ok, text = lamp.client_call(["status"], sock)
    check(ok and "disco" in text and "connected" in text, text)
    raw = unix_client(sock)
    raw.sendall(b'{"argv": "on"}\n')
    reply = json.loads(raw.makefile("rb").readline())
    raw.close()
    check(reply == {"ok": False, "text": "bad request"}, f"malformed request: {reply}")
    raw = unix_client(sock)
    raw.sendall(b"not json\n")
    check(json.loads(raw.makefile("rb").readline())["ok"] is False, "not json")
    raw.close()
    check(not [p.name for p in TMP.glob(".*.sock")], "no temporary socket name is left")
    second = new_daemon("sock2")
    e = refused(second.listen, sock)
    check("another" in str(e), str(e))
    d.stop.set()
    t.join(5)
    check(not sock.exists(), "the socket is removed on stop")


def test_a_stale_socket_file_is_replaced():
    sock = TMP / "stale.sock"
    s = new_unix_socket()
    s.bind(str(sock))
    s.close()  # a file nobody listens on
    check(sock.exists(), "stale socket set up")
    d = new_daemon("stalesock")
    t = threading.Thread(target=d.listen, args=(sock,), daemon=True)
    t.start()
    wait_for(lambda: lamp.client_call(["status"], sock, probe=True), "the new daemon")
    d.stop.set()
    t.join(5)


def test_the_cli_goes_through_the_daemon_when_one_runs():
    d = new_daemon("cli")
    link = FakeLink()
    up(link)
    d.adopt(link)
    sock = TMP / "cli.sock"
    t = serve(d, sock)
    direct = []

    def no_direct(argv, *args, **kwargs):
        direct.append(argv)
        raise SystemExit(f"FAIL {argv} took the direct path with a daemon running")

    real_direct, lamp.run_direct = lamp.run_direct, no_direct
    os.environ["IRIS_LAMP_SOCKET"] = str(sock)
    try:
        status, text = lamp.run(["preset", "warm"])
        check(status == 0 and text == "warm", f"{status} {text}")
        check(link.writes == WARM, "the daemon wrote it")
        check(direct == [] and len(FakeLink.links) == 1, "no direct connection")
        d.failures = lamp.DOWN_AFTER
        link.close()
        status, text = lamp.run(["preset", "red"])
        check(status == 1 and text == "The lamp didn't answer", f"{status} {text}")
        status, text = lamp.run(["bogus"])
        check(
            status == 1 and "unknown command" in text,
            "the daemon's refusal is status 1",
        )
        check(direct == [] and len(FakeLink.links) == 1, "the daemon answered all")
    finally:
        lamp.run_direct = real_direct
        os.environ["IRIS_LAMP_SOCKET"] = str(TMP / "none.sock")
        d.stop.set()
        t.join(5)


def test_fallback_connects_directly_without_a_daemon():
    FakeLink.links, FakeLink.fail = [], False
    lamp.Gatt, guard = FakeLink, lamp.Gatt
    try:
        status, text = lamp.run(["preset", "cozy"])
        check(status == 0 and text == "cozy", f"{status} {text}")
        check(len(FakeLink.links) == 1, "one connection")
        check(FakeLink.links[0].writes == ["0101", "021e", "03ff7e1e000000"], "writes")
        check(not FakeLink.links[0].is_up, "it disconnected")
        check(lamp.read_state()["preset"] == "cozy", "the state was saved")
        status, text = lamp.run(["status"])
        check(
            status == 0 and "no daemon running" in text and len(FakeLink.links) == 1,
            text,
        )
        status, text = lamp.run(["list"])
        check(
            status == 0 and "looks:" in text and len(FakeLink.links) == 1,
            "list is local",
        )
        FakeLink.fail = True
        status, text = lamp.run(["off"])
        check(status == 1 and text == "The lamp didn't answer", f"{status} {text}")
        check(
            lamp.read_state()["power"] is True,
            "a failed send does not change the state",
        )
        FakeLink.fail = False
        status, text = lamp.run(["fly"])
        check(status == 2 and "unknown command" in text, f"{status} {text}")
        status, text = lamp.run([])
        check(status == 0 and "Usage: iris-lamp" in text, "no arguments prints usage")
        status, text = lamp.run(["--help"])
        check(status == 0 and "party" in text, "help")
    finally:
        lamp.Gatt = guard


FAKE_GATTTOOL = """#!/usr/bin/env python3
import os, sys, time
log = open(os.environ["FAKE_LOG"], "a")
print(" ".join(sys.argv[1:]), file=log, flush=True)
mode = os.environ.get("FAKE_MODE", "ok")
sys.stdout.write("\\x1b[0m[AA:BB:CC:00:00:01][LE]> ")
sys.stdout.flush()
for line in sys.stdin:
    line = line.strip()
    print(line, file=log, flush=True)
    if line == "connect" and mode == "ok":
        time.sleep(0.3)
        sys.stdout.write("Attempting to connect to AA:BB:CC:00:00:01\\r\\n")
        sys.stdout.write("\\x1b[1mConnection successful\\x1b[0m\\r\\n[AA:BB:CC:00:00:01][LE]> ")
        sys.stdout.flush()
    elif line == "connect":
        sys.stdout.write("connect error: Transport endpoint is not connected (107)\\r\\n")
        sys.stdout.flush()
    elif line == "drop":
        sys.stdout.write("\\r\\n[AA:BB:CC:00:00:01][LE]> Disconnected\\r\\n")
        sys.stdout.flush()
    elif line in ("exit", "quit"):
        break
"""


def fake_gatttool(mode="ok"):
    path = TMP / "fake-gatttool"
    path.write_text(FAKE_GATTTOOL, encoding="utf-8")
    path.chmod(0o755)
    log = TMP / f"fake-{mode}.log"
    log.write_text("", encoding="utf-8")
    os.environ.update(
        IRIS_LAMP_GATTTOOL=str(path),
        FAKE_LOG=str(log),
        FAKE_MODE=mode,
        IRIS_LAMP_MAC=FAKE_MAC,
    )
    return log


def test_the_gatttool_session_in_a_pty():
    log = fake_gatttool()
    g = REAL_GATT(timeout=15)
    argv = g.command()
    check(argv[:2] == ["script", "-qfc"] and argv[3] == "/dev/null", f"{argv}")
    check(argv[2].endswith(f"-t public -b {FAKE_MAC} -I"), f"{argv[2]}")
    up(g)
    check(g.alive(), "connected")
    g.write(bytes.fromhex("0264"))
    g.write(bytes.fromhex("03ff7e1e000000"))
    wait_for(
        lambda: "char-write-cmd 0x0006 03ff7e1e000000" in log.read_text(), "the writes"
    )
    g.close()
    text = log.read_text()
    check(
        f"-t public -b {FAKE_MAC} -I" in text,
        "gatttool got the public address type",
    )
    check("connect\n" in text and "char-write-cmd 0x0006 0264\n" in text, text)
    check("disconnect" in text, "it disconnected")
    check(not g.alive(), "closed")
    refused(g.write, bytes.fromhex("0264"))


def test_a_failed_connect_and_a_drop_are_noticed():
    fake_gatttool("fail")
    g = REAL_GATT(timeout=15)
    e = refused(up, g)
    check(str(e) == "The lamp didn't answer" and e.code == 1, str(e))
    check(g.proc.poll() is not None, "the failed session was stopped")
    fake_gatttool("ok")
    g = REAL_GATT(timeout=15)
    up(g)
    g.send_line("drop")
    wait_for(g.lost.is_set, "the drop")
    check(not g.alive(), "a dropped link is not alive")
    g.close()


def test_feed_reads_the_output_the_way_gatttool_prints_it():
    g = REAL_GATT()
    g.feed("Attempting to connect to AA:BB:CC:00:00:01\r\n")
    check(not g.up.is_set() and not g.lost.is_set(), "attempting is not success")
    g.feed("\x1b[1m[C7:F7][LE]>\x1b[0m Connection succ")
    check(not g.up.is_set(), "half a line is not success")
    g.feed("essful\r\n")
    check(
        g.up.is_set() and not g.lost.is_set(), "success across two chunks, ANSI removed"
    )
    g.feed("[C7:F7][LE]> Disconnected\r\n")
    check(g.lost.is_set() and not g.alive(), "a disconnect")
    g = REAL_GATT()
    g.feed("connect error: Transport endpoint is not connected (107)")
    check(g.lost.is_set(), "a connect error")


def test_the_environment_overrides_the_address():
    # Only objects are built and command() is read: nothing here is started.
    with env(IRIS_LAMP_MAC=FAKE_MAC, IRIS_LAMP_HANDLE=None, IRIS_LAMP_GATTTOOL=None):
        g = REAL_GATT()
        check(g.mac == FAKE_MAC and g.handle == "0x0006", f"{g.mac} {g.handle}")
        check(f"gatttool -t public -b {FAKE_MAC} -I" in g.command()[2], g.command())
    with env(IRIS_LAMP_MAC="11:22:33:44:55:66"):
        check(REAL_GATT().mac == "11:22:33:44:55:66", "IRIS_LAMP_MAC")
    with env(IRIS_LAMP_MAC="x; rm -rf /"):
        check("'x; rm -rf /'" in REAL_GATT().command()[2], "the address is quoted")


def test_the_address_is_required():
    """No default: unset, empty or blank IRIS_LAMP_MAC is a clear error, and no program
    is started (the fake gatttool would record a call, and the guard would fail the run)."""
    state = pathlib.Path(os.environ["IRIS_LAMP_STATE"])
    before = state.read_bytes() if state.exists() else None
    for value in (None, "", "  "):
        with env(IRIS_LAMP_MAC=value):
            try:
                REAL_GATT()
            except lamp.LampError as e:
                check(str(e).startswith("IRIS_LAMP_MAC is not set"), str(e))
                check(e.code == 2, f"exit status {e.code}")
            else:
                raise SystemExit(f"FAIL a Gatt was built with IRIS_LAMP_MAC={value!r}")
            # the command line: one line naming the setting, a non-zero status, no daemon
            # socket, no state written, and the Bluetooth class never built
            lamp.Gatt = (
                REAL_GATT  # the CLI builds the real class; its start() stays guarded
            )
            try:
                status, text = lamp.run(["on"])
            finally:
                lamp.Gatt = ForbiddenGatt
            check(status == 2 and text.startswith("IRIS_LAMP_MAC is not set"), text)
            check("\n" not in text, text)
            status, text = lamp.run(["daemon"])
            check(status == 2 and text.startswith("IRIS_LAMP_MAC is not set"), text)
    after = state.read_bytes() if state.exists() else None
    check(before == after, "the state file changed")
    check(not VIOLATIONS, f"{VIOLATIONS}")


def test_the_guard_refuses_a_real_gatttool():
    """The guard itself: building Gatt through the module fails, and so does a session
    with a program outside the temporary directory or with another address."""
    for build in (lamp.Gatt, lamp.Daemon().factory):
        try:
            build()
        except SystemExit as e:
            check("built the real Gatt" in str(e), str(e))
        else:
            raise SystemExit("FAIL the guard let a Gatt be built")
    VIOLATIONS.clear()
    for tool, mac in (
        ("/usr/bin/gatttool", FAKE_MAC),
        (str(TMP / "x"), "AA:BB:CC:00:00:02"),
    ):
        with env(IRIS_LAMP_GATTTOOL=tool):
            try:
                REAL_GATT(mac=mac).start()
            except SystemExit as e:
                check("not a fake" in str(e), str(e))
            else:
                raise SystemExit(f"FAIL the guard let {tool} {mac} start")
    check(len(VIOLATIONS) == 2, f"each refusal was recorded: {VIOLATIONS}")
    VIOLATIONS.clear()


STUBBORN = """#!/usr/bin/env python3
import signal, sys, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
print("up", flush=True)
time.sleep(60)
"""


def test_stop_session_reaps_what_ignores_term():
    path = TMP / "stubborn"
    path.write_text(STUBBORN, encoding="utf-8")
    path.chmod(0o755)
    saved = (lamp.EXIT_S, lamp.TERM_S, lamp.KILL_S)
    lamp.EXIT_S, lamp.TERM_S, lamp.KILL_S = 0.2, 0.2, 3
    try:
        g = REAL_GATT()
        g.proc = lamp.subprocess.Popen(
            [str(path)], stdout=lamp.subprocess.PIPE, start_new_session=True
        )
        check(g.proc.stdout.readline() == b"up\n", "the stubborn process started")
        g.stop_session()
        check(
            g.proc.poll() is not None,
            "KILL was followed by a wait: the leader is reaped",
        )
        check(g.proc.returncode == -signal.SIGKILL, f"killed: {g.proc.returncode}")
        g.proc.stdout.close()
    finally:
        lamp.EXIT_S, lamp.TERM_S, lamp.KILL_S = saved


test_warm_is_exact()
test_packet_bytes()
test_brightness_is_clamped_to_0_100()
test_no_dangerous_opcode_is_ever_built()
test_tables()
test_state_machine()
test_commands_that_only_read_send_nothing()
test_usage_errors()
test_state_file()
test_daemon_writes_when_connected()
test_daemon_queues_until_connected_then_sends_in_order()
test_daemon_drops_stale_and_excess_queue_entries()
test_daemon_refuses_when_the_lamp_is_down()
test_a_dropped_link_holds_the_command()
test_the_connection_loop_reconnects_with_backoff()
test_socket_protocol()
test_a_stale_socket_file_is_replaced()
test_the_cli_goes_through_the_daemon_when_one_runs()
test_fallback_connects_directly_without_a_daemon()
test_the_gatttool_session_in_a_pty()
test_a_failed_connect_and_a_drop_are_noticed()
test_feed_reads_the_output_the_way_gatttool_prints_it()
test_the_environment_overrides_the_address()
test_the_address_is_required()
test_the_guard_refuses_a_real_gatttool()
test_stop_session_reaps_what_ignores_term()
check(not VIOLATIONS, f"a test reached for a real gatttool: {VIOLATIONS}")
print(
    "ok: iris-lamp packets, looks, state, daemon socket, fallback and the gatttool session"
)
