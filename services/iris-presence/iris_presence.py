#!/usr/bin/env python3
"""iris-presence: is the owner home, away or unknown, and what Iris does when that changes.

    iris-presence tick [--dry-run]        decide now (the 2-minute timer runs this)
    iris-presence status [--json]         print the decision and why
    iris-presence away [--until DATE | --for N [days]]
                                          manual override: away until it expires
    iris-presence home                    "I'm back": clear the override, home now
    iris-presence auto                    clear the override, decide from the signals

Signals (read on every tick, the box is the only place that sees them):
  phone  `tailscale ping` to the phone's tailnet name. A pong via a LAN address is HOME;
         a pong via DERP or any other address is off the LAN; no pong is unseen.
  wifi   a phone that sleeps may not answer the ping. When it last answered on the LAN, the
         LAN address it used and its Wi-Fi (MAC) address from the neighbour table are kept
         (phone_lan_ip, phone_lan_mac). On a tick where the ping does not show it on the LAN,
         one `ping -c 1` refreshes that address and `ip -s neigh show` is searched for the MAC
         (at any address): an entry that answered or was confirmed in the last 5 minutes
         counts as the phone on the LAN. Plain user-level commands, no sudo.
  voice  the newest of: the speech collector's index.jsonl (his voice, speaker-verified; only
         long stretches), and the relay's journal lines for a command it ran or a wake or
         follow session it accepted (`local <intent> (`, `session (N chars)`): a short command
         said at home counts too. The listener's own "name heard" line does not count: the
         relay may drop that wake as not his voice (the voiceprint gate, a TV saying her name).
         Only a speaker-verified voice brings an AWAY state back home: the collector's index,
         or a relay `voiceprint: ... his voice` line (a request the gate scored as his). An
         unscored command does not (a TV saying "Iris, pause" in a quiet room runs one).

Rules (hysteresis, so a pocketed phone or a quiet evening never flips the state):
  HOME at once   the phone answered on the LAN (by ping or by its Wi-Fi address), or his voice
                 was kept in the last 10 minutes (from AWAY: his speaker-verified voice only).
  AWAY           the phone was off the LAN or unseen for 3 hours without a break AND no voice
                 for 3 hours. Until then the last state is kept.
  unknown        a signal that could not be read (tailscale down, the box offline, a gap of
                 more than 10 minutes between ticks) never flips the state, and the time it
                 covers does not count toward the 3 hours.
  override       `away` wins until it expires (--until a date or --for N days, else until
                 `home` or `auto`) or until he comes back: once the signals have said
                 AWAY under it, the phone answering on the LAN again ends it. A phone
                 that never left does not, and neither does a voice. The signals keep
                 being read underneath it, so when it ends the state is the one they say.

On a change (once, after the state file is written): going AWAY turns the lamp off and posts
one Matrix line; coming HOME posts one line. No greeting is spoken on arrival unless
IRIS_PRESENCE_GREET=1.

Evening lamp (every tick, not only on a change): while it is dark at IRIS_WEATHER_LATLON, the
first tick at which the phone is on the LAN (lan or neigh) and the state is not away (an away
override blocks it) puts the lamp on its default look, unless `iris-lamp status` already says
on. That covers both being home at sunset and coming home after dark. Only the phone counts
(a voice does not), except `iris-presence home` after dark, which counts as an arrival. Once
the lamp is lit (or found on) it does nothing more that evening until it is light again, or the
phone has been off the LAN (`off`, never `unseen`) for LEFT_S (30 minutes) in a row. A failed
switch is tried again on the next tick, DUSK_TRIES times at most per evening. Without a place
it does nothing and logs that once a day. IRIS_PRESENCE_DUSK=0 or IRIS_PRESENCE_LAMP=0 turn it
off. The coming-HOME Matrix line says "lamp on" only when this rule switched the lamp.
Optional and off by default: IRIS_PRESENCE_PAUSE_CORPUS=1 pauses the speech collector while
away (its pause file is created only if it was not there, and removed only by this program).

Without IRIS_PRESENCE_PHONE the presence cannot be told: tick, home, away and auto log
"IRIS_PRESENCE_PHONE is not set" once, change nothing (no state file write, no lamp, no
Matrix line, no greeting) and exit 0; status still prints the saved state.

State: IRIS_DATA_DIR/presence.json (0600, written through a temporary file and a rename):
state, since, reason, last_seen_lan, last_voice, checked and the bookkeeping the rules need.
Settings are environment variables, read from the environment and then from
~/.config/iris/env: IRIS_PRESENCE_PHONE (required, no default: the phone's tailnet name),
IRIS_PRESENCE_LAN (192.168.0.0/24),
IRIS_PRESENCE_LAMP, IRIS_PRESENCE_MATRIX, IRIS_PRESENCE_DUSK (all 1), IRIS_PRESENCE_GREET,
IRIS_PRESENCE_PAUSE_CORPUS (both 0), IRIS_PRESENCE_VOICE_MIN (0.30: the lowest voiceprint
score of a relay `voiceprint: ... his voice` line that counts as his speaker-verified voice; the
relay's own mark, IRIS_VOICEPRINT_MIN, is lower), IRIS_WEATHER_LATLON (the place, for sunset; required for
the evening lamp), IRIS_PRESENCE_TAILSCALE,
IRIS_PRESENCE_LAMP_BIN, IRIS_PRESENCE_JOURNALCTL, IRIS_PRESENCE_IP, IRIS_PRESENCE_PING,
IRIS_MATRIX_SEND (the commands),
IRIS_PRESENCE_CORPUS_INDEX,
CORPUS_PAUSE_FILE.
"""

