#!/usr/bin/env python3
"""One Spotify track or artist by name, or the user's playlists, through Hermes's own
spotify plugin.

    iris_spotify_search.py <words of the name>
    iris_spotify_search.py --artist <words of the name>
    iris_spotify_search.py --playlists

Prints one JSON line, {"uri", "name", "artist"} for the best track match (with --artist:
the best artist, its name in both "name" and "artist") or {} when Spotify found nothing,
and exits 0. With --playlists it prints one JSON line, [{"name", "uri"}, ...], every playlist
of the current user (paged until the total), in Spotify's order. Any failure (no login, no network, the plugin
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
import re
import sys

# Results asked for: Spotify ranks a bare title differently with limit 1 ("feel it still"
# came back as another song) than with a few, and best_track prefers an exact title.
SEARCH_LIMIT = 5
HERMES_HOME = pathlib.Path(os.environ.get("HERMES_HOME") or "~/.hermes").expanduser()


def plain(name):
    """A title for comparing: lower case, no " - Remaster" style suffix, no brackets, no
    punctuation."""
    name = re.sub(r"\s+-\s+.*$|\(.*?\)|\[.*?\]", " ", name.lower())
    return " ".join(re.sub(r"[^\w\s]", " ", name).split())


def result_items(result, kind):
    """The non-empty `kind` ("tracks", "artists") items of a spotify_search result (a JSON
    string or dict). A tool error raises ValueError, a result of the wrong shape TypeError."""
    data = json.loads(result) if isinstance(result, str) else result
    if not isinstance(data, dict):
        raise TypeError("unexpected search result")
    if data.get("error"):
        raise ValueError(str(data["error"]))
    return [item for item in (data.get(kind) or {}).get("items") or [] if item]


def best_track(result, query=""):
    """The best track of a spotify_search result, as the line this prints, or {} when there
    is none: the first whose title is the query (Spotify can rank another song first for a
    bare title), else the first. Raises like result_items."""
    items = result_items(result, "tracks")
    if not items:
        return {}
    want = plain(query)
    track = next(
        (t for t in items if want and plain(t.get("name", "")) == want), items[0]
    )
    artists = [a.get("name", "") for a in track.get("artists") or []]
    return {
        "uri": track["uri"],
        "name": track.get("name", ""),
        "artist": ", ".join(a for a in artists[:2] if a),
    }


def best_artist(result):
    """The first artist of a spotify_search result, as the line this prints, or {}. Raises
    like result_items."""
    items = result_items(result, "artists")
    if not items:
        return {}
    name = items[0].get("name", "")
    return {"uri": items[0]["uri"], "name": name, "artist": name}


PLAYLIST_PAGE = 50  # playlists asked for per page (Spotify's largest)
PLAYLIST_PAGES_MAX = 40  # a stop for a total that never ends


def playlist_page(result):
    """(entries, total) of one `spotify_playlists` list result (a JSON string or dict, the
    payload possibly wrapped in "result"): (entries, total, size): entries are {"name", "uri"} of the non-empty
    items with both. A tool error raises ValueError, a result of the wrong shape TypeError."""
    data = json.loads(result) if isinstance(result, str) else result
    if not isinstance(data, dict):
        raise TypeError("unexpected playlists result")
    if data.get("error"):
        raise ValueError(str(data["error"]))
    inner = data.get("result")
    if isinstance(inner, str):
        inner = json.loads(inner)
    page = inner if isinstance(inner, dict) else data
    items = page.get("items")
    if not isinstance(items, list):
        raise TypeError("unexpected playlists result")
    found = [
        {"name": str(i["name"]), "uri": i["uri"]}
        for i in items
        if isinstance(i, dict) and i.get("name") is not None and i.get("uri")
    ]
    total = page.get("total")
    return found, total if isinstance(total, int) else None, len(items)


def all_playlists(fetch):
    """Every playlist: `fetch(offset)` returns one page's result, paged until the total (or
    an empty page). Raises like playlist_page."""
    out, offset = [], 0
    for _ in range(PLAYLIST_PAGES_MAX):
        found, total, size = playlist_page(fetch(offset))
        out += found
        offset += size
        if size == 0 or (total is not None and offset >= total):
            break
    return out


def main(argv):
    args = argv[1:]
    if args == ["--playlists"]:
        return playlists_main()
    artist = bool(args) and args[0] == "--artist"
    query = " ".join(args[1:] if artist else args).split()
    if not query:
        sys.exit(
            "usage: iris_spotify_search.py [--artist] <words of the name>"
            " | iris_spotify_search.py --playlists"
        )
    sys.path[:0] = [str(HERMES_HOME / "plugins"), str(HERMES_HOME / "hermes-agent")]
    try:
        from spotify import (
            spotify_tools,  # Hermes's plugin: its login store, its refresh
        )
    except ImportError as e:
        sys.exit(f"Hermes spotify plugin not importable: {e}")
    raw = spotify_tools._handle_spotify_search(  # the tool's own handler
        {
            "query": " ".join(query),
            "types": ["artist" if artist else "track"],
            "limit": SEARCH_LIMIT,
        }
    )
    try:
        print(
            json.dumps(best_artist(raw) if artist else best_track(raw, " ".join(query)))
        )
    except (ValueError, TypeError) as e:
        sys.exit(f"spotify search failed: {e}")


def playlists_main():
    sys.path[:0] = [str(HERMES_HOME / "plugins"), str(HERMES_HOME / "hermes-agent")]
    try:
        from spotify import spotify_tools
    except ImportError as e:
        sys.exit(f"Hermes spotify plugin not importable: {e}")
    try:
        found = all_playlists(
            lambda offset: spotify_tools._handle_spotify_playlists(
                {"action": "list", "limit": PLAYLIST_PAGE, "offset": offset}
            )
        )
    except (ValueError, TypeError) as e:
        sys.exit(f"spotify playlists failed: {e}")
    print(json.dumps(found))


if __name__ == "__main__":
    main(sys.argv)
