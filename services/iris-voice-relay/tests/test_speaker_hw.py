"""The hardware-speaker reader (iris_speaker.py) against fakes.
Run: python3 -I services/iris-voice-relay/tests/test_speaker_hw.py (from the repo root).

wpctl is a fake that behaves like WirePlumber 0.5: `get-volume` and `inspect` take a numeric
node id or an `@DEFAULT_...@` alias and refuse a node name ("is not a valid number"), and
`status -n` lists the nodes. libasound is a fake object that fills the values the way the real
calls do. Nothing here opens a real mixer, plays a sound or changes a volume. Covers: node names
resolved to ids once and cached, the EMEET with its hardware PCM at 0 (silent), the same card with
the soft-mixer rule (audible) or without it at 100 % (at risk, not silent), a switch that is off,
a minimum that is audible on a card with a real dB range, which element is the card's output,
every way the reader cannot tell (unknown, never a guess), and a hung mixer call that must not pile
up threads."""

import ctypes
import importlib.util
import pathlib
import threading
import time
from unittest import mock

HERE = pathlib.Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location(
    "iris_speaker", HERE.parent / "iris_speaker.py"
)
sp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sp)

NODE = "alsa_output.usb-EMEET_OfficeCore_M0_Plus_EM00-00.analog-stereo"
STATUS = f""" Audio
 ├─ Devices:
 │      47. alsa_card.usb-EMEET_OfficeCore_M0_Plus_EM00-00 [alsa]
 ├─ Sinks:
 │  *   35. {NODE} [vol: 1.00]
 │      74. alsa_output.pci-0000_04_00.1.hdmi-stereo [vol: 1.00]
"""
INSPECT = {
    "35": 'alsa.card = "2"\n  device.id = "47"\n  node.name = "' + NODE + '"\n',
    "74": 'node.name = "alsa_output.pci-0000_04_00.1.hdmi-stereo"\n',
    "47": 'api.alsa.soft-mixer = "true"\n',
}


def check(ok, what):
    if not ok:
        raise SystemExit(f"FAIL {what}")


class FakeWpctl:
    """wpctl 0.5: ids and aliases only. `calls` records every argv."""

    def __init__(self, status=STATUS, inspect=None, volume="Volume: 0.95\n"):
        self.status, self.volume = status, volume
        self.inspect = dict(INSPECT if inspect is None else inspect)
        self.calls = []

    def __call__(self, cmd, timeout):
        self.calls.append(list(cmd))
        verb = cmd[1]
        if verb == "status":
            return 0, self.status
        target = cmd[2]
        valid = target.isdigit() or (target.startswith("@") and target.endswith("@"))
        if not valid:
            return 1, ""  # "'<name>' is not a valid number"
        if verb == "get-volume":
            return 0, self.volume
        if verb == "inspect":
            key = "35" if target.startswith("@") else target
            return (0, self.inspect[key]) if key in self.inspect else (1, "")
        return 1, ""

    def verbs(self, verb):
        return [c for c in self.calls if c[1] == verb]


class Fn:
    def __init__(self, fn):
        self.fn, self.restype, self.argtypes = fn, None, None

    def __call__(self, *args):
        return self.fn(*args)


class FakeLib:
    """libasound with playback elements. `elements` maps a name to its state; the capture-only
    element is skipped like the real mixer's (no playback volume)."""

    def __init__(
        self,
        value=0,
        switch=1,
        db=(0, 39),
        vmax=100,
        has_switch=True,
        elements=None,
    ):
        self.elements = elements or {
            "PCM": {
                "value": value,
                "switch": switch,
                "db": db,
                "vmax": vmax,
                "has_switch": has_switch,
            }
        }
        self.names = list(self.elements) + ["Mic"]
        self.closed = False
        self.opened = 0
        self.calls = []
        for name, fn in (
            ("first_elem", lambda h: 1),
            ("elem_next", self._next),
            ("selem_get_name", lambda e: self.names[e.value - 1].encode()),
        ):
            setattr(self, f"snd_mixer_{name}", Fn(fn))

    def _next(self, elem):
        return elem.value + 1 if elem.value < len(self.names) else None

    def _el(self, elem):
        return self.elements[self.names[elem.value - 1]]

    def snd_mixer_open(self, handle, mode):
        self.opened += 1
        return 0

    def snd_mixer_attach(self, handle, name):
        self.calls.append(("attach", name))
        return 0

    def snd_mixer_selem_register(self, *a):
        return 0

    def snd_mixer_load(self, handle):
        return 0

    def snd_mixer_close(self, handle):
        self.closed = True

    def snd_mixer_selem_has_playback_volume(self, elem):
        return self.names[elem.value - 1] in self.elements

    def snd_mixer_selem_get_playback_volume_range(self, elem, lo, hi):
        lo._obj.value, hi._obj.value = 0, self._el(elem)["vmax"]
        return 0

    def snd_mixer_selem_get_playback_volume(self, elem, ch, out):
        out._obj.value = self._el(elem)["value"]
        return 0

    def snd_mixer_selem_has_playback_switch(self, elem):
        return self._el(elem)["has_switch"]

    def snd_mixer_selem_get_playback_switch(self, elem, ch, out):
        out._obj.value = self._el(elem)["switch"]
        return 0

    def snd_mixer_selem_get_playback_dB_range(self, elem, lo, hi):
        db = self._el(elem)["db"]
        if db is None:
            return -1
        lo._obj.value, hi._obj.value = db
        return 0