import argparse
import contextlib
import datetime
import fcntl
import importlib.util
import ipaddress
import json
import math
import os
import pathlib
import re
import subprocess
import sys
import time

HOME_VOICE_S = 600  # his voice this recently is HOME at once
AWAY_AFTER_S = 3 * 3600  # off the LAN or unseen, and no voice, this long: AWAY
MAX_GAP_S = 600  # between two ticks; a longer gap (box off) is not counted
STALE_AFTER_S = 6 * 3600  # readers ignore an "away" this old (the timer is dead)
NEIGH_FRESH_S = 300  # a neighbour entry confirmed this recently is the phone on the LAN
LEFT_S = 1800  # off the LAN this long in a row after the evening lamp: he has left
DUSK_TRIES = 5  # failed lamp switches in a row per evening before giving up
NEIGH_SETTLE_S = 10  # how long to wait for a probe of the refreshed entry to finish
LAN_SIGNALS = (
    "lan",
    "neigh",
)  # the phone answered the ping, or its Wi-Fi address answered
FALLBACK_DARK = (datetime.time(18, 0), datetime.time(6, 30))  # no place configured
WEEKDAYS = (
    "monday",
    "tuesday",
    "wednesday",
    "thursday",
    "friday",
    "saturday",
    "sunday",
)


def load_morning():
    """iris_morning.py, which owns the announce writer: beside this file once installed
    (`install.sh relay` copies it to ~/.local/bin), else in the relay's folder of a checkout."""
    here = pathlib.Path(__file__).resolve().parent
    for path in (
        here / "iris_morning.py",
        here.parent / "iris-voice-relay" / "iris_morning.py",
    ):
        if path.is_file():
            spec = importlib.util.spec_from_file_location("iris_morning", path)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod
    raise OSError(
        "iris_morning.py not found beside iris-presence or in the relay folder"
    )


def pause(seconds):
    """Wait; a separate function so the tests can skip the wait."""
    time.sleep(seconds)


def log(msg):
    print(time.strftime("%H:%M:%S"), msg, file=sys.stderr, flush=True)


# ---- settings ----------------------------------------------------------------------------


def load_env_file(path, env):
    """Fill `env` from a KEY=VALUE file without overriding a key that is already set."""
    try:
        lines = pathlib.Path(path).read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for line in lines:
        key, sep, value = line.strip().partition("=")
        if sep and re.fullmatch(r"[A-Z][A-Z0-9_]*", key) and key not in env:
            env[key] = value.strip().strip("'\"")


def flag(env, key, default):
    return env.get(key, "1" if default else "0").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


class Config:
    """Settings from an environment mapping (the tests pass their own)."""

    def __init__(self, env, home=None):
        home = pathlib.Path(home) if home else pathlib.Path.home()
        self.data = pathlib.Path(env.get("IRIS_DATA_DIR") or home / ".local/share/iris")
        self.phone = (env.get("IRIS_PRESENCE_PHONE") or "").strip()
        self.lan = ipaddress.ip_network(env.get("IRIS_PRESENCE_LAN", "192.168.0.0/24"))
        self.use_lamp = flag(env, "IRIS_PRESENCE_LAMP", True)
        self.use_matrix = flag(env, "IRIS_PRESENCE_MATRIX", True)
        self.use_dusk = flag(env, "IRIS_PRESENCE_DUSK", True)
        self.greet = flag(env, "IRIS_PRESENCE_GREET", False)
        self.pause_corpus = flag(env, "IRIS_PRESENCE_PAUSE_CORPUS", False)
        self.voice_min = parse_float(env.get("IRIS_PRESENCE_VOICE_MIN"), VOICE_MIN)
        self.latlon = parse_latlon(env.get("IRIS_WEATHER_LATLON", ""))
        self.tailscale = env.get("IRIS_PRESENCE_TAILSCALE", "tailscale")
        self.journalctl = env.get("IRIS_PRESENCE_JOURNALCTL", "journalctl")
        self.ip = env.get("IRIS_PRESENCE_IP", "ip")
        self.ping = env.get("IRIS_PRESENCE_PING", "ping")
        self.lamp_bin = env.get(
            "IRIS_PRESENCE_LAMP_BIN", str(home / ".local/bin/iris-lamp")
        )
        self.matrix_bin = env.get(
            "IRIS_MATRIX_SEND", str(home / ".local/bin/iris-matrix-send")
        )
        self.corpus_index = pathlib.Path(
            env.get("IRIS_PRESENCE_CORPUS_INDEX") or self.data / "corpus/index.jsonl"
        )
        self.pause_file = pathlib.Path(
            env.get("CORPUS_PAUSE_FILE") or home / ".config/iris/corpus-paused"
        )

    @property
    def state_file(self):
        return self.data / "presence.json"


def parse_float(text, default):
    """`text` as a number, or `default` when it is empty or no number."""
    try:
        value = float(text)
    except (TypeError, ValueError):
        return default
    return value if math.isfinite(value) else default


def parse_latlon(text):
    """(lat, lon) from "lat,lon", None for anything else."""
    try:
        lat, lon = (float(p) for p in text.split(","))
    except ValueError:
        return None
    return (lat, lon) if -90 <= lat <= 90 and -180 <= lon <= 180 else None


# ---- the phone signal ---------------------------------------------------------------------

