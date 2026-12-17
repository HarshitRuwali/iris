"""Read the hardware volume behind a PipeWire sink, to tell a speaker that is really silent from
one that PipeWire calls audible.

Some USB speakerphones (the EMEET OfficeCore M0 Plus) report a bogus dB range (0 to 0.39 dB)
on their `PCM Playback Volume`, so PipeWire maps any sink volume below 100 % onto a hardware
PCM of 0: total silence while `wpctl get-volume` says `Volume: 0.95` and not muted. The cure
is `api.alsa.soft-mixer = true` on the card (the WirePlumber rule `51-emeet-soft-volume.conf`,
installed by `install.sh speaker`), which leaves the hardware PCM alone. This module is the one
reader of that state, shared by the relay (iris_voice_relay.speaker_silent), iris-deploy-check
and iris-notify, installed beside each.

`wpctl` (WirePlumber 0.5) takes a numeric node id or `@DEFAULT_AUDIO_SINK@`, never a node name,
while IRIS_SINK is a node name: `resolve_target` turns a name into its id once from
`wpctl status -n` (cached) and every call here uses the id.

`read(sink)` finds the sink's ALSA card with `wpctl inspect` (cached), opens its mixer through
libasound with ctypes (no alsa-utils, no extra package) and returns a `Speaker`, or None
("unknown") when anything is missing: no wpctl, no libasound, a sink that is not an ALSA one,
a card without a playback volume, a slow answer. It never changes anything (no set call, no
sound) and never raises. One worker thread reads the mixer: while it is stuck on a hung device no
second one is started and hardware reads are skipped for BLOCK_S. Standard library only.
"""

import ctypes
import dataclasses
import re
import subprocess
import threading
import time
from dataclasses import dataclass

# Playback elements that stand for the card's output; any other element is only used when it is
# the card's only playback volume (which one is active is not knowable here, so more than one
# other element is unknown, never a guess).
ELEMENT_ORDER = ("PCM", "Master")
BOGUS_DB_SPAN = 100  # a dB span under 1 dB (units of 1/100 dB) is bogus
DB_MUTE = -9999999  # SND_CTL_TLV_DB_GAIN_MUTE: a minimum at or under this is silence
DEFAULT_TIMEOUT_S = 1.0  # the whole read, wpctl and the mixer together
CACHE_TTL_S = 300  # how long a node id, a card number and its device id are reused
BLOCK_S = 300  # hardware reads are skipped this long after a mixer call hung
DEFAULT_SINK = "@DEFAULT_AUDIO_SINK@"
PROPERTY = re.compile(r'^\s*\*?\s*([\w.-]+) = "(.*)"\s*$', re.MULTILINE)


@dataclass(frozen=True)
class Speaker:
    """The playback element of a sink's card. `switch` is None when the element has none,
    the dB values (1/100 dB) are None when the card gives no range, and `soft_mixer` is None
    when it was not asked for or could not be read."""

    card: int
    element: str
    value: int
    vmin: int
    vmax: int
    switch: bool | None
    db_min: int | None
    db_max: int | None
    soft_mixer: bool | None = None

    @property
    def bogus_db(self):
        """True when the card reports a dB span under 1 dB: PipeWire's mapping onto it
        silences the hardware at any sink volume below 100 %."""
        if self.db_min is None or self.db_max is None:
            return False
        return self.db_max - self.db_min < BOGUS_DB_SPAN

    @property
    def at_minimum(self):
        return self.vmax > self.vmin and self.value <= self.vmin

    @property
    def silent_at_minimum(self):
        """True when the volume is at its minimum and that minimum is no sound: the dB range
        is unknown or bogus (nothing says the minimum is audible), or it starts at the mute
        value. A card whose minimum is a real, audible level (PCM 0 at -51 dB) is not."""
        if not self.at_minimum:
            return False
        return self.db_min is None or self.bogus_db or self.db_min <= DB_MUTE

    @property
    def silent(self):
        """True when the hardware makes no sound: its playback switch is off, or its volume
        is at a minimum that is silence."""
        return self.switch is False or self.silent_at_minimum

    @property
    def at_risk(self):
        """True when the hardware is up now but any sink volume under 100 % would silence it:
        a bogus dB range and the device was read without `api.alsa.soft-mixer`."""
        return self.bogus_db and self.soft_mixer is False

    def describe(self):
        """A short text for a warning: `PCM 0/100 (card 2, switch on)`."""
        switch = {True: "on", False: "off", None: "none"}[self.switch]
        return f"{self.element} {self.value}/{self.vmax} (card {self.card}, switch {switch})"


