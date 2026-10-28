"""Run: python3 -I services/iris-voice-relay/tests/test_spotify_search.py (from the repo root).

The pickers of iris_spotify_search.py on made-up search results: an exact title wins over
Spotify's first result, the first result otherwise, artists, empty results and errors. No
network and no Hermes: only the pure functions are imported.
"""

import importlib.util
import json
import pathlib

HERE = pathlib.Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("search", HERE / "iris_spotify_search.py")
search = importlib.util.module_from_spec(spec)
spec.loader.exec_module(search)


def check(ok, what):
    if not ok:
        raise SystemExit(f"FAIL {what}")


def track(name, artist, n):
    return {"uri": f"spotify:track:{n}", "name": name, "artists": [{"name": artist}]}


def tracks(*items):
    return json.dumps({"tracks": {"items": list(items)}})


def test_an_exact_title_wins():
    result = tracks(
        track("Pumped Up Kicks", "Foster The People", 1),
        track("Feel It Still - Remastered", "Portugal. The Man", 2),
    )
    got = search.best_track(result, "feel it still")
    check(got["uri"] == "spotify:track:2", f"exact title not chosen: {got}")
    check(got["artist"] == "Portugal. The Man", f"{got}")


def test_the_first_result_otherwise():
    result = tracks(
        track("Love Story", "Taylor Swift", 1), track("Love Story", "Indila", 2)
    )
    got = search.best_track(result, "love story by taylor swift")
    check(got["uri"] == "spotify:track:1", f"first result not chosen: {got}")
    check(search.best_track(result)["uri"] == "spotify:track:1", "no query: the first")


def raises(kind, fn, *args):
    """True when fn(*args) raises `kind`."""
    try:
        fn(*args)
    except kind:
        return True
    return False


def test_empty_and_errors():
    check(search.best_track(tracks(), "x") == {}, "empty result")
    check(
        search.best_track(json.dumps({"tracks": {"items": [None]}}), "x") == {}, "nulls"
    )
    error = json.dumps({"error": "no login"})
    check(raises(ValueError, search.best_track, error, "x"), "a tool error raises")
    check(raises(TypeError, search.best_track, "[]", "x"), "a wrong shape raises")
    check(raises(ValueError, search.best_artist, error), "an artist error raises")


def test_artist():
    result = json.dumps(
        {"artists": {"items": [{"uri": "spotify:artist:9", "name": "Queen"}]}}
    )
    check(
        search.best_artist(result)
        == {"uri": "spotify:artist:9", "name": "Queen", "artist": "Queen"},
        "artist line",
    )
    check(search.best_artist(json.dumps({"artists": {"items": []}})) == {}, "no artist")


def test_plain():
    check(search.plain("Feel It Still - 2017 Remaster") == "feel it still", "suffix")
    check(search.plain("Love Story (Taylor's Version)") == "love story", "brackets")


test_an_exact_title_wins()
test_the_first_result_otherwise()
test_empty_and_errors()
test_artist()
test_plain()
print("ok: the Spotify search pickers (exact title, first result, artists, errors)")