PONG = re.compile(r"pong from .*? via (\S+) in ")


def path_lan_host(via, lan):
    """The address of `192.168.0.9:41641` when it is in `lan`; None for `DERP(nyc)`, a mobile
    address or a bad token."""
    if via.startswith("DERP"):
        return None
    host = via[1 : via.index("]")] if via.startswith("[") else via.rsplit(":", 1)[0]
    try:
        return host if ipaddress.ip_address(host) in lan else None
    except ValueError:
        return None


def path_is_lan(via, lan):
    """True for `192.168.0.9:41641`; False for `DERP(nyc)`, a mobile address, a bad token."""
    return path_lan_host(via, lan) is not None


def pong_lan_ip(text, lan):
    """The LAN address of the first pong in `tailscale ping` output that came through it."""
    return next(
        (h for h in (path_lan_host(p, lan) for p in PONG.findall(text)) if h), None
    )


NEIGH_STATES = ("REACHABLE", "STALE", "DELAY", "PROBE", "INCOMPLETE", "FAILED")


def parse_neigh(text):
    """The entries of `ip -s neigh show` as dicts: ip, mac (lower case, None when the entry
    has no link-layer address), state and confirmed (seconds since the last confirmation,
    None without `-s`). Lines that are not neighbour entries are skipped."""
    entries = []
    for line in text.splitlines():
        words = line.split()
        if len(words) < 3 or words[1] != "dev" or words[-1] not in NEIGH_STATES:
            continue
        mac = re.search(r"\blladdr ([0-9a-fA-F:]{17})\b", line)
        used = re.search(r"\bused (\d+)/(\d+)/(\d+)", line)
        entries.append(
            {
                "ip": words[0],
                "mac": mac.group(1).lower() if mac else None,
                "state": words[-1],
                "confirmed": int(used.group(2)) if used else None,
            }
        )
    return entries


def refresh_targets(ip, found):
    """The IPv4 addresses to ping so the kernel asks for the phone again: the learned one,
    then the ones where the table shows its MAC, without repeats (IPv6 entries are not pinged)."""
    targets = []
    for addr in [ip, *(e["ip"] for e in found)]:
        if addr and ":" not in addr and addr not in targets:
            targets.append(addr)
    return targets


def answered(entry):
    """True for an entry that proves the device is there: it was confirmed (REACHABLE), or it
    is STALE but was confirmed within NEIGH_FRESH_S. DELAY and PROBE mean a check that has not
    finished; FAILED and INCOMPLETE mean nobody answered."""
    if entry["state"] == "REACHABLE":
        return True
    confirmed = entry["confirmed"]
    return (
        entry["state"] == "STALE"
        and confirmed is not None
        and confirmed <= NEIGH_FRESH_S
    )


def classify_ping(text, lan):
    """`tailscale ping` output as "lan", "off", "unseen" or "error".

    The first pong of a run usually goes through DERP while the direct path is found, so
    any one pong on a LAN address makes it "lan"."""
    paths = PONG.findall(text)
    if any(path_is_lan(p, lan) for p in paths):
        return "lan"
    if paths:
        return "off"
    if re.search(r"timed out|no reply|timeout", text, re.IGNORECASE):
        return "unseen"
    return "error"


# ---- the decision -------------------------------------------------------------------------


def local_dt(epoch):
    """The aware local datetime of an epoch time."""
    return datetime.datetime.fromtimestamp(epoch, tz=datetime.timezone.utc).astimezone()


def fmt_age(seconds):
    seconds = max(0, int(seconds))
    hours, minutes = divmod(seconds // 60, 60)
    return f"{hours}h{minutes:02d}m" if hours else f"{minutes}m"


def fmt_ts(epoch):
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(epoch)) if epoch else "never"


def observe(st, signal, voice_ts, now, verified_ts=None):
    """Record this tick in a copy of the stored state: the tick time, the newest voice, the
    newest speaker-verified voice and the last LAN sighting. A stretch nobody could see (an unreadable signal, or more than
    MAX_GAP_S since the last tick) is added to the away clock's start so it does not count."""
    st = dict(st)
    gap = now - st["last_tick"] if st.get("last_tick") else 0
    since = st.get("not_home_since")
    if since is not None and (signal == "error" or gap > MAX_GAP_S):
        st["not_home_since"] = min(since + gap, now)
    st["last_tick"] = now
    st["last_voice"] = voice_ts or st.get("last_voice")
    st["last_verified_voice"] = verified_ts or st.get("last_verified_voice")
    st["last_seen_lan"] = now if signal in LAN_SIGNALS else st.get("last_seen_lan")
    return st


def home_evidence(st, signal, now):
    """Why he is home right now (the phone on the LAN, or a voice kept in the last
    HOME_VOICE_S), or None. While the last automatic state is away, only his
    speaker-verified voice counts: an unscored session or local command in a quiet room may
    be a TV at an empty home."""
    if signal == "lan":
        return "phone answered on the home LAN"
    if signal == "neigh":
        return "phone's Wi-Fi address answered on the home LAN"
    away = st.get("auto_state") == "away"
    voice = st.get("last_verified_voice" if away else "last_voice")
    voice_age = now - voice if voice else None
    if voice_age is not None and voice_age <= HOME_VOICE_S:
        verified = " (speaker-verified)" if away else ""
        return f"his voice was kept {fmt_age(voice_age)} ago{verified}"
    return None


