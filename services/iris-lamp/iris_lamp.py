#!/usr/bin/env python3
"""iris-lamp: voice and shell control of the desk RGB floor lamp over Bluetooth LE.

Usage: iris-lamp <command> [args]       (iris-lamp help prints this list)

  on | off | toggle
  preset NAME            a look from PRESETS ("warm" is the default; "default" is an alias)
  brightness N|up|down   0 to 100; up and down move by 20
  color R G B | NAME     a raw colour (0 to 255 each) or a look by name
  party [NAME|off]       a firmware mode from PARTY_MODES; "off" returns to the last look
  music [SENSITIVITY]    the lamp's own microphone drives it (0 to 100, default 90)
  status | list          the last commanded state (the lamp cannot report), the names
  daemon                 hold the connection and serve the unix socket (the systemd unit)

The lamp is a DoHome "VC-BLELIGHT" controller (the "Raingel" app protocol): service 0xAE30,
write characteristic AE01 (handle 0x0006, write WITHOUT response). No framing, no checksum,
no answer, one BLE connection at a time. Connecting takes up to about 25 s, so the daemon
keeps one connection open and the CLI hands it a command and returns at once; when no daemon
runs, the CLI connects by itself, writes, waits and disconnects.

Packets (github.com/agustinprod/vclights `vclight/protocol.py` and `docs/protocol.md`, MIT;
github.com/justinnas/raingel-py `controller.py`; github.com/Seventh-Void/raingel-led-hass):

  01 01 / 01 00                       power on / off
  02 BB                               brightness, 0 to 100 (0xFF turned this lamp pink)
  03 RR GG BB 00 00 00                static colour; it also cancels a running mode
  07 MM SS BB CC P0 P1 P2 P3          firmware mode MM at speed SS (0 to 100) and brightness BB
                                      (0 to 100); CC colours from the 8 colour palette
                                      (0 red, 1 green, 2 blue, 3 yellow, 4 cyan, 5 violet,
                                      6 orange, 7 white), two indices per byte, a nibble each;
                                      a palette of one colour is ignored, so repeat the index
  04 EE SS                            the lamp's microphone: effect EE 0 to 3, sensitivity SS
                                      0 to 100 (raingel-py `device_mic`; vclights names the
                                      two bytes the other way round and was not followed)

The protocol lists 18 firmware modes for addressable strips (1 fade, 2 jump, 3 breathe,
4 flash, 5 meteor ... 11 rainbow ... 18 alternate) and only the first four for a plain RGB
controller. This lamp is RGB5050 and its device group is not read, so PARTY_MODES uses ids
1 to 4 only, which both families share. The speed byte is assumed to run slow to fast.

Never sent: opcodes F0, FE and FF (a factory reset on this chip family). `check_packet`
refuses every opcode not listed in OPCODES, so a table typo cannot send one.

Environment: IRIS_LAMP_MAC (required, no default: the lamp's Bluetooth address, for example
AA:BB:CC:00:00:01, address type public; a command that has to reach the lamp stops with
"IRIS_LAMP_MAC is not set" and exit status 2 before any Bluetooth tool starts),
IRIS_LAMP_HANDLE (default 0x0006), IRIS_LAMP_SOCKET (default $XDG_RUNTIME_DIR/iris-lamp.sock),
IRIS_LAMP_STATE (default ~/.local/share/iris/lamp-state.json), IRIS_LAMP_GATTTOOL and
IRIS_LAMP_SCRIPT (the two programs, default gatttool and script).

Exit status: 0 done, 1 the lamp did not answer, 2 a bad command or a missing setting.
"""

import json
import os
import pathlib
import re
import select
import shlex
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time

