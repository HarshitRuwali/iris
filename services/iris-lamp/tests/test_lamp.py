"""Run: python3 -I services/iris-lamp/tests/test_lamp.py (from the repo root).

Checks iris_lamp without a lamp: the packet bytes of every command (the warm look is exact,
brightness stays in 0 to 100, no packet ever carries a dangerous opcode), the look and party
tables, the state file, the daemon's socket protocol and its connection queue against a fake
link, the direct path used when no daemon runs, and the BlueZ transport itself against a
fake `busctl` and a fake `bluetoothctl` (small scripts that record their arguments), so the
D-Bus calls are checked without Bluetooth. Nothing here opens a Bluetooth connection or
touches the real state file: the module replaces `lamp.BlueZ` with a class that fails the run
when anything builds it, and refuses to run a program that is not a fake inside the temporary
directory. The temporary directory is removed on exit.
"""

import atexit
import contextlib
import importlib.util
import json
import os
import pathlib
import shutil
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
os.environ["IRIS_LAMP_BUSCTL"] = str(TMP / "no-busctl")
os.environ["IRIS_LAMP_BLUETOOTHCTL"] = str(TMP / "no-bluetoothctl")

# No test may reach a real busctl or bluetoothctl. Code that builds `lamp.BlueZ` (the daemon's
# default link, the CLI's direct path) gets this class and the run fails; the transport tests
# use REAL_BLUEZ, whose program runs refuse anything that is not a fake inside TMP.
REAL_BLUEZ = lamp.BlueZ
REAL_RUN_TOOL = lamp.run_tool
REAL_SPAWN = REAL_BLUEZ.spawn_scan
VIOLATIONS = []


def violation(what):
    """Record it (a worker thread's SystemExit would vanish) and fail the run."""
    VIOLATIONS.append(what)
    raise SystemExit(f"FAIL {what}")


class ForbiddenBlueZ:
    def __init__(self, *args, **kwargs):
        violation("a test built the real BlueZ (it would open a Bluetooth connection)")


def fake_only(program):
    if TMP not in pathlib.Path(program).parents:
        violation(f"ran {program!r}, not a fake inside the temporary directory")


def guarded_run_tool(program, args, timeout):
    fake_only(program)
    return REAL_RUN_TOOL(program, args, timeout)


def guarded_spawn(self, mode):
    fake_only(self.ctl_program)
    return REAL_SPAWN(self, mode)


lamp.run_tool = guarded_run_tool
REAL_BLUEZ.spawn_scan = guarded_spawn
lamp.BlueZ = ForbiddenBlueZ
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
    """Bring a link up (the fake's or BlueZ's connect)."""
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
    check("not read back" in text and "reachable" not in text, text)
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
    first = text.splitlines()[0]
    check("NOT reachable" in first and "not read back" not in first, first)
    check("not reachable: The lamp didn't answer" in text, text)
    d.last_error = "busctl is not installed"
    ok, text = d.handle(["status"])
    check("not reachable: busctl is not installed" in text, text)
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
    lamp.BlueZ, guard = FakeLink, lamp.BlueZ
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
        lamp.BlueZ = guard


FAKE_DEV = "/org/bluez/hci0/dev_AA_BB_CC_00_00_01"
CHAR5 = FAKE_DEV + "/service0004/char0005"