def away_verdict(st, signal, now, away_s):
    """(state, reason) for a phone that is off the LAN or unseen: away once it has been for
    away_s without a break and no voice was kept for away_s, else the last state. Starts the
    away clock when it is not running."""
    since = st["not_home_since"] = st.get("not_home_since") or now
    seen = "off the LAN" if signal == "off" else "not answering"
    quiet = now - since
    voice_age = now - st["last_voice"] if st.get("last_voice") else None
    if quiet >= away_s and (voice_age is None or voice_age >= away_s):
        heard = f"no voice for {fmt_age(voice_age)}" if voice_age else "no voice kept"
        return "away", f"phone {seen} for {fmt_age(quiet)}, {heard}"
    kept = st.get("auto_state", "unknown")
    return kept, f"phone {seen} for {fmt_age(quiet)}, away after {fmt_age(away_s)}"


def step(st, signal, voice_ts, now, away_s=AWAY_AFTER_S, verified_ts=None):
    """One tick of the hysteresis. Returns (new bookkeeping, auto state, reason).

    `st` is the stored state; `signal` is lan, neigh, off, unseen or error; `voice_ts` is the
    newest kept voice (epoch seconds) or None; `verified_ts` the newest speaker-verified one
    (the collector's index) or None. Pure: nothing is read or written here."""
    st = observe(st, signal, voice_ts, now, verified_ts)
    why = home_evidence(st, signal, now)
    if why:
        st["not_home_since"] = None
        return st, "home", why
    if signal == "error":
        kept = st.get("auto_state", "unknown")
        return st, kept, f"phone signal unreadable, keeping {kept}"
    state, reason = away_verdict(st, signal, now, away_s)
    return st, state, reason


def returned(st, signal, auto_state):
    """True when an away override has just ended by his return: the signals said away
    under it at some point (recorded as the override's `left`), and now the phone
    answers on the LAN. A phone that stayed on the LAN the whole time never left, so
    the override holds; a voice alone is not a return (it may not be his). Marks
    `left` on the override in `st`; the caller clears the override."""
    ov = st.get("override")
    if not ov or ov.get("state") != "away":
        return False
    if auto_state == "away":
        ov["left"] = True
        return False
    return bool(ov.get("left")) and signal in LAN_SIGNALS


def effective(st, auto_state, auto_reason, now):
    """The override while it lasts, else the automatic decision. Clears an expired override."""
    ov = st.get("override")
    if ov and (ov.get("until") is None or now < ov["until"]):
        until = f"until {fmt_ts(ov['until'])}" if ov.get("until") else "until cleared"
        return ov[
            "state"
        ], f"manual override {until} (signals say {auto_state}: {auto_reason})"
    if ov:
        st["override"] = None
        log(f"override expired ({ov['state']} until {fmt_ts(ov['until'])})")
    return auto_state, auto_reason


# ---- sunrise and sunset --------------------------------------------------------------------


def sun_times(day, lat, lon):
    """(sunrise, sunset) as aware UTC datetimes for the solar day `day` (a date) at
    lat, lon (east positive), or None when the sun does not rise or set. Wikipedia's
    "Sunrise equation"; good to about a minute."""
    n = day.toordinal() - datetime.date(2000, 1, 1).toordinal()
    mean_j = n - lon / 360
    anomaly = math.radians((357.5291 + 0.98560028 * mean_j) % 360)
    centre = (
        1.9148 * math.sin(anomaly)
        + 0.02 * math.sin(2 * anomaly)
        + 0.0003 * math.sin(3 * anomaly)
    )
    ecl = math.radians((math.degrees(anomaly) + centre + 180 + 102.9372) % 360)
    transit = mean_j + 0.0053 * math.sin(anomaly) - 0.0069 * math.sin(2 * ecl)
    sin_dec = math.sin(ecl) * math.sin(math.radians(23.4397))
    cos_dec = math.sqrt(1 - sin_dec**2)
    lat_r = math.radians(lat)
    cos_h = (math.sin(math.radians(-0.833)) - math.sin(lat_r) * sin_dec) / (
        math.cos(lat_r) * cos_dec
    )
    if abs(cos_h) > 1:
        return None
    half = math.degrees(math.acos(cos_h)) / 360
    j2000 = datetime.datetime(2000, 1, 1, 12, tzinfo=datetime.timezone.utc)
    return (
        j2000 + datetime.timedelta(days=transit - half),
        j2000 + datetime.timedelta(days=transit + half),
    )


def is_dark(when, latlon):
    """True after sunset and before sunrise at `latlon` for the aware datetime `when`;
    without a place (or in polar day or night) 18:00 to 06:30 by the clock on `when`."""
    if latlon:
        utc = when.astimezone(datetime.timezone.utc)
        solar_day = (utc + datetime.timedelta(hours=latlon[1] / 15)).date()
        times = sun_times(solar_day, *latlon)
        if times:
            return utc < times[0] or utc > times[1]
    clock = when.timetz().replace(tzinfo=None)
    return clock >= FALLBACK_DARK[0] or clock < FALLBACK_DARK[1]


# ---- reading and writing the world ---------------------------------------------------------


VOICE_MIN = (
    0.30  # a gate score below this is no proof it was him, see System.last_scored
)
VOICE_SCORE = re.compile(r" score (-?[0-9.]+) ")
JOURNAL_STAMP = re.compile(r"^(\d+\.\d+) ", re.MULTILINE)  # `-o short-unix` line start


