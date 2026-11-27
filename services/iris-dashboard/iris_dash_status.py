"""What the Overview tab shows: unit states, presence, lamp, now playing, mic, model, corpus.

Each source is one read-only command or file; a source that fails shows as unavailable and
never breaks the rest. No environment, key or token file is ever read.
"""

import json
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import iris_dash_controls as controls
import iris_dash_stats as stats
from iris_dash_core import Cache, clean_line, run

UNIT_PATTERNS = ["iris*", "hermes*", "soloist*", "cua*", "t3-*"]
SHOW_PROPS = "Id,ActiveState,SubState,ActiveEnterTimestamp,NRestarts,NextElapseUSecRealtime,LastTriggerUSec,Type,Result"
PRESENCE_FIELDS = ("state", "reason", "since", "checked", "last_voice", "last_seen_lan")
_cache = Cache(5)
_mic_cache = Cache(15)
_AT = re.compile(r"^@(\d+)$")


def unix_time(value):
    """Seconds from systemd's `--timestamp=unix` value ("@1795766284"), else None."""
    m = _AT.match(value or "")
    return int(m.group(1)) if m else None


def classify_unit(active, sub, result, kind):
    """(state, label): ok, bad, warn or idle, with a short word for the page."""
    if active == "failed":
        return "bad", "failed"
    if active == "active" and sub in ("running", "waiting", "exited", "listening"):
        return "ok", sub
    if active in ("activating", "reloading", "deactivating") or sub == "auto-restart":
        return "warn", sub or active
    if active == "inactive":
        return "idle", "idle" if kind != "timer" else "stopped"
    return "warn", f"{active} {sub}".strip()


def parse_show(text):
    """A list of property dicts from `systemctl show` output (blocks split by blank lines)."""
    blocks = []
    for block in text.split("\n\n"):
        props = dict(
            line.partition("=")[::2] for line in block.splitlines() if "=" in line
        )
        if props:
            blocks.append(props)
    return blocks


def units():
    """The iris, hermes, soloist, cua and t3 services and timers."""
    r = run(
        [
            "systemctl",
            "--user",
            "list-units",
            "--all",
            "--plain",
            "--no-legend",
            "--type=service,timer",
            *UNIT_PATTERNS,
        ],
        timeout=6,
    )
    if not r.ok:
        return {
            "available": False,
            "error": clean_line(r.err or "systemctl failed"),
            "items": [],
        }
    names = sorted({line.split()[0] for line in r.out.splitlines() if line.strip()})
    if not names:
        return {"available": True, "items": []}
    s = run(
        ["systemctl", "--user", "show", "--timestamp=unix", "-p", SHOW_PROPS, *names],
        timeout=8,
    )
    items = []
    for props in parse_show(s.out if s.ok else ""):
        name = props.get("Id", "")
        kind = "timer" if name.endswith(".timer") else "service"
        state, label = classify_unit(
            props.get("ActiveState", ""),
            props.get("SubState", ""),
            props.get("Result"),
            kind,
        )
        items.append(
            {
                "name": name,
                "kind": kind,
                "state": state,
                "label": label,
                "since": unix_time(props.get("ActiveEnterTimestamp")),
                "next": unix_time(props.get("NextElapseUSecRealtime")),
                "last": unix_time(props.get("LastTriggerUSec")),
                "restarts": int(props["NRestarts"])
                if props.get("NRestarts", "").isdigit()
                else None,
            }
        )
    return {"available": True, "items": items}


def _presence_field(value):
    """A number or a short cleaned string, else None."""
    if isinstance(value, int | float) and not isinstance(value, bool):
        return value
    return clean_line(value)[:120] if isinstance(value, str) else None


def presence():
    """presence.json when the presence feature is installed, else a not-installed marker."""
    path = Path(
        os.path.expanduser(
            os.environ.get("IRIS_DASH_PRESENCE_FILE")
            or "~/.local/share/iris/presence.json"
        )
    )
    try:
        data = json.loads(path.read_text())
    except OSError:
        return {"installed": False}
    except ValueError:
        return {"installed": True, "error": "presence.json is not valid JSON"}
    data = data if isinstance(data, dict) else {}
    fields = {k: _presence_field(data.get(k)) for k in PRESENCE_FIELDS}
    return {
        "installed": True,
        "fields": {k: v for k, v in fields.items() if v is not None},
    }