def read_with(lib, wpctl=None, **kw):
    """sp.read against a fake libasound and a fake wpctl; the caches start empty."""
    sp.reset()
    wpctl = wpctl or FakeWpctl()
    with (
        mock.patch.object(sp, "run_text", wpctl),
        mock.patch.object(ctypes, "CDLL", return_value=lib),
    ):
        return sp.read(**kw)


def test_a_node_name_is_resolved_to_its_id_and_never_given_to_wpctl():
    # the real wpctl refuses a name; every call must carry the id
    sp.reset()
    w = FakeWpctl()
    with mock.patch.object(sp, "run_text", w):
        check(sp.resolve_target(NODE) == "35", "a node name resolves to its id")
        check(sp.resolve_target("") == "@DEFAULT_AUDIO_SINK@", "empty is the default")
        check(sp.resolve_target("74") == "74", "an id is itself")
        check(
            sp.resolve_target("@DEFAULT_AUDIO_SINK@") == "@DEFAULT_AUDIO_SINK@", "alias"
        )
        check(sp.resolve_target("alsa_output.nope") is None, "an unlisted name is None")
        rc, text, target = sp.get_volume(NODE)
        check((rc, target) == (0, "35") and "0.95" in text, f"{rc} {target}")
    named = [c for c in w.calls if c[1] != "status" and c[2] == NODE]
    check(not named, f"wpctl was given the node name: {named}")


def test_the_id_is_looked_up_once_and_cached():
    sp.reset()
    w = FakeWpctl()
    with mock.patch.object(sp, "run_text", w):
        for _ in range(5):
            sp.get_volume(NODE)
    check(len(w.verbs("status")) == 1, f"status asked {len(w.verbs('status'))} times")
    check(len(w.verbs("get-volume")) == 5, "each volume read still asks wpctl")
    # a miss is not cached: the name appears later
    sp.reset()
    w = FakeWpctl(status=" Audio\n")
    with mock.patch.object(sp, "run_text", w):
        check(sp.resolve_target(NODE) is None, "not listed")
        w.status = STATUS
        check(sp.resolve_target(NODE) == "35", "found once it is listed")


def test_a_refused_id_is_forgotten():
    sp.reset()
    w = FakeWpctl()
    with mock.patch.object(sp, "run_text", w):
        sp.get_volume(NODE)
        w.volume = ""
        orig = w.__call__

        def refuse(cmd, timeout):
            return (1, "") if cmd[1] == "get-volume" else orig(cmd, timeout)

        with mock.patch.object(sp, "run_text", refuse):
            rc, _, _ = sp.get_volume(NODE)
        check(rc == 1, "a stale id fails")
        check(sp.CACHE["nodes"] == {}, "and is dropped so the next call resolves again")


def test_the_card_is_looked_up_once_for_many_reads():
    sp.reset()
    w = FakeWpctl()
    lib = FakeLib(value=40)
    with (
        mock.patch.object(sp, "run_text", w),
        mock.patch.object(ctypes, "CDLL", return_value=lib),
    ):
        for _ in range(4):
            check(sp.read(NODE) is not None, "read")
    check(len(w.verbs("inspect")) == 1, f"inspect {len(w.verbs('inspect'))} times")
    check(len(w.verbs("status")) == 1, "status once")
    check(lib.opened == 4, "the mixer itself is read each time")