class System:
    """The real signals and actions. The tests substitute a fake with the same methods."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.pong_ip = None

    def now(self):
        return time.time()

    def _run(self, argv, timeout, stdin=None):
        try:
            done = subprocess.run(
                argv,
                input=stdin,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as err:
            return None, str(err)
        return done.returncode, done.stdout + done.stderr

    def backend_running(self):
        code, out = self._run([self.cfg.tailscale, "status", "--json"], 15)
        try:
            status = json.loads(out)
        except ValueError:
            return False
        online = (status.get("Self") or {}).get("Online", True)
        return (
            code == 0
            and status.get("BackendState") == "Running"
            and online is not False
        )

    def phone(self):
        argv = [
            self.cfg.tailscale,
            "ping",
            "-c",
            "3",
            "--timeout",
            "3s",
            self.cfg.phone,
        ]
        _, out = self._run(argv, 40)
        signal = classify_ping(out, self.cfg.lan)
        self.pong_ip = pong_lan_ip(out, self.cfg.lan) if signal == "lan" else None
        if signal == "unseen" and not self.backend_running():
            return "error"  # this box is offline: no news about the phone
        return signal

    def phone_lan_ip(self):
        """The LAN address the last `phone()` pong came from, or None."""
        return self.pong_ip

    def neighbours(self, *ip):
        """The neighbour table (read-only `ip -s neigh show`, all of it or one address)."""
        code, out = self._run([self.cfg.ip, "-s", "neigh", "show", *ip], 10)
        return parse_neigh(out) if code == 0 else []

    def gateway(self):
        """The default gateway's address, or None."""
        code, out = self._run([self.cfg.ip, "-4", "route", "show", "default"], 10)
        found = re.search(r"\bdefault via (\S+)", out) if code == 0 else None
        return found.group(1) if found else None

    def neighbour_mac(self, ip):
        """The Wi-Fi address the neighbour table holds for `ip`, or None. Never the default
        gateway's: a router's address answers all day and would keep him home for good."""
        gateway = self.gateway()
        macs = [e["mac"] for e in self.neighbours(ip) if e["mac"]]
        if not macs:
            return None
        if gateway and any(e["mac"] == macs[0] for e in self.neighbours(gateway)):
            return None
        return macs[0]

    def entries_for(self, mac):
        """The neighbour table entries that hold the Wi-Fi address `mac`."""
        return [e for e in self.neighbours() if e["mac"] == mac]

    def mac_on_lan(self, mac, ip):
        """(address, state) of the phone's Wi-Fi address `mac` on the LAN right now, or None.

        Looks the MAC up in the whole neighbour table (the phone's address may have changed),
        pings the learned address and the one the table shows (at most two, once each) to make
        the kernel ask for it, then waits up to NEIGH_SETTLE_S for a probe still running."""
        for addr in refresh_targets(ip, self.entries_for(mac))[:2]:
            self._run([self.cfg.ping, "-c", "1", "-W", "1", addr], 5)
        hit = None
        for waited in range(NEIGH_SETTLE_S + 1):
            found = self.entries_for(mac)
            hit = next((e for e in found if answered(e)), None)
            if hit or not any(e["state"] in ("DELAY", "PROBE") for e in found):
                break
            if waited < NEIGH_SETTLE_S:
                pause(1)
        return (hit["ip"], hit["state"]) if hit else None

    def last_voice(self):
        """When he was last heard, as epoch seconds, or None: the newer of the speech
        collector's index and the last command or name wake in the journal."""
        times = [t for t in (self.last_corpus(), self.last_command()) if t is not None]
        return max(times) if times else None

    def last_verified_voice(self):
        """When his voice was last speaker-verified, as epoch seconds, or None: the newer of
        the collector's index and the relay's `voiceprint: <origin> score ... his voice` line
        (a request the voiceprint gate scored and let through, a short command included)."""
        times = [t for t in (self.last_corpus(), self.last_scored()) if t is not None]
        return max(times) if times else None

    def last_scored(self):
        """The newest relay line for a wake or follow session the voiceprint gate scored as
        his voice, with a score of at least IRIS_PRESENCE_VOICE_MIN (the gate lets a score from
        0.12 through, and one lucky TV score must not end away), in the last 12 hours, as
        epoch seconds, or None."""
        return self.relay_journal_last(
            r"voiceprint: (wake|follow) score -?[0-9.]+ busy room: his voice",
            self.cfg.voice_min,
        )

    def last_command(self):
        """The newest relay `local <intent> (` or `session (N chars)` line in the last 12
        hours, as epoch seconds, or None. The relay writes `session (` only for a wake or
        follow session that passed the voiceprint gate (never a test session) and `local
        <intent> (` when a command ran. The listener's `SHADOW name wake` line is not used: it
        is written for every name wake, also the ones the gate then drops as not his voice. A
        short command is too short for the collector's voice check, but it is said by someone
        in the room."""
        return self.relay_journal_last(r"local [a-z_]+ \(|session \([0-9]+ chars\)")

    def relay_journal_last(self, pattern, score_min=None):
        """The time of the newest iris-voice-relay journal line in the last 12 hours that
        matches `pattern` (PCRE), as epoch seconds, or None. With `score_min`, a line must
        also carry ` score S ` with S at least that."""
        code, out = self._run(
            [
                self.cfg.journalctl,
                "--user",
                "-u",
                "iris-voice-relay",
                "--since",
                "-12h",
                "-o",
                "short-unix",
                "--no-pager",
                "-g",
                pattern,
            ],
            20,
        )
        if code != 0:
            return None
        stamps = []
        for line in out.splitlines():
            stamp = JOURNAL_STAMP.match(line)
            if not stamp:
                continue
            if score_min is not None:
                score = VOICE_SCORE.search(line)
                if not score or float(score.group(1)) < score_min:
                    continue
            stamps.append(float(stamp.group(1)))
        return max(stamps) if stamps else None

    def last_corpus(self):
        """The newest `ms` in the speech collector's index, as epoch seconds, or None."""
        try:
            with open(self.cfg.corpus_index, "rb") as handle:
                handle.seek(0, os.SEEK_END)
                handle.seek(max(0, handle.tell() - 8192))
                tail = handle.read().splitlines()
        except OSError:
            return None
        for line in reversed(tail):
            try:
                return float(json.loads(line)["ms"]) / 1000
            except (ValueError, KeyError, TypeError) as err:
                log(f"corpus index line skipped: {err!r}")
        return None

    def lamp(self, *args):
        """Run iris-lamp; True when it exited 0."""
        code, out = self._run([self.cfg.lamp_bin, *args], 30)
        if code != 0:
            log(f"iris-lamp {' '.join(args)} failed ({code}): {out.strip()[:120]}")
        return code == 0

    def lamp_status(self):
        """True when `iris-lamp status` says the lamp was last commanded on, False for off,
        None when it cannot be read or says the lamp is not reachable (the first line then
        warns that it may not show what it says)."""
        code, out = self._run([self.cfg.lamp_bin, "status"], 30)
        first = out.strip().splitlines()[0] if code == 0 and out.strip() else ""
        if "NOT reachable" in first:
            return None
        return {"on,": True, "off,": False}.get(first[: first.find(",") + 1])

    def matrix(self, text):
        room = self.cfg.data / "voice-notes-room"
        try:
            target = f"matrix:{room.read_text().strip()}"
        except OSError:
            target = "matrix"
        # The text goes on stdin, never in argv, so it cannot be read as an option, and it
        # is posted as it is: a MEDIA: tag inside it uploads nothing (--text-only).
        argv = [
            self.cfg.matrix_bin,
            "-q",
            "--timeout",
            "30",
            "--to",
            target,
            "--text-only",
            "-",
        ]
        code, out = self._run(argv, 45, stdin=text)
        if code != 0:
            log(f"iris-matrix-send failed ({code}): {out.strip()[:120]}")

    def announce(self, text):
        """Write the announce file the relay speaks, with the morning brief's writer: the
        one place that publishes spool files without replacing another writer's."""
        morning = load_morning()
        morning.write_announce(self.cfg.data / "voice-spool", text)

    def set_corpus_pause(self, on):
        if on:
            self.cfg.pause_file.parent.mkdir(parents=True, exist_ok=True)
            self.cfg.pause_file.touch()
        else:
            self.cfg.pause_file.unlink(missing_ok=True)

    def corpus_paused(self):
        return self.cfg.pause_file.exists()