# A fake busctl: it records its argv (one JSON line) and answers from the JSON file FAKE_CFG,
# which a test rewrites between calls. A scan is the marker file the fake bluetoothctl keeps.
FAKE_BUSCTL = """#!/usr/bin/env python3
import json, os, sys, time
cfg = json.load(open(os.environ["FAKE_CFG"]))
argv = sys.argv[1:]
open(os.environ["FAKE_LOG"], "a").write(json.dumps(argv) + "\\n")
def fail(text, code=1):
    sys.stderr.write(text + "\\n")
    sys.exit(code)
if cfg.get("down"):
    fail("Failed to connect to bus: No such file or directory")
args = [a for a in argv[1:] if not a.startswith("--timeout")]
verb = args[0]
if verb == "tree":
    print("\\n".join(cfg["tree"]))
elif verb == "get-property":
    prop = args[4]
    scanning = os.path.exists(os.environ["FAKE_SCAN"])
    if prop == "Address":
        if cfg["device"] or (scanning and cfg["scan_finds"]):
            print('s "AA:BB:CC:00:00:01"')
        else:
            fail("Failed to get property Address: Unknown object")
    elif prop == "ServicesResolved":
        print("b true" if cfg["resolved"] else "b false")
    elif prop == "Connected":
        print("b true" if cfg["connected"] else "b false")
elif verb == "call":
    iface, method = args[3], args[4]
    if iface == "org.bluez.Bearer.LE1" and not cfg["bearer"]:
        fail('Method "%s" with signature "" on interface "%s" doesn\\'t exist' % (method, iface))
    if iface == "org.bluez.Device1" and method == "Connect" and cfg.get("device_connect_fails"):
        fail("Call failed: No more profiles to connect to")
    if method == "Connect" and cfg.get("connect_error"):
        fail(cfg["connect_error"])
    if method == "Connect" and cfg.get("connect_hang"):
        time.sleep(30)
    if method == "WriteValue" and cfg.get("write_fails"):
        fail("Call failed: Not connected")
"""

FAKE_BLUETOOTHCTL = """#!/usr/bin/env python3
import json, os, signal, sys, time
cfg = json.load(open(os.environ["FAKE_CFG"]))
open(os.environ["FAKE_LOG"], "a").write(json.dumps(["bluetoothctl"] + sys.argv[1:]) + "\\n")
if sys.argv[-2:] == ["scan", "le"] and cfg.get("le_fails"):
    sys.exit(1)
if cfg.get("scan_fails"):
    sys.exit(1)
def leave(*_):
    os.path.exists(os.environ["FAKE_SCAN"]) and os.remove(os.environ["FAKE_SCAN"])
    sys.exit(0)
signal.signal(signal.SIGTERM, leave)
open(os.environ["FAKE_SCAN"], "w").write("scanning")
time.sleep(30)
leave()
"""

BASE_CFG = {
    "device": True,
    "scan_finds": True,
    "bearer": True,
    "resolved": True,
    "connected": True,
    "tree": [
        "/",
        "/org/bluez",
        FAKE_DEV,
        FAKE_DEV + "/service0004",
        CHAR5,
        FAKE_DEV + "/service0004/char0007",
        "/org/bluez/hci0/dev_11_22_33_44_55_66/service0004/char0005",
    ],
}