def test_a_named_sink_reaches_the_card():
    lib = FakeLib(value=0)
    got = read_with(lib, soft_mixer=True, sink=NODE)
    check(got is not None and got.card == 2, f"a node name must reach its card: {got}")
    check(("attach", b"hw:2") in lib.calls, f"{lib.calls}")


def test_bogus_range_card_with_hardware_at_zero_is_silent():
    # the measured failure: sink 0.95, PipeWire says audible, the hardware PCM is 0
    w = FakeWpctl(inspect={**INSPECT, "47": ""})  # no soft-mixer property
    lib = FakeLib(value=0, db=(0, 39))
    got = read_with(lib, w, soft_mixer=True)
    check(got is not None and got.element == "PCM", f"{got}")
    check(got.bogus_db and got.at_minimum and got.silent, f"should be silent: {got}")
    check(got.soft_mixer is False, "no property means the rule is not applied")
    check(lib.closed, "the mixer handle was not closed")


def test_soft_mixer_card_with_pcm_40_is_audible_and_not_at_risk():
    got = read_with(FakeLib(value=40, db=(0, 39)), soft_mixer=True)
    check(got.bogus_db and got.soft_mixer is True, f"{got}")
    check(not got.silent and not got.at_risk, f"should be audible: {got}")


def test_a_bogus_card_without_the_rule_but_up_is_at_risk_not_silent():
    w = FakeWpctl(inspect={**INSPECT, "47": ""})
    got = read_with(FakeLib(value=100, db=(0, 39)), w, soft_mixer=True)
    check(not got.silent, f"the hardware is up: {got}")
    check(got.at_risk, f"but any volume under 100 % would silence it: {got}")


def test_a_playback_switch_that_is_off_is_silent():
    got = read_with(FakeLib(value=80, switch=0))
    check(got.switch is False and got.silent, f"{got}")


def test_a_minimum_is_silent_only_when_the_minimum_is_silence():
    # card 1 here: PCM 0..255 over -51 dB..0, so 0 is quiet but audible
    real = read_with(FakeLib(value=0, vmax=255, db=(-5100, 0)))
    check(real.at_minimum and not real.silent, f"an audible minimum: {real}")
    # a range that starts at the mute value is silence
    mute = read_with(FakeLib(value=0, vmax=255, db=(sp.DB_MUTE, 0)))
    check(mute.silent, f"a mute minimum: {mute}")
    check(read_with(FakeLib(value=0, db=None)).silent, "an unknown range is silent")
    check(read_with(FakeLib(value=0, db=(0, 39))).silent, "a bogus range is silent")
    # one step above the minimum is never silent
    check(not read_with(FakeLib(value=1, db=(0, 39))).silent, "above the minimum")


def test_a_card_without_a_switch_or_db_range_still_reads():
    got = read_with(FakeLib(value=50, has_switch=False, db=None))
    check(got.switch is None and got.db_min is None, f"{got}")
    check(not got.bogus_db and not got.silent, f"unknown dB is not bogus: {got}")


def test_the_output_element_is_pcm_then_master_then_the_only_one():
    two = {
        "PCM": {"value": 5, "switch": 1, "db": (-6000, 0), "vmax": 10, "has_switch": 1},
        "Master": {"value": 0, "switch": 0, "db": None, "vmax": 10, "has_switch": 1},
    }
    check(read_with(FakeLib(elements=two)).element == "PCM", "PCM before Master")
    del two["PCM"]
    check(read_with(FakeLib(elements=two)).element == "Master", "Master without PCM")
    only = {
        "Speaker": {
            "value": 3,
            "switch": 1,
            "db": (-6000, 0),
            "vmax": 10,
            "has_switch": 1,
        }
    }
    check(read_with(FakeLib(elements=only)).element == "Speaker", "the only element")
    # Speaker and Headphone and no PCM: which one is active is not known, so unknown
    both = {
        "Speaker": {"value": 0, "switch": 0, "db": None, "vmax": 10, "has_switch": 1},
        "Headphone": {
            "value": 5,
            "switch": 1,
            "db": (-6000, 0),
            "vmax": 10,
            "has_switch": 1,
        },
    }
    check(read_with(FakeLib(elements=both)) is None, "an ambiguous card is unknown")