HANDLE = "0x0006"
# "brighter" and "dimmer" move the brightness by this much.
STEP = 20
# gatttool prints "Connection successful" within about 25 s; give up after this.
CONNECT_S = 45
# A write has no response: closing straight after it loses it.
SETTLE_S = 1.0
# How long gatttool gets to leave after "disconnect" and "exit", then after TERM, then
# after KILL (each wait is bounded, so close() always returns).
EXIT_S = 2.0
TERM_S = 3.0
KILL_S = 3.0
# Between two writes of one command.
GAP_S = 0.05
# Waits between reconnect attempts; the last one repeats.
BACKOFF_S = (2, 4, 8, 15, 30, 60)
# Failed connects in a row before the daemon answers "not connected" at once.
DOWN_AFTER = 2
# Commands held while the connection is being made, and how old one may get.
QUEUE_MAX = 16
QUEUE_AGE_S = 90
# How long the CLI waits for the daemon to answer.
CLIENT_S = 10
OPCODES = {0x01, 0x02, 0x03, 0x04, 0x07}
DANGEROUS = {0xF0, 0xFE, 0xFF}
ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\r")
LOST = re.compile(r"connect error|Disconnected|Command Failed")
UP = "Connection successful"

# ---- the looks -------------------------------------------------------------------------
# name: (brightness 0 to 100, (R, G, B)). One row each, so a look can be tuned by eye: edit
# the row, install again. "warm" was tuned by eye and is exact: brightness 100, then
# 03 ff 7e 1e 00 00 00. An RGB5050 mixes unevenly at intermediate values, so the other
# colours are first guesses, not measurements.
PRESETS = {
    "warm": (100, (255, 126, 30)),
    "cozy": (30, (255, 126, 30)),
    "night": (8, (255, 70, 0)),
    "candle": (60, (255, 90, 8)),
    "white": (100, (255, 200, 140)),
    "daylight": (100, (200, 220, 255)),
    "reading": (100, (255, 235, 200)),
    "sunset": (70, (255, 60, 20)),
    "ocean": (80, (0, 120, 255)),
    "forest": (70, (20, 200, 40)),
    "rose": (80, (255, 40, 90)),
    "lavender": (80, (150, 90, 255)),
    "red": (100, (255, 0, 0)),
    "green": (100, (0, 255, 0)),
    "blue": (100, (0, 0, 255)),
    "purple": (100, (160, 0, 255)),
    "pink": (100, (255, 60, 140)),
    "orange": (100, (255, 120, 0)),
    "yellow": (100, (255, 255, 0)),
    "cyan": (100, (0, 255, 255)),
}
ALIASES = {
    "default": "warm",
    "dim": "cozy",
    "cosy": "cozy",
    "neutral": "white",
    "cool": "daylight",
    "focus": "reading",
}
DEFAULT = "warm"

# ---- the party modes -------------------------------------------------------------------
# name: (firmware mode id, speed 0 to 100, palette indices). Brightness is always 100.
# Mode ids: 1 fade (cross-fade), 2 jump (hard cut), 3 breathe, 4 flash.
# The spectrum is red, orange, yellow, green, cyan, blue, violet.
SPECTRUM = (0, 6, 3, 1, 4, 2, 5)
PARTY_BRIGHTNESS = 100
PARTY_MODES = {
    "party": (2, 80, SPECTRUM),
    "disco": (4, 95, (0, 2, 5, 4)),
    "chill": (1, 15, (2, 4, 5)),
    "rainbow": (1, 40, SPECTRUM),
    "breathe": (3, 30, (6, 6)),
}
# The lamp's microphone: effect 0 classic, 1 soft, 2 dynamic, 3 disco.
MUSIC_EFFECT = 0
MUSIC_SENSITIVITY = 90  # 50 reacted too little on the real lamp (2026-11-26)
MUSIC_MODE = "music"
STOP_WORDS = {"off", "stop", "end", "over"}


class LampError(Exception):
    """A bad command or a lamp that did not answer; the text is for the person."""

    def __init__(self, text, code=2):
        super().__init__(text)
        self.code = code


def lamp_mac():
    """The lamp's address from IRIS_LAMP_MAC; LampError when it is unset or empty."""
    mac = (os.environ.get("IRIS_LAMP_MAC") or "").strip()
    if not mac:
        raise LampError("IRIS_LAMP_MAC is not set (the lamp's Bluetooth address)")
    return mac


def log(text):
    """One line to stderr (the journal, under systemd)."""
    print(f"iris-lamp: {text}", file=sys.stderr, flush=True)


# ---- packets ---------------------------------------------------------------------------


def clamp(value, low, high):
    return max(low, min(high, int(value)))