class Fakes:
    """The fake programs in a fresh directory, and their settings and log."""

    def __init__(self, name, **cfg):
        self.dir = TMP / name
        self.dir.mkdir()
        self.log = self.dir / "log"
        self.log.write_text("", encoding="utf-8")
        self.scan = self.dir / "scanning"
        self.cfg_file = self.dir / "cfg.json"
        self.set(**cfg)
        for prog, body in (
            ("busctl", FAKE_BUSCTL),
            ("bluetoothctl", FAKE_BLUETOOTHCTL),
        ):
            path = self.dir / prog
            path.write_text(body, encoding="utf-8")
            path.chmod(0o755)
        self.env = env(
            IRIS_LAMP_BUSCTL=str(self.dir / "busctl"),
            IRIS_LAMP_BLUETOOTHCTL=str(self.dir / "bluetoothctl"),
            FAKE_CFG=str(self.cfg_file),
            FAKE_LOG=str(self.log),
            FAKE_SCAN=str(self.scan),
            IRIS_LAMP_MAC=FAKE_MAC,
            IRIS_LAMP_HANDLE=None,
            IRIS_LAMP_ADAPTER=None,
        )

    def set(self, **cfg):
        self.cfg = {**getattr(self, "cfg", BASE_CFG), **cfg}
        self.cfg_file.write_text(json.dumps(self.cfg), encoding="utf-8")

    def calls(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def busctl_calls(self):
        return [c for c in self.calls() if c[0] != "bluetoothctl"]

    def mark(self):
        """Forget what was logged so far."""
        self.log.write_text("", encoding="utf-8")

    def __enter__(self):
        self.env.__enter__()
        return self

    def __exit__(self, *exc):
        return self.env.__exit__(*exc)


def link(**kw):
    """A real BlueZ transport, with short waits so the tests stay quick."""
    return REAL_BLUEZ(timeout=kw.pop("timeout", 5), **kw)


def has_call(calls, *words):
    """True when one logged call contains all the words, in order."""
    for c in calls:
        it = iter(c)
        if all(w in it for w in words):
            return True
    return False


def test_a_write_is_a_write_without_response_with_the_exact_arguments():
    with Fakes("write") as f:
        g = up(link())
        f.mark()
        g.write(bytes.fromhex("03ff7e1e000000"))
        g.write(bytes.fromhex("0264"))
        want = [
            ["--system", "call", "org.bluez", CHAR5, "org.bluez.GattCharacteristic1"]
            + ["WriteValue", "aya{sv}", "7", "3", "255", "126", "30", "0", "0", "0"]
            + ["1", "type", "s", "command"],
            ["--system", "call", "org.bluez", CHAR5, "org.bluez.GattCharacteristic1"]
            + ["WriteValue", "aya{sv}", "2", "2", "100", "1", "type", "s", "command"],
        ]
        check(f.calls() == want, f"{f.calls()}")
        f.mark()
        e = refused(g.write, b"\xf0\x00")
        check(
            "refusing" in str(e) and f.calls() == [],
            "a dangerous opcode never reaches busctl",
        )
        g.close()


def test_connect_uses_the_le_bearer_and_waits_for_the_services():
    with Fakes("bearer") as f:
        g = up(link())
        calls = f.calls()
        check(calls[0][:3] == ["--system", "get-property", "org.bluez"], f"{calls[0]}")
        connect = [c for c in calls if "Connect" in c]
        check(
            connect
            == [
                ["--system", "--timeout=5", "call", "org.bluez", FAKE_DEV]
                + ["org.bluez.Bearer.LE1", "Connect"]
            ],
            f"{connect}",
        )
        check(
            has_call(calls, "get-property", "ServicesResolved"),
            "waited for the services",
        )
        check(not has_call(calls, "bluetoothctl"), "no scan: the device was known")
        check(g.alive() and g.char == CHAR5, f"{g.char}")
        f.set(resolved=False)
        f.mark()
        slow = link(timeout=1)
        lamp.RESOLVE_POLL_S, saved = 0.05, lamp.RESOLVE_POLL_S
        try:
            e = refused(up, slow)
        finally:
            lamp.RESOLVE_POLL_S = saved
        check("services were not read" in str(e) and e.code == 1, str(e))
        check(has_call(f.calls(), "Disconnect"), "a half-open link is closed")
        g.close()


def test_a_link_bluez_already_holds_is_used():
    """BlueZ answers Connect with "Already Connected" when it holds the link (seen on
    the real lamp after another program had connected): that is a working link, to be
    written to and disconnected like one this program opened."""
    with Fakes("already", connect_error="Call failed: Already Connected") as f:
        g = up(link())
        check(g.alive() and g.char == CHAR5, "the held link is adopted")
        g.write(lamp.pkt_power(True))
        check(has_call(f.calls(), "WriteValue"), "and written to")
        f.mark()
        g.close()
        check(has_call(f.calls(), "Disconnect"), "and disconnected on close")
    with Fakes("refused", connect_error="Call failed: Software caused abort") as f:
        e = refused(up, link())
        check("connecting to the lamp failed" in str(e), str(e))


def test_connect_falls_back_to_device1_when_bearer_is_missing():
    with Fakes("fallback", bearer=False) as f:
        g = up(link())
        calls = f.calls()
        check(has_call(calls, "org.bluez.Bearer.LE1", "Connect"), "bearer tried first")
        check(
            has_call(
                calls, "--timeout=5", "call", FAKE_DEV, "org.bluez.Device1", "Connect"
            ),
            f"{calls}",
        )
        check(g.alive(), "connected over Device1")
        f.mark()
        g.close()
        check(
            f.calls()
            == [
                ["--system", "--timeout=10", "call", "org.bluez", FAKE_DEV]
                + ["org.bluez.Device1", "Disconnect"]
            ],
            "the bearer is not asked again: Disconnect goes to Device1 at once",
        )


def test_a_scan_runs_only_when_bluez_has_forgotten_the_lamp():
    with Fakes("noscan") as f:
        g = up(link())
        check(not has_call(f.calls(), "bluetoothctl"), "device known: no scan")
        g.close()
    with Fakes("scan", device=False) as f:
        g = up(link())
        calls = f.calls()
        check(
            ["bluetoothctl", "--timeout", "20", "scan", "le"] in calls
            and not has_call(calls, "scan", "on"),
            f"{calls}",
        )
        check(has_call(calls, "Connect"), "connected after the scan found it")
        wait_for(lambda: not f.scan.exists(), "the scan child to be stopped")
        g.close()
    with Fakes("scan-on", device=False, le_fails=True) as f:
        g = up(link())
        check(
            ["bluetoothctl", "--timeout", "20", "scan", "on"] in f.calls(),
            "scan on is the fallback when scan le exits at once",
        )
        wait_for(lambda: not f.scan.exists(), "the scan child to be stopped")
        g.close()


def test_the_characteristic_comes_from_the_value_handle():
    with Fakes("char"):
        check(link().char_suffix() == "/char0005", "0x0006 is char0005")
        check(link(handle="0x0008").char_suffix() == "/char0007", "0x0008 is char0007")
        check(link(handle="0x00ff").char_suffix() == "/char00fe", "0x00ff is char00fe")
        g = up(link(handle="0x0008"))
        check(g.char == FAKE_DEV + "/service0004/char0007", g.char)
        g.close()
        with env(IRIS_LAMP_HANDLE="0x0006"):
            g = up(link())
            check(g.char == CHAR5, "the environment names the handle")
            g.close()
        e = refused(up, link(handle="0x0040"))
        check("0x0040" in str(e) and "char003f" in str(e), str(e))
        for bad in ("zz", "0x0000", "0x10000"):
            refused(link(handle=bad).char_suffix)


def test_the_adapter_and_address_make_the_object_path():
    with Fakes("path"):
        check(link().device_path() == FAKE_DEV, link().device_path())
        with env(IRIS_LAMP_ADAPTER="hci1"):
            check(link().device_path() == FAKE_DEV.replace("hci0", "hci1"), "adapter")
        check(
            link(mac="aa:bb:cc:00:00:02")
            .device_path()
            .endswith("dev_AA_BB_CC_00_00_02"),
            "mac",
        )
        for bad in ("x; rm -rf /", "AA:BB", ""):
            refused(link(mac=bad or "nope").device_path)
        with env(IRIS_LAMP_ADAPTER="hci0/../x"):
            refused(link().device_path)
    with env(
        IRIS_LAMP_BUSCTL=None, IRIS_LAMP_BLUETOOTHCTL=None, IRIS_LAMP_ADAPTER=None
    ):
        g = REAL_BLUEZ()
        check(
            (g.busctl_program, g.ctl_program, g.adapter)
            == ("busctl", "bluetoothctl", "hci0"),
            "defaults",
        )


def test_the_address_is_required():
    """No default: unset, empty or blank IRIS_LAMP_MAC is a clear error, and no program
    is started (the guard would record a violation and fail the run)."""
    state = pathlib.Path(os.environ["IRIS_LAMP_STATE"])
    before = state.read_bytes() if state.exists() else None
    for value in (None, "", "  "):
        with env(IRIS_LAMP_MAC=value):
            try:
                REAL_BLUEZ()
            except lamp.LampError as e:
                check(str(e).startswith("IRIS_LAMP_MAC is not set"), str(e))
                check(e.code == 2, f"exit status {e.code}")
            else:
                raise SystemExit(f"FAIL a BlueZ was built with IRIS_LAMP_MAC={value!r}")
            # the command line: one line naming the setting, a non-zero status, no daemon
            # socket, no state written, and the Bluetooth class never built
            lamp.BlueZ = (
                REAL_BLUEZ  # the CLI builds the real class; its programs stay guarded
            )
            try:
                status, text = lamp.run(["on"])
            finally:
                lamp.BlueZ = ForbiddenBlueZ
            check(status == 2 and text.startswith("IRIS_LAMP_MAC is not set"), text)
            check("\n" not in text, text)
            status, text = lamp.run(["daemon"])
            check(status == 2 and text.startswith("IRIS_LAMP_MAC is not set"), text)
    after = state.read_bytes() if state.exists() else None
    check(before == after, "the state file changed")
    check(not VIOLATIONS, f"{VIOLATIONS}")


def test_alive_asks_bluez_at_most_once_per_interval():
    saved = lamp.ALIVE_CHECK_S
    lamp.ALIVE_CHECK_S = 0.4
    try:
        with Fakes("alive") as f:
            g = up(link())
            f.mark()
            check(all(g.alive() for _ in range(50)), "alive while connected")
            check(f.calls() == [], "no busctl call inside the interval")
            time.sleep(0.45)
            check(g.alive(), "still connected")
            for _ in range(50):
                g.alive()
            asked = [c for c in f.calls() if "Connected" in c]
            check(len(asked) == 1, f"one check per interval: {f.calls()}")
            f.set(connected=False)
            check(g.alive(), "the answer is remembered between checks")
            time.sleep(0.45)
            check(not g.alive() and g.lost.is_set(), "a dropped link is noticed")
            f.mark()
            check(not g.alive() and f.calls() == [], "and not asked about again")
            g.close()
    finally:
        lamp.ALIVE_CHECK_S = saved


def test_a_failed_write_marks_the_link_lost_at_once():
    with Fakes("lost") as f:
        g = up(link())
        check(g.alive(), "up")
        f.set(write_fails=True)
        e = refused(g.write, bytes.fromhex("0264"))
        check("connection is gone" in str(e) and e.code == 1, str(e))
        check(not g.alive(), "the link is lost without waiting for the next check")
        f.mark()
        refused(g.write, bytes.fromhex("0264"))
        check(f.calls() == [], "a lost link makes no more calls")
        g.close()


def test_each_failure_has_its_own_message():
    messages = []
    program_missing = TMP / "absent"
    with Fakes("err") as f:
        with env(IRIS_LAMP_BUSCTL=str(program_missing)):
            e = refused(up, link())
        messages.append(str(e))
        check("absent is not installed" in str(e) and "busctl" in str(e), str(e))
        f.set(device=False)
        with env(IRIS_LAMP_BLUETOOTHCTL=str(program_missing)):
            e = refused(up, link())
        messages.append(str(e))
        check(
            "absent is not installed" in str(e) and "ships with BlueZ" in str(e), str(e)
        )
        f.set(device=True, down=True)
        e = refused(up, link())
        messages.append(str(e))
        check("Bluetooth service is not answering" in str(e), str(e))
        f.set(down=False, device=False, scan_finds=False)
        saved = (lamp.SCAN_S, lamp.SCAN_POLL_S)
        lamp.SCAN_S, lamp.SCAN_POLL_S = 1.0, 0.1
        try:
            e = refused(up, link())
        finally:
            lamp.SCAN_S, lamp.SCAN_POLL_S = saved
        messages.append(str(e))
        check("not found in a Bluetooth scan" in str(e), str(e))
        check("switched off" in str(e) and "phone app" in str(e), str(e))
        wait_for(lambda: not f.scan.exists(), "the scan child to be stopped")
        f.set(device=True, scan_fails=True)
        f.set(device=False, scan_finds=True)
        e = refused(up, link())
        messages.append(str(e))
        check("could not start a scan" in str(e), str(e))
        f.set(device=True, connect_hang=True)
        saved = lamp.CALL_S
        lamp.CALL_S = 0.5
        try:
            e = refused(up, link(timeout=1))
        finally:
            lamp.CALL_S = saved
        check("did not accept the connection within 1 s" in str(e), str(e))
        messages.append(str(e))
        f.set(connect_hang=False, connect_error="Call failed: Method call timed out")
        e = refused(up, link())
        messages.append(str(e))
        check("did not accept the connection" in str(e), str(e))
        f.set(connect_error="Call failed: Operation already in progress")
        e = refused(up, link())
        messages.append(str(e))
        check("connecting to the lamp failed: Call failed: Operation" in str(e), str(e))
        f.set(
            connect_error=None, tree=["/", FAKE_DEV, FAKE_DEV + "/service0004/char0007"]
        )
        e = refused(up, link())
        messages.append(str(e))
        check("handle 0x0006" in str(e) and "char0005" in str(e), str(e))
        check(has_call(f.calls(), "Disconnect"), "a failed connect still disconnects")
    check(
        len(set(messages)) == len(messages) == 9,
        f"each failure reads differently: {messages}",
    )
    check(not any("didn't answer" in m for m in messages), "the old catch-all is gone")


def test_close_disconnects_and_never_raises():
    with Fakes("close") as f:
        g = link()
        g.close()
        check(f.calls() == [], "a link that never connected makes no call")
        g = up(link())
        f.mark()
        g.close()
        check(
            has_call(f.calls(), "call", FAKE_DEV, "org.bluez.Bearer.LE1", "Disconnect"),
            f"{f.calls()}",
        )
        check(not g.alive(), "closed")
        f.mark()
        g.close()
        check(f.calls() == [], "a second close does nothing")
        refused(g.write, bytes.fromhex("0264"))
        g = up(link())
        f.set(down=True)
        g.close()  # the Bluetooth service is gone: still returns
        check(not g.alive(), "closed")


def test_the_guard_refuses_a_real_program():
    VIOLATIONS.clear()
    for build in (lamp.BlueZ, lamp.Daemon().factory):
        try:
            build()
        except SystemExit as e:
            check("built the real BlueZ" in str(e), str(e))
        else:
            raise SystemExit("FAIL the guard let a BlueZ be built")
    for run in (
        lambda: lamp.run_tool("/usr/bin/busctl", ["--version"], 1),
        lambda: guarded_spawn(
            type("G", (), {"ctl_program": "/usr/bin/bluetoothctl"})(), "le"
        ),
    ):
        try:
            run()
        except SystemExit as e:
            check("not a fake" in str(e), str(e))
        else:
            raise SystemExit("FAIL the guard let a real program run")
    check(len(VIOLATIONS) == 4, f"each refusal was recorded: {VIOLATIONS}")
    VIOLATIONS.clear()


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
test_a_write_is_a_write_without_response_with_the_exact_arguments()
test_connect_uses_the_le_bearer_and_waits_for_the_services()
test_connect_falls_back_to_device1_when_bearer_is_missing()
test_a_link_bluez_already_holds_is_used()
test_a_scan_runs_only_when_bluez_has_forgotten_the_lamp()
test_the_characteristic_comes_from_the_value_handle()
test_the_adapter_and_address_make_the_object_path()
test_the_address_is_required()
test_alive_asks_bluez_at_most_once_per_interval()
test_a_failed_write_marks_the_link_lost_at_once()
test_each_failure_has_its_own_message()
test_close_disconnects_and_never_raises()
test_the_guard_refuses_a_real_program()
check(not VIOLATIONS, f"a test reached for a real Bluetooth tool: {VIOLATIONS}")
print(
    "ok: iris-lamp packets, looks, state, daemon socket, fallback and the BlueZ transport"
)
