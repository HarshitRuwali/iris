"""Open infra alerts: the latest unresolved items of the "Homelab Alerts" room.

No read path into that room exists without a new secret: the alerts arrive in Matrix from
the Grafana alerting webhook relay, the Hermes gateway holds the only Matrix session and its
store is encrypted, and Grafana's own API needs a token. So this skill reads through a small
reader interface, `latest(limit) -> list of dict`, and the default reader reads a JSON file
that something else keeps current (IRIS_ALERTS_FILE, default <data dir>/context/alerts.json):

    {"generated_at": "2026-11-26T16:05:17Z",
     "alerts": [{"at": "2026-11-26T15:58:00Z", "state": "firing", "severity": "critical",
                 "summary": "disk 91% on ubuntu-dev"}]}

With no file the skill says plainly that alerts are not wired in. What is needed to wire
them is in README.md ("Infra alerts")."""

import json
import pathlib

from ..core import Result
from ._text import clip

NAME = "alerts"
DESCRIPTION = "Open infra alerts from the homelab monitoring: what is firing right now."
ARGS = {
    "type": "object",
    "properties": {"limit": {"type": "integer", "minimum": 1, "maximum": 10}},
}
SPOKEN_MAX = 3
NOT_WIRED = "Infra alerts are not wired in yet: nothing writes the alerts file I read."


class FileAlerts:
    """The default reader: the alerts file. `latest` raises FileNotFoundError when there
    is none, and ValueError or TypeError when it is not the format above."""

    def __init__(self, path):
        self.path = pathlib.Path(path)

    def latest(self, limit):
        data = json.loads(self.path.read_text())
        items = data["alerts"]
        if not isinstance(items, list):
            raise TypeError("alerts is not a list")
        return [a for a in items if isinstance(a, dict)][:limit]


def reader_for(ctx):
    if ctx.alerts is not None:
        return ctx.alerts
    path = ctx.env.get("IRIS_ALERTS_FILE") or ctx.data_dir / "context" / "alerts.json"
    return FileAlerts(path)


def run(args, ctx):
    try:
        items = reader_for(ctx).latest(args.get("limit", 10))
    except FileNotFoundError:
        return Result(NOT_WIRED)
    except (OSError, ValueError, KeyError, TypeError):
        return Result("I could not read the alerts file.")
    firing = [a for a in items if str(a.get("state", "firing")).lower() != "resolved"]
    if not firing:
        return Result("No infra alerts are open.")
    said = [clip(a.get("summary") or a.get("name") or "an alert", 100) for a in firing]
    more = len(said) - SPOKEN_MAX
    text = f"{len(said)} open infra alert{'s' if len(said) != 1 else ''}: " + "; ".join(
        said[:SPOKEN_MAX]
    )
    return Result(text + (f"; and {more} more." if more > 0 else "."))