# ---- running wpctl, finding the node and the card --------------------------------------

CACHE = {"nodes": {}, "cards": {}, "blocked_until": 0.0}
LOCK = threading.Lock()  # nosafe: SAFE401
WORKER = {"thread": None}


def reset():
    """Forget every cached id and the hung-mixer block (for tests)."""
    with LOCK:
        CACHE["nodes"].clear()
        CACHE["cards"].clear()
        CACHE["blocked_until"] = 0.0
        WORKER["thread"] = None


def run_text(cmd, timeout):
    """(exit status, stdout) of cmd; (127, "") when it cannot run or is too slow."""
    try:
        r = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=max(timeout, 0.05),
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return 127, ""
    return r.returncode, r.stdout or ""


def properties(text):
    """The `key = "value"` lines of `wpctl inspect` as a dict."""
    return dict(PROPERTY.findall(text))


def card_of(props):
    """The ALSA card number of a sink's properties, or None."""
    for key in ("alsa.card", "api.alsa.pcm.card"):
        value = props.get(key, "")
        if value.isdigit():
            return int(value)
    return None


def source_id(text, name):
    """The wpctl id of the node called `name` in the text of `wpctl status -n`, else None."""
    for line in text.splitlines():
        m = re.search(r"\b(\d+)\.\s+(\S+)", line)
        if m and m.group(2) == name:
            return m.group(1)
    return None


def fresh(entry):
    return entry is not None and time.monotonic() - entry[0] < CACHE_TTL_S


def resolve_target(target, timeout=0.5, wpctl="wpctl"):
    """The target `wpctl` accepts for `target`: empty is the default sink, a number or an
    `@DEFAULT_...@` alias is itself, and a node name (what IRIS_SINK holds) is looked up once
    in `wpctl status -n` and reused for CACHE_TTL_S. None when the name is not listed or
    wpctl cannot say; a miss is never cached."""
    target = (target or "").strip() or DEFAULT_SINK
    if target.isdigit() or (target.startswith("@") and target.endswith("@")):
        return target
    key = (wpctl, target)
    with LOCK:
        entry = CACHE["nodes"].get(key)
    if fresh(entry):
        return entry[1]
    rc, text = run_text([wpctl, "status", "-n"], timeout)
    found = source_id(text, target) if rc == 0 else None
    if found is not None:
        with LOCK:
            CACHE["nodes"][key] = (time.monotonic(), found)
    return found


def forget(target):
    """Drop the cached id of a node name, after wpctl refused its id."""
    with LOCK:
        for key in [k for k in CACHE["nodes"] if k[1] == target]:
            del CACHE["nodes"][key]


def get_volume(sink="", timeout=0.5, wpctl="wpctl"):
    """(exit status, text, target) of `wpctl get-volume` on `sink` by its numeric id; the
    status is 127 and the target None when the node name cannot be resolved."""
    target = resolve_target(sink, timeout, wpctl)
    if target is None:
        return 127, "", None
    rc, text = run_text([wpctl, "get-volume", target], timeout)
    if rc != 0:
        forget((sink or "").strip())  # the id may be stale after a restart of PipeWire
    return rc, text, target


def card_info(target, timeout, wpctl):
    """(card number, device id) of the sink `target` (an id), from the cache or one
    `wpctl inspect`; None when it is not an ALSA sink."""
    key = (wpctl, target)
    with LOCK:
        entry = CACHE["cards"].get(key)
    if fresh(entry):
        return entry[1]
    rc, text = run_text([wpctl, "inspect", target], timeout)
    if rc != 0:
        return None
    props = properties(text)
    card = card_of(props)
    if card is None:
        return None
    info = (card, props.get("device.id", ""))
    with LOCK:
        CACHE["cards"][key] = (time.monotonic(), info)
    return info


# ---- the card's mixer ------------------------------------------------------------------