def test_unknown_when_anything_is_missing():
    check(read_with(FakeLib(), FakeWpctl(inspect={})) is None, "a failing inspect")
    check(
        read_with(FakeLib(), FakeWpctl(inspect={"35": 'node.name = "bluez_output"\n'}))
        is None,
        "no card behind the sink",
    )
    check(
        read_with(FakeLib(), FakeWpctl(status=" Audio\n"), sink=NODE) is None,
        "not listed",
    )
    sp.reset()
    with (
        mock.patch.object(sp, "run_text", FakeWpctl()),
        mock.patch.object(ctypes, "CDLL", side_effect=OSError("libasound.so.2")),
    ):
        check(sp.read() is None, "a missing libasound is unknown")
    lib = FakeLib()
    lib.snd_mixer_attach = lambda *a: -2
    check(read_with(lib) is None, "a card that will not attach is unknown")
    check(lib.closed, "the handle is closed even when the attach failed")
    bad_open = FakeLib()
    bad_open.snd_mixer_open = lambda h, m: -1
    check(read_with(bad_open) is None, "a mixer that will not open is unknown")
    raising = FakeLib()

    def boom(h, m):
        raise OSError("boom")

    raising.snd_mixer_open = boom
    check(read_with(raising) is None, "an open that raises is unknown, not raised")
    sp.reset()
    with mock.patch.object(sp, "run_text", lambda c, t: (127, "")):
        check(sp.read() is None, "a missing wpctl is unknown")
    sp.reset()
    with mock.patch.object(sp, "run_text", side_effect=RuntimeError("boom")):
        check(sp.read() is None, "an unexpected error is unknown")


def test_a_hung_mixer_call_is_bounded_and_does_not_pile_up_threads():
    sp.reset()
    release = threading.Event()
    lib = FakeLib()
    lib.snd_mixer_load = lambda h: release.wait(30)
    base = threading.active_count()
    w = FakeWpctl()
    with (
        mock.patch.object(sp, "run_text", w),
        mock.patch.object(ctypes, "CDLL", return_value=lib),
    ):
        start = time.monotonic()
        check(sp.read(timeout=0.3) is None, "a hung mixer is unknown")
        check(time.monotonic() - start < 1.5, "the bound holds")
        # many more checks while it is stuck: no new thread, no new open, and no waiting
        for _ in range(20):
            start = time.monotonic()
            check(sp.read(timeout=0.3) is None, "still unknown")
            check(time.monotonic() - start < 0.2, "a blocked read returns at once")
        check(lib.opened == 1, f"the mixer was opened {lib.opened} times")
        check(threading.active_count() <= base + 1, "one stuck worker at most")
        # even after the block ends, a still-living worker is never joined by a second one
        sp.CACHE["blocked_until"] = 0.0
        check(sp.read(timeout=0.3) is None, "the stuck worker is still there")
        check(lib.opened == 1, "no second thread while the first lives")
        release.set()
        sp.WORKER["thread"].join(2)
        check(sp.read(timeout=0.3) is not None, "a read works again once it has ended")
    sp.reset()


def test_hardware_reads_are_skipped_for_a_while_after_a_timeout():
    sp.reset()
    release = threading.Event()
    lib = FakeLib(value=40)
    lib.snd_mixer_load = lambda h: release.wait(30) and 0
    with (
        mock.patch.object(sp, "run_text", FakeWpctl()),
        mock.patch.object(ctypes, "CDLL", return_value=lib),
    ):
        check(sp.read(timeout=0.2) is None, "the hung read times out")
        release.set()
        sp.WORKER["thread"].join(2)
        lib.snd_mixer_load = lambda h: 0  # the device answers again
        check(sp.read(timeout=0.3) is None, "still skipped: the block has not ended")
        check(lib.opened == 1, "and the mixer was not opened again")
        sp.CACHE["blocked_until"] = 0.0  # the few minutes are over
        check(sp.read(timeout=0.3) is not None, "read again after the block")
    sp.reset()


def test_the_reader_never_calls_a_setter():
    src = (HERE.parent / "iris_speaker.py").read_text()
    used = {w for w in src.replace("(", " ").split() if w.startswith("lib.snd_")}
    bad = [w for w in used if any(x in w for x in ("set_", "_set", "write", "mute"))]
    check(not bad, f"setters used: {bad}")
    wpctl_verbs = {"status", "get-volume", "inspect"}
    check(not any(f'"{v}"' in src for v in ("set-volume", "set-mute")), "wpctl setters")
    check(wpctl_verbs, "read verbs only")