def load_state(cfg):
    try:
        data = json.loads(cfg.state_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def write_state(cfg, st):
    """Atomically: a 0600 temporary file, fsync, rename."""
    cfg.data.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = cfg.state_file.with_name(f".presence.json.{os.getpid()}.tmp")
    tmp.unlink(missing_ok=True)
    tmp.touch(mode=0o600)  # created private, so the state is never readable by others
    with open(tmp, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(st, indent=2, sort_keys=True) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, cfg.state_file)


@contextlib.contextmanager
def locked(cfg, wait=True):
    """An exclusive lock so a timer tick and a CLI command never interleave. Yields False
    when `wait` is off and someone else holds it."""
    cfg.data.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(cfg.data / "presence.lock", "w", encoding="utf-8") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError:
            yield False
            return
        yield True


# ---- transitions ----------------------------------------------------------------------------


def away_line(cfg, st):
    ov = st.get("override")
    quiet = "no spoken briefs" + (", lamp off" if cfg.use_lamp else "")
    end = "say 'I'm back' or come home to end it."
    if ov and ov.get("until"):
        return f"Away mode on until {fmt_ts(ov['until'])}: {quiet}; {end}"
    return f"Away mode on: {quiet}; {end}"


def on_away(cfg, system, st):
    if cfg.use_lamp:
        system.lamp("off")
    if cfg.use_matrix:
        system.matrix(away_line(cfg, st))
    if cfg.pause_corpus and not system.corpus_paused():
        system.set_corpus_pause(True)
        st["corpus_paused_by_us"] = True


def on_home(cfg, system, lamp_on):
    """`lamp_on`: the evening lamp rule switched the lamp in this same tick."""
    if cfg.use_matrix:
        system.matrix(
            "Welcome back: spoken briefs are on again"
            + (", lamp on." if lamp_on else ".")
        )
    if cfg.greet:
        system.announce("Welcome back.")


def transition(cfg, system, st, prev, new, lamp_on=False):
    """The actions for prev -> new. Away fires from home or unknown; home only from away."""
    if new == "away" and prev != "away":
        on_away(cfg, system, st)
    elif new == "home" and prev == "away":
        on_home(cfg, system, lamp_on)
    if prev == "away" and new != "away" and st.pop("corpus_paused_by_us", False):
        system.set_corpus_pause(False)


def phone_signal(system, st):
    """The phone signal for this tick: the ping's, upgraded to "neigh" when the ping does not
    show the phone on the LAN but its learned Wi-Fi address is. Records the LAN address and
    MAC in `st` (phone_lan_ip, phone_lan_mac) whenever the ping shows the phone on the LAN,
    and the address the MAC is found at. This only ever adds evidence for home."""
    signal = system.phone()
    if signal == "lan":
        ip = system.phone_lan_ip()
        mac = system.neighbour_mac(ip) if ip else None
        if mac:
            st.update(phone_lan_ip=ip, phone_lan_mac=mac)
        return signal
    mac = st.get("phone_lan_mac")
    found = system.mac_on_lan(mac, st.get("phone_lan_ip")) if mac else None
    if found:
        st["phone_lan_ip"] = found[0]
        return "neigh"
    return signal


def dusk_wants(st, signal, state, dark, now, arrived=False):
    """True when the evening lamp should be tried now. Keeps its bookkeeping in `st`:
    dusk_lit (epoch when the lamp was lit or found on, None when not yet this evening),
    dusk_tries (failed switches in a row) and dusk_off_since (start of the phone's current
    run of `off`, kept only once the evening is done). Pure apart from `st`.

    `signal` is the phone signal (None for `iris-presence home`, which is `arrived`)."""
    if not dark:  # light again: the next evening starts fresh
        st.update(dusk_lit=None, dusk_tries=0, dusk_off_since=None)
        return False
    if arrived:  # "I'm back" after dark counts as an arrival, whatever came before
        st.update(dusk_lit=None, dusk_tries=0, dusk_off_since=None)
        return state != "away"
    since = st.get("dusk_off_since")
    if since is not None and now - since >= LEFT_S:  # he left: the next return lights
        st.update(dusk_lit=None, dusk_tries=0)
        since = None
    done = st.get("dusk_lit") is not None or st.get("dusk_tries", 0) >= DUSK_TRIES
    if signal == "off" and done:
        since = since or now
    elif signal != "error":  # `unseen` and `error` never count as having left
        since = None
    st["dusk_off_since"] = since
    return (
        signal in LAN_SIGNALS
        and state != "away"
        and st.get("dusk_lit") is None
        and st.get("dusk_tries", 0) < DUSK_TRIES
    )


def dusk_light(system, st, now):
    """Put the lamp on its default look unless it is already on. True when it switched it.
    A failure is counted in dusk_tries; the DUSK_TRIES-th gives up for the evening."""
    if system.lamp_status():
        st.update(dusk_lit=now, dusk_tries=0)
        log("evening lamp: already on, nothing sent")
        return False
    if system.lamp("preset", "default"):
        st.update(dusk_lit=now, dusk_tries=0)
        return True
    st["dusk_tries"] = st.get("dusk_tries", 0) + 1
    if st["dusk_tries"] >= DUSK_TRIES:
        log(f"evening lamp: gave up for this evening after {DUSK_TRIES} tries")
    return False


def dusk_no_place(cfg, st, now):
    """Log once a day that the evening lamp has no place to work from."""
    day = local_dt(now).date().isoformat()
    if (
        cfg.use_dusk
        and cfg.use_lamp
        and not cfg.latlon
        and st.get("dusk_noplace_day") != day
    ):
        st["dusk_noplace_day"] = day
        log("no place set (IRIS_WEATHER_LATLON): the lamp is not switched at sunset")


def tick(cfg, system, force_home=False, dry_run=False):
    """Read the signals, decide, write presence.json, run the actions of a change.
    The caller holds the lock. Returns the new state dict."""
    st = load_state(cfg)
    now = system.now()
    if force_home:
        st["override"] = None
        auto = (
            dict(st, not_home_since=None, last_tick=now),
            "home",
            "set home by hand",
        )
        signal = None
    else:
        signal = phone_signal(system, st)
        auto = step(
            st,
            signal,
            system.last_voice(),
            now,
            verified_ts=system.last_verified_voice(),
        )
    st, auto_state, auto_reason = auto
    if returned(st, signal, auto_state):
        st["override"] = None
        log("override ended: the phone is back on the home LAN after an absence")
    prev = st.get("state", "unknown")
    state, reason = effective(st, auto_state, auto_reason, now)
    st.update(state=state, reason=reason, auto_state=auto_state, checked=now)
    if state != prev or "since" not in st:
        st["since"] = now
    want = False
    if cfg.use_dusk and cfg.use_lamp and cfg.latlon:
        dark = is_dark(local_dt(now), cfg.latlon)
        want = dusk_wants(st, signal, state, dark, now, arrived=force_home)
    if dry_run:
        return st
    dusk_no_place(cfg, st, now)
    write_state(cfg, st)
    if state != prev:
        log(f"presence: {prev} -> {state} ({reason})")
    switched = dusk_light(system, st, now) if want else False
    if state != prev:
        transition(cfg, system, st, prev, state, switched)
    if state != prev or want:
        write_state(cfg, st)
    return st


# ---- the command line -----------------------------------------------------------------------


def parse_until(text, now):
    """YYYY-MM-DD, "YYYY-MM-DD HH:MM", a weekday name (the next one) or "tomorrow", as epoch
    seconds. A bare date is the start of that day, local time."""
    word = text.strip().lower()
    today = local_dt(now).date()
    if word == "tomorrow":
        day = today + datetime.timedelta(days=1)
    elif word in WEEKDAYS or word in [d[:3] for d in WEEKDAYS]:
        target = [d[:3] for d in WEEKDAYS].index(word[:3])
        day = today + datetime.timedelta(days=(target - today.weekday() - 1) % 7 + 1)
    else:
        try:
            return datetime.datetime.fromisoformat(
                text.strip().replace("T", " ")
            ).timestamp()
        except ValueError:
            raise ValueError(f"cannot read a date from {text!r}") from None
    return datetime.datetime.combine(day, datetime.time()).timestamp()


def dusk_line(st, now, cfg):
    """One line about the evening lamp."""
    if not cfg.use_lamp:
        return "evening lamp: off (IRIS_PRESENCE_LAMP=0)"
    if not cfg.use_dusk:
        return "evening lamp: off (IRIS_PRESENCE_DUSK=0)"
    if not cfg.latlon:
        return "evening lamp: off (no place set)"
    if not is_dark(local_dt(now), cfg.latlon):
        return "evening lamp: waiting for sunset"
    if st.get("dusk_lit") is not None:
        return f"evening lamp: lit at {time.strftime('%H:%M', time.localtime(st['dusk_lit']))}"
    if st.get("dusk_tries", 0) >= DUSK_TRIES:
        return (
            "evening lamp: gave up for this evening (the lamp did not take the command)"
        )
    return "evening lamp: waiting for the phone on the home network"


def render_status(st, now, cfg=None):
    if not st.get("state"):
        return "unknown (no decision yet; the timer has not run)"
    lines = [
        f"{st['state']} since {fmt_ts(st.get('since'))}",
        f"reason: {st.get('reason', '')}",
    ]
    ov = st.get("override")
    if ov:
        lines.append(
            f"override: {ov['state']} until {fmt_ts(ov['until']) if ov.get('until') else 'cleared'}"
        )
    lines.append(
        f"last seen on the LAN: {fmt_ts(st.get('last_seen_lan'))}; "
        f"last voice: {fmt_ts(st.get('last_voice'))}"
    )
    lan_ip = st.get("phone_lan_ip")
    lines.append(
        f"phone Wi-Fi address learned at {lan_ip}"
        if lan_ip and st.get("phone_lan_mac")
        else "phone Wi-Fi address not learned yet (needs one ping answered on the LAN)"
    )
    age = now - st.get("checked", 0)
    note = " (STALE: the timer is not running)" if age > STALE_AFTER_S else ""
    lines.append(f"checked {fmt_age(age)} ago{note}")
    if cfg:
        lines.append(dusk_line(st, now, cfg))
    return "\n".join(lines)


def build_parser():
    parser = argparse.ArgumentParser(
        prog="iris-presence", description=__doc__.split("\n\n")[0]
    )
    sub = parser.add_subparsers(dest="cmd", required=True)
    tick_p = sub.add_parser("tick", help="decide now (the timer runs this)")
    tick_p.add_argument(
        "--dry-run", action="store_true", help="decide and print, write nothing"
    )
    status_p = sub.add_parser("status", help="print the decision and the reason")
    status_p.add_argument(
        "--json", action="store_true", help="print presence.json as is"
    )
    away_p = sub.add_parser("away", help="manual override: away until it expires")
    away_p.add_argument(
        "--until", help="a date (YYYY-MM-DD [HH:MM]), a weekday or tomorrow"
    )
    away_p.add_argument("--for", dest="for_days", type=int, help="N days from now")
    away_p.add_argument(
        "unit", nargs="?", choices=("day", "days"), help="after --for N"
    )
    sub.add_parser("home", help="'I'm back': clear the override, home now")
    sub.add_parser("auto", help="clear the override, decide from the signals")
    return parser


def override_end(args, now):
    """The end of an `away` override as epoch seconds from --until or --for, None for none."""
    if args.until and args.for_days is not None:
        raise ValueError("give --until or --for, not both")
    until = parse_until(args.until, now) if args.until else None
    if args.for_days is not None:
        until = now + args.for_days * 86400
    if until is not None and until <= now:
        raise ValueError("that time has passed")
    return until


def show_status(args, cfg, now):
    st = load_state(cfg)
    print(
        json.dumps(st, indent=2, sort_keys=True)
        if args.json
        else render_status(st, now, cfg)
    )
    return 0


def run_command(args, cfg, system):
    now = system.now()
    if args.cmd == "status":
        return show_status(args, cfg, now)
    until = override_end(args, now) if args.cmd == "away" else None
    if not cfg.phone:
        log("IRIS_PRESENCE_PHONE is not set (the phone's tailnet name); doing nothing")
        return 0
    with locked(cfg, wait=args.cmd != "tick") as free:
        if not free:
            log("another iris-presence run holds the lock; skipping this tick")
            return 0
        if args.cmd in ("away", "auto"):
            st = load_state(cfg)
            st["override"] = (
                {"state": "away", "until": until, "set": now}
                if args.cmd == "away"
                else None
            )
            write_state(cfg, st)
        done = tick(
            cfg,
            system,
            force_home=args.cmd == "home",
            dry_run=getattr(args, "dry_run", False),
        )
    print(
        f"{done['state']}: {done['reason']}"
        if args.cmd == "tick"
        else render_status(done, now, cfg)
    )
    return 0


def main(argv=None, env=None, system=None):
    env = os.environ if env is None else env
    env = dict(env)
    load_env_file(pathlib.Path.home() / ".config/iris/env", env)
    cfg = Config(env)
    args = build_parser().parse_args(argv)
    try:
        return run_command(args, cfg, system or System(cfg))
    except ValueError as err:
        print(f"iris-presence: {err}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
