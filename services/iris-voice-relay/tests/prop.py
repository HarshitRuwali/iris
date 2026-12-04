"""A small property-test helper for the relay tests: standard library only, no hypothesis.

Not named test_*.py, so the test runner does not run it; the test_prop_*.py files import it.

    import prop

    prop.forall(gen, check_one, cases=200, name="what the rule says")

`gen(rng)` builds one input from a seeded `random.Random`. `check_one(x)` passes when it
returns None or True and fails when it returns False or a string (the reason), raises
AssertionError, or raises anything else (a crash is a failure too). On a failure `forall`
shrinks the input (strings and lists lose elements while the property still fails; tuples
are shrunk one component at a time) and exits with a line naming the seed, the case index
and the smallest failing input, so the run can be repeated.

The seed is fixed so that CI is deterministic. To explore other seeds locally:

    IRIS_PROP_SEED=123 python3 -I services/iris-voice-relay/tests/test_prop_intents.py
    IRIS_PROP_CASES_X=10 python3 -I ...         # ten times the cases of every property

Each property gets its own stream, derived from the seed and the property's name, so adding
a property never moves another one's inputs.
"""

import os
import random

DEFAULT_SEED = 20261204
SHRINK_STEPS = 400  # bound on candidate inputs tried while shrinking one failure


def base_seed():
    """The seed of this run: IRIS_PROP_SEED when it is an integer, else DEFAULT_SEED."""
    raw = os.environ.get("IRIS_PROP_SEED", "")
    return int(raw) if raw.strip().lstrip("-").isdigit() else DEFAULT_SEED


def scaled(cases):
    """`cases` times IRIS_PROP_CASES_X (a whole number, default 1)."""
    raw = os.environ.get("IRIS_PROP_CASES_X", "1")
    return cases * (int(raw) if raw.isdigit() and int(raw) > 0 else 1)


def rng_for(name, seed=None):
    """A random.Random for property `name`: the same stream for the same seed and name."""
    return random.Random(f"{base_seed() if seed is None else seed}:{name}")


def verdict(prop, value):
    """None when `prop(value)` passes, else a short reason for the failure."""
    try:
        out = prop(value)
    except AssertionError as e:
        return f"AssertionError: {e}" if str(e) else "AssertionError"
    except SystemExit as e:  # the tests' own check() exits with "FAIL ..."
        return str(e.code)
    except Exception as e:  # noqa: BLE001  # a crash is a failure of the property
        return f"{type(e).__name__}: {e}"
    if out is None or out is True:
        return None
    return out if isinstance(out, str) else "returned False"


def chunks(n):
    """Chunk sizes for dropping elements: n/2, n/4, ..., 1."""
    size = max(1, n // 2)
    while size >= 1:
        yield size
        if size == 1:
            return
        size //= 2


def drop_runs(seq):
    """Candidates that are `seq` (a str or list) without one run of elements."""
    for size in chunks(len(seq)):
        for at in range(0, len(seq), size):
            yield seq[:at] + seq[at + size :]


def candidates(value):
    """Simpler inputs than `value`, simplest first: a str loses runs of words, then runs of
    characters; a list loses runs of items (its items are atoms); a tuple is shrunk one
    component at a time."""
    if isinstance(value, str):
        parts = value.split(" ")
        if len(parts) > 1:
            yield from (" ".join(c) for c in drop_runs(parts) if c != parts)
        yield from (c for c in drop_runs(value) if c != value)
    elif isinstance(value, list):
        yield from (c for c in drop_runs(value) if c != value)
    elif isinstance(value, tuple):
        for i, item in enumerate(value):
            for c in candidates(item):
                yield value[:i] + (c,) + value[i + 1 :]


def shrink(prop, value):
    """The smallest input found that still fails `prop`, trying at most SHRINK_STEPS."""
    steps, progress = 0, True
    while progress and steps < SHRINK_STEPS:
        progress = False
        for c in candidates(value):
            steps += 1
            if verdict(prop, c) is not None:
                value, progress = c, True
                break
            if steps >= SHRINK_STEPS:
                break
    return value


def forall(gen, prop, cases=200, seed=None, name="property", shrinks=True):
    """Check `prop` on `cases` inputs from `gen(rng)`; exit with a FAIL line on the first
    failure, after shrinking it (unless `shrinks` is False: an input that is a fixed
    record, not a list or a string). `prop` must pass on any shrunk input it does not
    apply to, so shrinking stays inside the class it tests. Returns the cases run."""
    rng = rng_for(name, seed)
    used = base_seed() if seed is None else seed
    total = scaled(cases)
    for i in range(total):
        value = gen(rng)
        why = verdict(prop, value)
        if why is not None:
            small = shrink(prop, value) if shrinks else value
            again = verdict(prop, small) or why
            raise SystemExit(
                f"FAIL {name}: seed={used} case={i} reason={again} input={small!r}"
            )
    return total


def words(rng, vocab, low=1, high=6):
    """Between `low` and `high` words of `vocab`, joined by one space."""
    return " ".join(rng.choice(vocab) for _ in range(rng.randint(low, high)))


def sample(rng, items, low=0, high=None):
    """A list of `low`..`high` items chosen with repetition from `items`."""
    top = len(items) if high is None else high
    return [rng.choice(items) for _ in range(rng.randint(low, top))]


def interleavings(rng, queues):
    """One random merge of the lists in `queues` that keeps each list's own order: a
    deterministic schedule to drive fakes with, in place of a thread race."""
    left = [list(q) for q in queues if q]
    out = []
    while left:
        q = rng.choice(left)
        out.append(q.pop(0))
        left = [x for x in left if x]
    return out


def run_all(namespace, label):
    """Run every test_* function of `namespace` in name order, then print "<label>: ok".
    IRIS_PROP_ONLY=<text> runs only the tests whose name holds the text (to look at one)."""
    only = os.environ.get("IRIS_PROP_ONLY", "")
    for name in sorted(namespace):
        fn = namespace[name]
        if name.startswith("test_") and callable(fn) and only in name:
            fn()
    print(f"{label}: ok")
