#!/usr/bin/env python3
"""One Spotify track by name, through Hermes's own spotify plugin.

    iris_spotify_search.py <words of the name>

Prints one JSON line, {"uri", "name", "artist"} for the best track match or {} when
Spotify found nothing, and exits 0. Any failure (no login, no network, the plugin
changed) goes to stderr with exit 1. The relay's local fast path runs this for
"play <name>" so a song starts without a Hermes run, then hands the URI to `soloist ctl
play`; when this fails the request goes to Hermes, which has the same tools.

Run it with Hermes's own Python (the relay finds it in ~/.hermes/installs/*/facts.json,
or HERMES_PYTHON): the plugin needs Hermes's packages and its login store, and it
refreshes the token under the plugin's own lock, so no token is copied or stored here.
HERMES_HOME (default ~/.hermes) is where Hermes keeps its plugins and state.
"""

import json
import os
import pathlib
import sys

HERMES_HOME = pathlib.Path(os.environ.get("HERMES_HOME") or "~/.hermes").expanduser()


def best_track(result):
    """The first track of a spotify_search result (a JSON string or dict), as the line
    this prints, or {} when there is none. A tool error raises ValueError, a result of
    the wrong shape TypeError."""
    data = json.loads(result) if isinstance(result, str) else result
    if not isinstance(data, dict):
        raise TypeError("unexpected search result")
    if data.get("error"):
        raise ValueError(str(data["error"]))
    items = (data.get("tracks") or {}).get("items") or []
    if not items:
        return {}
    track = items[0]
    artists = [a.get("name", "") for a in track.get("artists") or []]
    return {
        "uri": track["uri"],
        "name": track.get("name", ""),
        "artist": ", ".join(a for a in artists[:2] if a),
    }


def main(argv):
    query = " ".join(argv[1:]).split()
    if not query:
        sys.exit("usage: iris_spotify_search.py <words of the name>")
    sys.path[:0] = [str(HERMES_HOME / "plugins"), str(HERMES_HOME / "hermes-agent")]
    try:
        from spotify import (
            spotify_tools,  # Hermes's plugin: its login store, its refresh
        )
    except ImportError as e:
        sys.exit(f"Hermes spotify plugin not importable: {e}")
    raw = spotify_tools._handle_spotify_search(  # the tool's own handler
        {"query": " ".join(query), "types": ["track"], "limit": 1}
    )
    try:
        print(json.dumps(best_track(raw)))
    except (ValueError, TypeError) as e:
        sys.exit(f"spotify search failed: {e}")


if __name__ == "__main__":
    main(sys.argv)