def read_mixer(card, libname="libasound.so.2"):
    """The `Speaker` of ALSA card `card` (no soft_mixer), or None. Only get calls are made."""
    handle = ctypes.c_void_p()
    lib = None
    try:
        lib = ctypes.CDLL(libname)
        lib.snd_mixer_first_elem.restype = ctypes.c_void_p
        lib.snd_mixer_elem_next.restype = ctypes.c_void_p
        lib.snd_mixer_selem_get_name.restype = ctypes.c_char_p
        for name in ("elem_next", "selem_get_name"):
            getattr(lib, f"snd_mixer_{name}").argtypes = [ctypes.c_void_p]
        lib.snd_mixer_first_elem.argtypes = [ctypes.c_void_p]
        if lib.snd_mixer_open(ctypes.byref(handle), 0) < 0:
            return None
    except (OSError, AttributeError, ValueError, ctypes.ArgumentError):
        return None
    try:
        steps = (
            lib.snd_mixer_attach(handle, f"hw:{card}".encode()),
            lib.snd_mixer_selem_register(handle, None, None),
            lib.snd_mixer_load(handle),
        )
        if any(step < 0 for step in steps):
            return None
        return pick_element(lib, handle, card)
    except (OSError, AttributeError, ValueError, ctypes.ArgumentError):
        return None
    finally:
        lib.snd_mixer_close(handle)


def pick_element(lib, handle, card):
    """The card's output element as a Speaker: `PCM`, else `Master`, else the only playback
    volume the card has. A card with several other ones (Speaker and Headphone) is unknown:
    which of them is the active output is not told by the mixer."""
    found = {}
    elem = lib.snd_mixer_first_elem(handle)
    while elem:
        if lib.snd_mixer_selem_has_playback_volume(ctypes.c_void_p(elem)):
            name = (lib.snd_mixer_selem_get_name(ctypes.c_void_p(elem)) or b"").decode(
                "utf-8", "replace"
            )
            found.setdefault(name, elem)
        elem = lib.snd_mixer_elem_next(ctypes.c_void_p(elem))
    name = next((n for n in ELEMENT_ORDER if n in found), None)
    if name is None:
        if len(found) != 1:
            return None
        name = next(iter(found))
    return element_state(lib, ctypes.c_void_p(found[name]), card, name)


def element_state(lib, elem, card, name):
    vmin, vmax, value = ctypes.c_long(), ctypes.c_long(), ctypes.c_long()
    if lib.snd_mixer_selem_get_playback_volume_range(
        elem, ctypes.byref(vmin), ctypes.byref(vmax)
    ):
        return None
    if lib.snd_mixer_selem_get_playback_volume(elem, 0, ctypes.byref(value)) < 0:
        return None
    switch = None
    if lib.snd_mixer_selem_has_playback_switch(elem):
        on = ctypes.c_int()
        if lib.snd_mixer_selem_get_playback_switch(elem, 0, ctypes.byref(on)) >= 0:
            switch = bool(on.value)
    db_min, db_max = ctypes.c_long(), ctypes.c_long()
    has_db = (
        lib.snd_mixer_selem_get_playback_dB_range(
            elem, ctypes.byref(db_min), ctypes.byref(db_max)
        )
        >= 0
    )
    return Speaker(
        card,
        name,
        value.value,
        vmin.value,
        vmax.value,
        switch,
        db_min.value if has_db else None,
        db_max.value if has_db else None,
    )


def mixer_in_thread(card, wait):
    """read_mixer(card) with a bound, on the one worker thread there is. A call that is still
    running after `wait` seconds is abandoned (the thread is a daemon), and from then on no
    other thread is started while it lives and nothing is read for BLOCK_S: a hung USB
    device costs one stuck thread, not one per check. None when unknown."""
    with LOCK:
        if time.monotonic() < CACHE["blocked_until"]:
            return None
        old = WORKER["thread"]
        if old is not None and old.is_alive():
            return None
        box = []
        worker = threading.Thread(
            target=lambda: box.append(read_mixer(card)),
            daemon=True,
            name="speaker-mixer",
        )
        WORKER["thread"] = worker
        worker.start()
    worker.join(max(wait, 0.05))
    if worker.is_alive():
        with LOCK:
            CACHE["blocked_until"] = time.monotonic() + BLOCK_S
        return None
    return box[0] if box else None


def read(sink="", timeout=DEFAULT_TIMEOUT_S, soft_mixer=False, wpctl="wpctl"):
    """The `Speaker` behind `sink` (a node name, an id or an alias; empty is the default
    sink), or None when it cannot be told within about `timeout` seconds. `soft_mixer=True`
    also asks `wpctl inspect` of the card's device whether `api.alsa.soft-mixer` is on (one
    more call). Read only; never raises."""
    deadline = time.monotonic() + timeout

    def left():
        return deadline - time.monotonic()

    try:
        target = resolve_target(sink, left(), wpctl)
        info = card_info(target, left(), wpctl) if target else None
        if info is None or left() <= 0:
            return None
        card, device = info
        speaker = mixer_in_thread(card, left())
        if speaker is None:
            with LOCK:
                CACHE["cards"].pop((wpctl, target), None)
            return None
        if not soft_mixer:
            return speaker
        mixer = None
        if device.isdigit() and left() > 0:
            rc, text = run_text([wpctl, "inspect", device], left())
            if rc == 0:  # a device that was read and has no such property: not set
                mixer = properties(text).get("api.alsa.soft-mixer", "").lower() in (
                    "true",
                    "1",
                )
        return dataclasses.replace(speaker, soft_mixer=mixer)
    except Exception:  # noqa: BLE001  # the reader must never break its caller
        return None