def check_packet(packet):
    """The packet, or LampError when its opcode is not one this program may send."""
    if not packet or packet[0] in DANGEROUS or packet[0] not in OPCODES:
        raise LampError(f"refusing to send opcode {packet[:1].hex() or '(none)'}", 1)
    return packet


def pkt_power(on):
    return check_packet(bytes([0x01, 1 if on else 0]))


def pkt_brightness(level):
    return check_packet(bytes([0x02, clamp(level, 0, 100)]))


def pkt_color(r, g, b):
    rgb = [clamp(v, 0, 255) for v in (r, g, b)]
    return check_packet(bytes([0x03, *rgb, 0, 0, 0]))


def pkt_palette(indices):
    """The count, then the indices two to a byte, padded to four bytes (vclights
    `palette()`); a single colour is repeated by the caller."""
    nib = list(indices) + [0] * (8 - len(indices))
    packed = [(nib[i] << 4) | nib[i + 1] for i in range(0, 8, 2)]
    return bytes([len(indices)] + packed)


def pkt_mode(mode_id, speed, brightness, indices):
    head = [0x07, mode_id & 0x1F, clamp(speed, 0, 100), clamp(brightness, 0, 100)]
    return check_packet(bytes(head) + pkt_palette(indices))


def pkt_mic(effect, sensitivity):
    return check_packet(bytes([0x04, clamp(effect, 0, 3), clamp(sensitivity, 0, 100)]))


# ---- state -----------------------------------------------------------------------------


def state_path():
    default = "~/.local/share/iris/lamp-state.json"
    return pathlib.Path(os.environ.get("IRIS_LAMP_STATE") or default).expanduser()


def fresh_state():
    level, color = PRESETS[DEFAULT]
    return {
        "power": False,
        "mode": None,
        "brightness": level,
        "color": list(color),
        "preset": DEFAULT,
        "updated": None,
    }


