"""Properties of what the relay and the morning brief write to disk.
Run: python3 -I services/iris-voice-relay/tests/test_prop_files.py (from the repo root).

  the spool is shared         write_announce never replaces a file another writer put in the
                              spool, however the writers interleave, publishes the first free
                              millisecond name at or after the one asked for, and leaves no
                              temporary file behind, even when the publish fails
  the call file says it all   CallMode.start returns the end time it wrote, so the time
                              announced is the time stored, for any clock

The "other writers" are the test's own, run in a generated order by a hook on os.link: no
thread, no sleep.
"""

import importlib.util
import json
import os
import pathlib
import sys
import tempfile
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import prop
from speaker_guard import guard_speaker

guard_speaker()  # before the relay loads: no test may reach the desk speaker


def load(name):
    spec = importlib.util.spec_from_file_location(
        name, pathlib.Path(__file__).resolve().parent.parent / (name + ".py")
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


m = load("iris_voice_relay")
morning = load("iris_morning")
m.log = lambda msg: None
BASE_MS = 1_700_000_000_000
OTHER = '{"announce": "someone else\'s"}'


# ---- the spool: another writer's file is never replaced ----------------------------------
def gen_spool_run(rng):
    """(names taken before, calls): each call is (offset asked, offsets another writer takes
    just before the publish, whether the publish fails, whether a second writer of this
    process publishes in the same millisecond while the first is mid-publish)."""
    taken = sorted(set(prop.sample(rng, list(range(8)), 0, 5)))
    calls = []
    for _ in range(rng.randint(1, 5)):
        racers = sorted(set(prop.sample(rng, list(range(14)), 0, 3)))
        calls.append(
            (rng.randint(0, 9), racers, rng.random() < 0.1, rng.random() < 0.3)
        )
    return taken, calls


class Racer:
    """os.link wrapped: just before the publish, the call's racers take their names (a file
    that appears after any exists() check), and a call can be told to fail."""

    def __init__(self, spool):
        self.spool, self.real = spool, os.link
        self.racers, self.fail, self.sources = [], False, set()
        self.nested, self.ask, self.written = False, 0, {}

    def __call__(self, src, dst, *args, **kwargs):
        self.sources.add(pathlib.Path(src).name)
        for off in self.racers:
            other = self.spool / f"{BASE_MS + off}.json"
            if (
                not other.exists()
            ):  # another writer takes a free name, never a taken one
                other.write_text(OTHER)
                self.written[other.name] = OTHER
        self.racers = []
        if (
            self.nested
        ):  # a second writer of this process, same millisecond, mid-publish
            self.nested = False
            twin = morning.write_announce(self.spool, "twin", now_ms=BASE_MS + self.ask)
            self.written[twin.name] = twin.read_text()
        if self.fail:
            raise PermissionError("no link here")
        return self.real(src, dst, *args, **kwargs)


def publish_one(spool, racer, i, call, mine):
    """Make call `i` against the spool (the racer plays the other writers); the problem
    found, or None. The file it published goes into `mine`."""
    ask, racers, fail, nested = call
    racer.racers, racer.fail, racer.ask = list(racers), fail, ask
    racer.nested = nested and not fail
    before = {p.name for p in spool.iterdir() if not p.name.startswith(".")}
    try:
        path = morning.write_announce(spool, f"brief {i}", now_ms=BASE_MS + ask)
    except PermissionError:
        if fail:
            return None  # the publish failed on purpose: nothing was published
        raise
    racer.fail = False
    if path.name in before | set(racer.written):
        return f"call {i} published {path.name} over another writer's file"
    mine[path.name] = f"brief {i}"
    first_free = int(path.stem) - BASE_MS
    taken_now = {p.name for p in spool.iterdir()}
    if any(f"{BASE_MS + k}.json" not in taken_now for k in range(ask, first_free)):
        return f"call {i} skipped a free name before {path.name}"
    if first_free < ask:
        return f"call {i}: {path.name} is earlier than asked"
    return None


def spool_left_over(spool, racer, mine):
    """The problem with what the spool holds after every call, or None."""
    files = {p.name: p.read_text() for p in spool.iterdir()}
    temporary = sorted(n for n in files if n.startswith("."))
    if temporary:
        return f"a temporary file is left: {temporary}"
    for name, said in mine.items():
        if json.loads(files[name]) != {"announce": said}:
            return f"{name} holds {files[name]!r}, not {said!r}"
    for name, body in files.items():
        if name not in mine and body != racer.written.get(name, OTHER):
            return f"another writer's {name} was replaced by {body!r}"
    foreign = sorted(n for n in racer.sources if not n.startswith(f".{os.getpid()}-"))
    return f"temporary names not of this process: {foreign}" if foreign else None


def spool_is_never_overwritten(run):
    taken, calls = run
    with tempfile.TemporaryDirectory(prefix="iris-prop-spool-") as tmp:
        spool = pathlib.Path(tmp) / "spool"
        spool.mkdir()
        for off in taken:
            (spool / f"{BASE_MS + off}.json").write_text(OTHER)
        racer, mine = Racer(spool), {}
        os.link = racer
        try:
            problems = (
                publish_one(spool, racer, i, c, mine) for i, c in enumerate(calls)
            )
            found = next((x for x in problems if x), None)
        finally:
            os.link = racer.real
        return found or spool_left_over(spool, racer, mine)


def test_the_announce_file_never_replaces_another_writers_file():
    prop.forall(
        gen_spool_run,
        spool_is_never_overwritten,
        cases=300,
        name="write_announce never replaces a file another writer put in the spool",
    )


# ---- the call file holds the end time that is announced ---------------------------------
class Clock:
    """The `time` module with time() pinned: only CallMode.start reads it here."""

    def __init__(self, now):
        self.now = now

    def time(self):
        return self.now

    def __getattr__(self, name):
        return getattr(time, name)


def gen_clock(rng):
    """(clock, minutes): a whole minute plus a fraction, most near the rounding edge."""
    minute = 1_700_000_000 // 60 * 60 + 60 * rng.randint(0, 5000)
    frac = rng.choice([0.0, 0.49, 0.5, 0.51, 0.6, 0.99, rng.random()])
    return (minute - rng.choice([0, 0.4, 0.5, 0.6, 1.5]) + frac, rng.randint(1, 120))


def call_file_holds_what_start_returns(case):
    now, minutes = case
    m.CALL.unlink(missing_ok=True)
    real, m.time = m.time, Clock(now)
    try:
        until = m.CallMode(object()).start(minutes)
    finally:
        m.time = real
    stored = float(m.CALL.read_text())
    if until != stored:
        return f"start returned {until!r}, the file holds {stored!r}"
    shown = time.strftime("%H:%M", time.localtime(until))
    kept = time.strftime("%H:%M", time.localtime(stored))
    return shown == kept or f"announced {shown}, stored {kept}"


def test_the_call_end_time_announced_is_the_one_stored():
    prop.forall(
        gen_clock,
        call_file_holds_what_start_returns,
        cases=400,
        name="the call end time announced is the one in the call file",
        shrinks=False,
    )


m.CALL = pathlib.Path(tempfile.mkdtemp(prefix="iris-prop-call-")) / ".call"

prop.run_all(globals(), "test_prop_files")
m.CALL.unlink(missing_ok=True)