# ---- the verdict, shared by the relay, iris-deploy-check and iris-notify ---------------

QUIET_BELOW = 0.05  # a sink volume under this counts as silent
VOLUME = re.compile(r"Volume:\s*([0-9]*\.?[0-9]+)")
OK, SILENT, RISK, UNKNOWN = "ok", "silent", "risk", "unknown"
RULE_FIX = (
    "run install.sh speaker, then systemctl --user restart wireplumber once "
    "(the listener drops and returns by itself within about 30 s)"
)


def parse_volume(text):
    """(volume, muted) from `wpctl get-volume` output, (None, None) when it cannot be read."""
    found = VOLUME.search(text or "")
    if found is None:
        return None, None
    return float(found.group(1)), "[MUTED]" in text


def is_quiet(volume, muted):
    """True when a sink volume is muted or under QUIET_BELOW (None: cannot tell, not quiet)."""
    return volume is not None and bool(muted or volume < QUIET_BELOW)


def hardware_problems(hw, target):
    """([(what is wrong, the one-line fix)] that silence the card now, [same] that would
    silence it at a lower sink volume) for a `Speaker` read with soft_mixer."""
    silent, risk = [], []
    if hw.switch is False:
        silent.append(
            (
                f"the card's playback switch is off ({hw.describe()})",
                f"wpctl set-mute {target} 0",
            )
        )
    if hw.silent_at_minimum:
        fix = f"wpctl set-volume {target} 0.5"
        if hw.bogus_db and hw.soft_mixer is not True:
            fix = f"{RULE_FIX}; until then wpctl set-volume {target} 1.0"
        silent.append(
            (f"the card's playback volume is at its minimum ({hw.describe()})", fix)
        )
    elif hw.at_risk:
        risk.append(
            (
                (
                    "the card reports a bogus dB range and has no soft-mixer rule, so "
                    "any sink volume under 100 % would silence it"
                ),
                RULE_FIX,
            )
        )
    return silent, risk


@dataclasses.dataclass(frozen=True)
class Diagnosis:
    """`state` is OK, SILENT (nothing can be heard now), RISK (audible now, but any sink
    volume under 100 % would silence it) or UNKNOWN (nothing could be read). `problems` are
    (what, fix) pairs; `hardware` is False when the card's mixer could not be read."""

    state: str
    problems: list
    hardware: bool = False


def diagnose(sink="", timeout=2.0, wpctl="wpctl"):
    """The `Diagnosis` of the speaker behind `sink`. Read only; never raises."""
    try:
        deadline = time.monotonic() + timeout
        rc, text, target = get_volume(sink, timeout / 3, wpctl)
        volume, muted = parse_volume(text) if rc == 0 else (None, None)
        hw = read(
            sink,
            timeout=max(deadline - time.monotonic(), 0.1),
            soft_mixer=True,
            wpctl=wpctl,
        )
        if volume is None and hw is None:
            return Diagnosis(UNKNOWN, [])
        target = target or sink or DEFAULT_SINK
        silent, risk = [], []
        if muted:
            silent.append(("the sink is muted", f"wpctl set-mute {target} 0"))
        if volume is not None and volume < QUIET_BELOW:
            silent.append(
                (
                    f"the sink volume is {round(volume * 100)} %",
                    f"wpctl set-volume {target} 0.5",
                )
            )
        if hw is not None:
            hw_silent, risk = hardware_problems(hw, target)
            silent += hw_silent
        if silent:
            return Diagnosis(SILENT, silent + risk, hw is not None)
        return Diagnosis(RISK if risk else OK, risk, hw is not None)
    except Exception:  # noqa: BLE001  # the verdict must never break its caller
        return Diagnosis(UNKNOWN, [])


def describe_problems(found):
    """One line for a list of (what, fix): `what; what. Fix: fix; fix.`"""
    whats = "; ".join(what for what, _ in found)
    fixes = "; ".join(dict.fromkeys(fix for _, fix in found))
    return f"{whats}. Fix: {fixes}"