def speaker(**kw):
    base = {
        "card": 2,
        "element": "PCM",
        "value": 40,
        "vmin": 0,
        "vmax": 100,
        "switch": True,
        "db_min": 0,
        "db_max": 39,
        "soft_mixer": True,
    }
    base.update(kw)
    return sp.Speaker(**base)


def diagnose_with(volume_out, hw, rc=0, sink=NODE):
    """sp.diagnose with fake wpctl (names refused) and a fake hardware read."""
    sp.reset()
    w = FakeWpctl(volume=volume_out)
    base = w.__call__

    def run(cmd, timeout):
        return (1, "") if (cmd[1] == "get-volume" and rc) else base(cmd, timeout)

    with (
        mock.patch.object(sp, "run_text", run),
        mock.patch.object(sp, "read", return_value=hw),
    ):
        return sp.diagnose(sink)


def test_diagnose_names_each_problem_with_an_id_and_a_fix():
    d = diagnose_with("Volume: 0.95\n", speaker(value=0, soft_mixer=False))
    check(d.state == "silent" and d.hardware, f"{d}")
    text = sp.describe_problems(d.problems)
    check("minimum" in text and "install.sh speaker" in text, text)
    check("wpctl set-volume 35 1.0" in text, f"the fix names the id: {text}")
    check(NODE not in text, "the node name must not reach a wpctl command")
    d = diagnose_with("Volume: 0.50 [MUTED]\n", speaker())
    check(
        d.state == "silent"
        and "wpctl set-mute 35 0" in sp.describe_problems(d.problems),
        f"{d}",
    )
    d = diagnose_with("Volume: 0.02\n", speaker())
    check(d.state == "silent" and "2 %" in sp.describe_problems(d.problems), f"{d}")
    d = diagnose_with("Volume: 0.80\n", speaker(switch=False))
    check(
        d.state == "silent" and "switch is off" in sp.describe_problems(d.problems),
        f"{d}",
    )
    check(
        "alsamixer" not in sp.describe_problems(d.problems),
        "alsa-utils is not installed",
    )


def test_diagnose_risk_is_not_silent():
    d = diagnose_with("Volume: 1.00\n", speaker(value=100, soft_mixer=False))
    check(d.state == "risk", f"audible now but at risk: {d}")
    check("no soft-mixer rule" in sp.describe_problems(d.problems), f"{d}")
    # a rule property that could not be read warns of nothing
    d = diagnose_with("Volume: 1.00\n", speaker(value=100, soft_mixer=None))
    check(d.state == "ok", f"an unreadable property is not a warning: {d}")


def test_diagnose_ok_and_unknown():
    check(diagnose_with("Volume: 0.80\n", speaker()).state == "ok", "audible")
    real = speaker(db_min=-6000, db_max=0, soft_mixer=False)
    check(
        diagnose_with("Volume: 0.80\n", real).state == "ok",
        "a real range needs no rule",
    )
    audible_min = speaker(value=0, vmax=255, db_min=-5100, db_max=0, soft_mixer=False)
    check(
        diagnose_with("Volume: 0.80\n", audible_min).state == "ok", "an audible minimum"
    )
    check(diagnose_with("", None, rc=1).state == "unknown", "nothing readable")
    check(diagnose_with("", speaker(value=0), rc=1).state == "silent", "hardware alone")
    d = diagnose_with("Volume: 0.80\n", None)
    check(
        d.state == "ok" and not d.hardware,
        "wpctl alone is ok, and says the card was not read",
    )
    check(
        diagnose_with("Volume: 0.80\n", speaker(), sink="alsa_output.nope").state
        == "ok",
        "an unlisted name still reads the hardware (wpctl is unknown)",
    )


def test_the_shared_helpers():
    check(sp.parse_volume("Volume: 0.40 [MUTED]") == (0.4, True), "muted")
    check(sp.parse_volume("garbage") == (None, None), "unreadable")
    check(sp.is_quiet(0.04, False) and sp.is_quiet(0.9, True), "quiet")
    check(not sp.is_quiet(0.05, False) and not sp.is_quiet(None, None), "not quiet")
    check(sp.source_id(STATUS, NODE) == "35", "the id of a node")
    check(sp.source_id(STATUS, "alsa_output.pci") is None, "an exact name only")


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
    print("ok speaker hw")