def lamp():
    r = run(["iris-lamp", "status"], timeout=4)
    if not r.ok:
        return {
            "available": False,
            "error": clean_line(r.err or r.out or "iris-lamp status failed")[:120],
        }
    lines = [clean_line(x) for x in r.out.splitlines() if x.strip()]
    link = next(
        (x.split(":", 1)[1].strip() for x in lines if x.startswith("lamp link:")), None
    )
    state = next((x for x in lines if not x.startswith("lamp link:")), "")
    return {"available": True, "state": state, "link": link}


def _name(obj):
    ident = (obj or {}).get("identity") or {}
    return ident.get("name") if isinstance(ident.get("name"), str) else None


def _artist(decorations):
    """The first creator's name from a track's decorations, or None."""
    creators = decorations.get("creators")
    first = creators[0] if isinstance(creators, list) and creators else None
    entity = first.get("entity") if isinstance(first, dict) else None
    return _name(entity.get("decorations")) if isinstance(entity, dict) else None


def _number(value, kinds):
    return value if isinstance(value, kinds) and not isinstance(value, bool) else None


def now_playing():
    r = run(["soloist", "ctl", "now", "--json"], timeout=4)
    try:
        data = json.loads(r.out) if r.ok else None
    except ValueError:
        data = None
    if not isinstance(data, dict):
        return {"available": False}
    dec = (data.get("item") or {}).get("decorations") or {}
    pos = data.get("position") or {}
    return {
        "available": True,
        "status": data.get("status"),
        "title": _name(dec),
        "artist": _artist(dec),
        "volume": _number(data.get("volume"), int | float),
        "position_ms": _number(pos.get("position_ms"), int),
        "active": bool(data.get("is_active")),
    }


def mic():
    """ok or silent from the last MIC SILENT / MIC OK line of the listener, last 24 h."""

    def fetch():
        r = run(
            [
                "journalctl",
                "--user",
                "-u",
                "iris-listen",
                "--since",
                "24 hours ago",
                "-g",
                r"MIC (SILENT|OK)",
                "-o",
                "short-iso",
                "--no-pager",
            ],
            timeout=10,
        )
        if not r.ok and r.code != 1:
            return {"available": False}
        last = None
        for ts, msg in stats.parse_journal(r.out):
            body = re.sub(r"^t=[\d.]+ ", "", msg)
            if body.startswith("MIC SILENT"):
                last = ("silent", ts)
            elif body.startswith("MIC OK"):
                last = ("ok", ts)
        if last is None:
            return {"available": True, "state": "ok", "since": None}
        return {"available": True, "state": last[0], "since": int(last[1].timestamp())}

    return _mic_cache.get("mic", fetch)


def _cmdline(pid):
    """The argument list of process `pid`, [] when it is gone or unreadable."""
    try:
        raw = Path(f"/proc/{int(pid)}/cmdline").read_bytes()
    except (OSError, ValueError):
        return []
    return [a.decode(errors="replace") for a in raw.split(b"\0") if a]


def speech_model():
    """The speech model directory name from the running iris-listen's own arguments."""
    cg = run(
        ["systemctl", "--user", "show", "iris-listen", "-p", "ControlGroup", "--value"],
        timeout=4,
    )
    group = cg.out.strip()
    if not cg.ok or not group.startswith("/"):
        return None
    try:
        pids = Path("/sys/fs/cgroup" + group, "cgroup.procs").read_text().split()
    except OSError:
        return None
    for args in map(_cmdline, pids):
        if args and os.path.basename(args[0]) == "iris-listen" and len(args) > 3:
            return os.path.basename(args[3].rstrip("/"))
    return None


def corpus():
    clips, seconds = stats.corpus_today()
    return {
        "clips_today": clips,
        "seconds_today": seconds,
        "paused": controls.corpus_pause_file().exists(),
    }


def _result(future):
    try:
        return future.result(timeout=30)
    except Exception as e:  # noqa: BLE001  one broken source must not blank the page
        return {"available": False, "error": type(e).__name__}


def collect():
    """Everything on the Overview tab; sources run side by side."""
    jobs = {
        "units": units,
        "presence": presence,
        "lamp": lamp,
        "now_playing": now_playing,
        "mic": mic,
        "model": speech_model,
        "corpus": corpus,
    }
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = {k: pool.submit(fn) for k, fn in jobs.items()}
        out = {key: _result(fut) for key, fut in futures.items()}
    out["generated"] = int(time.time())
    return out


def overview():
    return _cache.get("overview", collect)


def reset_caches():
    _cache.clear()
    _mic_cache.clear()