def read_state(path=None):
    """The last commanded state; the default one when the file is missing or unreadable."""
    state = fresh_state()
    try:
        saved = json.loads((path or state_path()).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return state
    except (OSError, ValueError) as e:
        log(f"state not read ({type(e).__name__}), starting from the default")
        return state
    if isinstance(saved, dict):
        state.update({k: saved[k] for k in state if k in saved})
    return state


def write_state(state, path=None):
    """Write the state atomically, readable by this user only."""
    path = path or state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    state = dict(state, updated=time.strftime("%Y-%m-%dT%H:%M:%S%z"))
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".lamp-state-")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)
        f.write("\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


# ---- planning a command ----------------------------------------------------------------


class Plan:
    """What a command does: the packets to send, the new state, the line to print.
    `packets` is empty for a command that only reads."""

    def __init__(self, packets, state, message):
        self.packets = packets
        self.state = state
        self.message = message


def look_name(word):
    """The canonical preset name for `word` (an alias is resolved), or None."""
    word = word.lower().strip()
    word = ALIASES.get(word, word)
    return word if word in PRESETS else None


def static_packets(level, color):
    """Power on, brightness, then the colour (which also cancels a running mode)."""
    return [pkt_power(True), pkt_brightness(level), pkt_color(*color)]


def plan_look(state, name):
    level, color = PRESETS[name]
    new = dict(state, power=True, mode=None, brightness=level, color=list(color))
    new["preset"] = name
    return Plan(static_packets(level, color), new, name)


def plan_on(state):
    """On restores the last static look; after a party (or on the first run) it is warm."""
    if state["mode"] or not state["brightness"]:
        return plan_look(state, DEFAULT)
    packets = static_packets(state["brightness"], state["color"])
    return Plan(packets, dict(state, power=True), state["preset"] or "on")


def plan_off(state):
    return Plan([pkt_power(False)], dict(state, power=False), "off")


def parse_level(state, word):
    """The brightness a word asks for: a number, "up" or "down"."""
    word = word.lower().rstrip("%")
    if word in ("up", "down"):
        return clamp(state["brightness"] + (STEP if word == "up" else -STEP), 0, 100)
    if word.lstrip("-").isdigit():
        return clamp(int(word), 0, 100)
    raise LampError(f"brightness wants 0 to 100, up or down, not {word!r}")


def plan_brightness(state, args):
    if len(args) != 1:
        raise LampError("usage: iris-lamp brightness N|up|down")
    level = parse_level(state, args[0])
    new = dict(state, power=True, brightness=level)
    return Plan([pkt_power(True), pkt_brightness(level)], new, f"brightness {level}")


def plan_color(state, args):
    if len(args) == 1:
        name = look_name(args[0])
        if name is None:
            raise LampError(
                f"unknown colour {args[0]!r}; iris-lamp list shows the names"
            )
        return plan_look(state, name)
    if len(args) != 3 or not all(a.isdigit() for a in args):
        raise LampError("usage: iris-lamp color R G B | NAME  (0 to 255 each)")
    r, g, b = (clamp(int(a), 0, 255) for a in args)
    new = dict(state, power=True, mode=None, color=[r, g, b], preset=None)
    return Plan([pkt_power(True), pkt_color(r, g, b)], new, f"color {r} {g} {b}")


def plan_party(state, args):
    word = args[0].lower() if args else "party"
    if word in STOP_WORDS:
        return plan_party_off(state)
    if word not in PARTY_MODES or len(args) > 1:
        raise LampError(
            f"unknown party mode {' '.join(args)!r}; iris-lamp list shows them"
        )
    mode_id, speed, colors = PARTY_MODES[word]
    packet = pkt_mode(mode_id, speed, PARTY_BRIGHTNESS, colors)
    new = dict(state, power=True, mode=word)
    return Plan([pkt_power(True), packet], new, f"{word} mode")


def plan_party_off(state):
    """Back to the last static look: a party never touches it, so it is still in the state
    (warm on the first run). The colour command also cancels the mode."""
    if not state["mode"]:
        return Plan([], state, "no party is running")
    packets = static_packets(state["brightness"], state["color"])
    return Plan(packets, dict(state, power=True, mode=None), "party off")


def plan_music(state, args):
    if args and args[0].lower() in STOP_WORDS:
        return plan_party_off(state)
    if len(args) > 1 or (args and not args[0].isdigit()):
        raise LampError("usage: iris-lamp music [SENSITIVITY 0 to 100]")
    sens = clamp(int(args[0]), 0, 100) if args else MUSIC_SENSITIVITY
    new = dict(state, power=True, mode=MUSIC_MODE)
    packets = [pkt_power(True), pkt_mic(MUSIC_EFFECT, sens)]
    return Plan(packets, new, f"music, sensitivity {sens}")


def plan_preset(state, args):
    if len(args) != 1 or look_name(args[0]) is None:
        raise LampError(
            f"unknown preset {' '.join(args)!r}; iris-lamp list shows the names"
        )
    return plan_look(state, look_name(args[0]))


def describe(state):
    power = "on" if state["power"] else "off"
    shown = state["mode"] or state["preset"] or f"color {state['color']}"
    return f"{power}, {shown}, brightness {state['brightness']} (last command, not read back)"


def list_text():
    looks = []
    for name, (level, (r, g, b)) in PRESETS.items():
        also = ", ".join(a for a, t in ALIASES.items() if t == name)
        looks.append(
            f"  {name:9} {level:3}%  {r:3} {g:3} {b:3}"
            + (f"  ({also})" if also else "")
        )
    modes = [f"  {n:9} mode {m} speed {s}" for n, (m, s, _) in PARTY_MODES.items()]
    return "\n".join(
        ["looks:", *looks, "party modes:", *modes, "  music (the lamp's microphone)"]
    )


USAGE = __doc__.split("\n\nThe lamp is")[0]


def no_args(args, name):
    if args:
        raise LampError(f"{name} takes no arguments")


def cmd_on(state, args):
    no_args(args, "on")
    return plan_on(state)


def cmd_off(state, args):
    no_args(args, "off")
    return plan_off(state)


def cmd_toggle(state, args):
    no_args(args, "toggle")
    return plan_off(state) if state["power"] else plan_on(state)


def cmd_default(state, args):
    no_args(args, "default")
    return plan_look(state, DEFAULT)


def cmd_list(state, args):
    return Plan([], state, list_text())


def cmd_status(state, args):
    return Plan([], state, describe(state))


COMMANDS = {
    "on": cmd_on,
    "off": cmd_off,
    "toggle": cmd_toggle,
    "default": cmd_default,
    "preset": plan_preset,
    "brightness": plan_brightness,
    "color": plan_color,
    "colour": plan_color,
    "party": plan_party,
    "music": plan_music,
    "list": cmd_list,
    "status": cmd_status,
}


def plan(argv, state):
    """The Plan for a command line, or LampError. Pure: nothing is sent or written."""
    if not argv:
        raise LampError(USAGE)
    handler = COMMANDS.get(argv[0].lower())
    if handler is None:
        raise LampError(f"unknown command {argv[0]!r}\n{USAGE}")
    return handler(state, argv[1:])


# ---- the transport: gatttool in a pty --------------------------------------------------


class Gatt:
    """One gatttool session: `script` gives it the pty its interactive mode needs.
    connect() waits for the words "Connection successful" (a fixed sleep fails: it takes
    up to about 25 s); write() sends `char-write-cmd`; close() disconnects."""

    def __init__(self, mac=None, handle=None, timeout=CONNECT_S):
        self.mac = mac or lamp_mac()
        self.handle = handle or os.environ.get("IRIS_LAMP_HANDLE") or HANDLE
        self.timeout = timeout
        self.proc = None
        self.buf = ""
        self.lost = threading.Event()
        self.up = threading.Event()

    def command(self):
        tool = os.environ.get("IRIS_LAMP_GATTTOOL") or "gatttool"
        inner = f"{shlex.quote(tool)} -t public -b {shlex.quote(self.mac)} -I"
        script = os.environ.get("IRIS_LAMP_SCRIPT") or "script"
        return [script, "-qfc", inner, "/dev/null"]

    def start(self):
        self.proc = subprocess.Popen(
            self.command(),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        threading.Thread(target=self.read_loop, daemon=True).start()

    def read_loop(self):
        """Watch the output until the process ends or the link is lost."""
        fd = self.proc.stdout.fileno()
        while not self.lost.is_set() and self.pump(fd):
            continue
        self.lost.set()

    def pump(self, fd):
        """Read one chunk; False when the process is gone."""
        ready, _, _ = select.select([fd], [], [], 1.0)
        if not ready:
            return self.proc.poll() is None
        try:
            chunk = os.read(fd, 4096)
        except OSError as e:
            log(f"gatttool output closed ({type(e).__name__})")
            return False
        self.feed(chunk.decode("utf-8", "replace"))
        return bool(chunk)

    def feed(self, text):
        """Set `up` on "Connection successful", `lost` when the link drops."""
        self.buf = (self.buf + ANSI.sub("", text))[-2000:]
        if UP in self.buf:
            self.up.set()
            self.buf = ""
        if LOST.search(self.buf):
            self.lost.set()

    def send_line(self, line):
        try:
            self.proc.stdin.write((line + "\n").encode())
            self.proc.stdin.flush()
        except (OSError, ValueError) as e:
            self.lost.set()
            raise LampError("the lamp connection is gone", 1) from e

    def connect(self):
        """Start gatttool and connect; LampError when it does not succeed in time."""
        self.start()
        self.send_line("connect")
        deadline = time.monotonic() + self.timeout
        while not self.up.is_set():
            if self.lost.is_set() or time.monotonic() > deadline:
                self.close()
                raise LampError("The lamp didn't answer", 1)
            time.sleep(0.1)

    def write(self, packet):
        if self.lost.is_set():
            raise LampError("the lamp connection is gone", 1)
        self.send_line(f"char-write-cmd {self.handle} {check_packet(packet).hex()}")

    def alive(self):
        return self.up.is_set() and not self.lost.is_set()

    def close(self):
        """Disconnect and stop gatttool (the whole session, `script` included)."""
        self.lost.set()
        if self.proc is None:
            return
        try:
            self.proc.stdin.write(b"disconnect\nexit\n")
            self.proc.stdin.flush()
        except (OSError, ValueError) as e:
            log(f"disconnect not sent ({type(e).__name__})")
        self.stop_session()

    def stop_session(self):
        """Give gatttool a moment to leave after "exit", then stop what is left."""
        try:
            self.proc.wait(timeout=EXIT_S)
            return
        except subprocess.TimeoutExpired:
            log("gatttool did not leave on exit, stopping it")
        for sig, grace in ((signal.SIGTERM, TERM_S), (signal.SIGKILL, KILL_S)):
            try:
                os.killpg(self.proc.pid, sig)
                self.proc.wait(timeout=grace)
                return
            except ProcessLookupError:
                self.proc.poll()  # the group is already gone; reap the leader
                return
            except (OSError, subprocess.TimeoutExpired) as e:
                log(f"gatttool did not stop on {sig.name} ({type(e).__name__})")
        log("gatttool is still running after KILL")


def send_direct(packets, transport_factory=None):
    """Connect, write the packets, wait for the last one to leave, disconnect."""
    link = (transport_factory or Gatt)()
    link.connect()  # nosafe: SAFE401
    try:
        for packet in packets:
            link.write(packet)
            time.sleep(GAP_S)
        time.sleep(SETTLE_S)
    finally:
        link.close()


# ---- the daemon ------------------------------------------------------------------------


def socket_path():
    default = pathlib.Path(
        os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    )
    return pathlib.Path(
        os.environ.get("IRIS_LAMP_SOCKET") or default / "iris-lamp.sock"
    )


class Daemon:
    """Holds one connection to the lamp and applies the commands the socket delivers.
    A command that arrives while the connection is being made waits (at most QUEUE_MAX of
    them, none older than QUEUE_AGE_S); after DOWN_AFTER failed connects in a row a command
    is refused at once, so a caller learns the lamp is out of reach."""

    def __init__(self, transport_factory=None, state_file=None):
        self.factory = transport_factory or Gatt
        self.state_file = state_file
        self.link = None
        self.failures = 0
        self.queue = []
        self.lock = threading.RLock()  # nosafe: SAFE401
        self.stop = threading.Event()

    def state(self):
        return read_state(self.state_file)

    def handle(self, argv):
        """Run one command line; returns (ok, text). Never raises."""
        try:
            with self.lock:
                return True, self.apply(argv)
        except LampError as e:
            return False, str(e)

    def apply(self, argv):
        result = plan(argv, self.state())
        if argv[0].lower() == "status":
            return f"{result.message}\nlamp link: {self.link_text()}"
        if not result.packets:
            return result.message
        if self.failures >= DOWN_AFTER and not self.connected():
            raise LampError("The lamp didn't answer", 1)
        write_state(result.state, self.state_file)
        self.deliver(result.packets)
        return result.message

    def link_text(self):
        if self.connected():
            return "connected"
        return "down" if self.failures >= DOWN_AFTER else "connecting"

    def connected(self):
        return self.link is not None and self.link.alive()

    def deliver(self, packets):
        """Write now when connected, else hold the packets for the next connection."""
        if self.connected() and self.try_write(packets):
            return
        self.queue.append((time.monotonic(), packets))
        del self.queue[:-QUEUE_MAX]

    def try_write(self, packets):
        """Write them all; False when the link dropped (the caller holds them)."""
        try:
            for packet in packets:
                self.link.write(packet)
        except LampError as e:
            log(f"write failed, holding the command: {e}")
            return False
        return True

    def adopt(self, link):
        """Use the new connection and send what was held, before any later command."""
        with self.lock:
            self.link = link
            held, self.queue = self.queue, []
            fresh = [p for t, p in held if time.monotonic() - t <= QUEUE_AGE_S]
            for packets in fresh:
                self.try_write(packets)

    def try_connect(self, step):
        """One connection attempt; the link, or None after the backoff wait."""
        link = self.factory()
        try:
            link.connect()  # nosafe: SAFE401
        except LampError as e:
            self.failures += 1
            log(f"connect failed ({self.failures} in a row): {e}")
            self.stop.wait(BACKOFF_S[min(step, len(BACKOFF_S) - 1)])
            return None
        return link

    def keep_connected(self):
        """The connection loop: connect, serve until it drops, wait, repeat."""
        step = 0
        while not self.stop.is_set():
            link = self.try_connect(step)
            step += 1
            if link is None:
                continue
            log("connected")
            self.failures, step = 0, 0
            self.adopt(link)
            self.hold(link)

    def hold(self, link):
        """Stay while the link is up; then close it, forget it and wait a moment."""
        while link.alive() and not self.stop.is_set():
            self.stop.wait(0.5)
        link.close()
        self.link = None
        log("connection dropped")
        self.stop.wait(BACKOFF_S[0])

    def serve_client(self, conn):
        """One request line in, one reply line out."""
        try:
            conn.settimeout(CLIENT_S)
            argv = json.loads(conn.makefile("rb").readline(65536).decode("utf-8"))[
                "argv"
            ]
            if not isinstance(argv, list) or not all(isinstance(a, str) for a in argv):
                raise ValueError("argv")
            ok, text = self.handle(argv)
        except (OSError, ValueError, KeyError, TypeError) as e:
            log(f"bad request ({type(e).__name__})")
            ok, text = False, "bad request"
        try:
            conn.sendall((json.dumps({"ok": ok, "text": text}) + "\n").encode())
        except OSError as e:
            log(f"client went away ({type(e).__name__})")
        finally:
            conn.close()

    def bind(self, path):
        """The listening socket at `path`, mode 0600; LampError when a daemon has it.
        The socket is made under a temporary name in the same directory and renamed to
        `path` once it listens, so `path` never names a socket that refuses a client
        (a file that exists is a daemon that accepts). The rename also replaces a stale
        file left by a daemon that died."""
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and client_call(["status"], path, probe=True) is not None:
            raise LampError("another iris-lamp daemon is running", 1)
        temp = path.with_name(f".{os.getpid()}.sock")
        temp.unlink(missing_ok=True)
        old = os.umask(0o177)
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)  # nosafe: SAFE401
        try:
            srv.bind(str(temp))
        except BaseException:
            srv.close()
            raise
        finally:
            os.umask(old)
        try:
            os.chmod(temp, 0o600)
            srv.listen(8)
            srv.settimeout(1.0)
            os.rename(temp, path)
        except BaseException:
            srv.close()
            temp.unlink(missing_ok=True)
            raise
        return srv

    def listen(self, path):
        """Serve clients on the socket until stopped."""
        with self.bind(path) as srv:
            while not self.stop.is_set():
                self.accept(srv)
        path.unlink(missing_ok=True)

    def accept(self, srv):
        try:
            conn, _ = srv.accept()
        except TimeoutError:
            return
        threading.Thread(target=self.serve_client, args=(conn,), daemon=True).start()


def client_call(argv, path=None, probe=False):
    """Send a command line to the daemon: (ok, text), or None when none is listening."""
    path = path or socket_path()
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.settimeout(2 if probe else CLIENT_S)
            conn.connect(str(path))  # nosafe: SAFE401
            conn.sendall((json.dumps({"argv": argv}) + "\n").encode())
            reply = json.loads(conn.makefile("rb").readline(65536).decode("utf-8"))
        return bool(reply["ok"]), str(reply["text"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def run_daemon():
    lamp_mac()  # fail at start-up, not on the first connect, when the address is missing
    daemon = Daemon()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: daemon.stop.set())
    threading.Thread(target=daemon.keep_connected, daemon=True).start()
    try:
        daemon.listen(socket_path())
    finally:
        daemon.stop.set()
        if daemon.link:
            daemon.link.close()
    return 0


# ---- the command line ------------------------------------------------------------------


def run_direct(argv, transport_factory=None, state_file=None):
    """The command without a daemon: plan, connect, write, disconnect, save the state."""
    result = plan(argv, read_state(state_file))
    if result.packets:
        send_direct(result.packets, transport_factory)
        write_state(result.state, state_file)
    return result.message


def run(argv):
    """Run a command line; returns (exit status, text to print)."""
    if not argv or argv[0] in ("-h", "--help", "help"):
        return 0, USAGE
    if argv[0] == "daemon":
        try:
            return run_daemon(), ""
        except LampError as e:
            return e.code, str(e)
    reply = None if argv[0] == "list" else client_call(argv)
    if reply is not None:
        return (0 if reply[0] else 1), reply[1]
    try:
        text = run_direct(argv)
    except LampError as e:
        return e.code, str(e)
    if argv[0] == "status":
        text += (
            "\nlamp link: no daemon running (a command connects by itself, about 25 s)"
        )
    return 0, text


def main():
    status, text = run(sys.argv[1:])
    if text:
        print(text, file=sys.stderr if status else sys.stdout)
    return status


if __name__ == "__main__":
    sys.exit(main())
