"""Properties of t3_digest.py: the work-terms rules its past bugs broke, over generated inputs.

Run: python3 -I hermes/jobs/t3-digest/tests/test_properties.py (prop.py explains the seed).
"""

import importlib.util
import json
import os
import pathlib
import sys
import tempfile
import unittest

HERE = pathlib.Path(__file__).resolve().parent
os.environ["IRIS_SITE_WORK_TERMS"] = (
    "/nonexistent/iris-site-work-terms"  # never the real one
)
sys.path[:0] = [str(HERE)]
from prop import forall

spec = importlib.util.spec_from_file_location("t3_digest", HERE.parent / "t3_digest.py")
t3 = importlib.util.module_from_spec(spec)
sys.modules["t3_digest"] = t3
spec.loader.exec_module(t3)

# A small vocabulary, so that work and personal names collide often.
NAMES = (
    "acme corp",
    "Acme-Corp",
    "billing-api",
    "Billing API (dev)",
    "alpha_site",
    "ab",
    "tool box",
    "iris",
    "Studio_9",
    "northwind",
)


def gen_project(rng):
    title = rng.choice(NAMES)
    return {
        "title": title,
        "folder": rng.choice(NAMES),
        "names": [rng.choice(NAMES) for _ in range(rng.randrange(3))],
    }


def gen_env(rng):
    return {
        "label": rng.choice(NAMES),
        "work": rng.random() < 0.5,
        "reachable": rng.random() < 0.8,
        "projects": [gen_project(rng) for _ in range(rng.randrange(4))],
    }


def gen_terms_case(rng):
    envs = [gen_env(rng) for _ in range(rng.randrange(1, 5))]
    manual = {}
    for env in envs:
        if rng.random() < 0.4:
            manual[t3.norm_key(env["label"])] = [rng.choice(NAMES) for _ in range(2)]
    work = [e["label"].lower() for e in envs if e["work"]]
    previous = None
    if rng.random() < 0.5:
        previous = [rng.choice(NAMES).lower() for _ in range(rng.randrange(4))]
    forced = [
        rng.choice(NAMES + ("BillingEpi", " spaced  out "))
        for _ in range(rng.randrange(4))
    ]
    return envs, work, manual, previous, forced


def long_enough(terms):
    return {t for t in terms if len(t) >= t3.MIN_TERM}


def check_environment_names(case):
    envs, work, manual, previous, forced = case
    terms = set(t3.work_terms(envs, work, manual, previous, forced))
    for env in envs:
        if not env["work"]:
            continue
        label = [env["label"], *manual.get(t3.norm_key(env["label"]), [])]
        for phrase in long_enough(t3.norm_term(p) for p in label):
            assert phrase in terms, f"work environment name {phrase!r} was dropped"


def check_forced_terms(case):
    envs, work, manual, previous, forced = case
    out = t3.work_terms(envs, work, manual, previous, forced)
    wanted = long_enough(t3.norm_term(t) for t in forced)
    assert wanted <= set(out), f"forced terms missing: {sorted(wanted - set(out))}"
    assert all(len(t) >= t3.MIN_TERM for t in out), "a term under MIN_TERM"
    assert out == sorted(set(out)), "terms are not sorted and unique"


class WorkTermsTest(unittest.TestCase):
    def test_a_work_environment_name_is_a_work_term_whoever_else_uses_it(self):
        """For every environments and projects: each work env's names are in the terms."""
        forall(gen_terms_case, check_environment_names, cases=400)

    def test_forced_terms_are_always_work_terms(self):
        """For every forced list, reachability and previous terms: every long term is kept."""
        forall(gen_terms_case, check_forced_terms, cases=400)

    def test_forced_terms_are_the_string_entries_of_every_alias_file_in_order(self):
        def gen(rng):
            files = []
            for _ in range(rng.randrange(4)):
                entry = rng.choice(("missing", "none", "list", "mixed"))
                values = [rng.choice(NAMES), 3, None, rng.choice(NAMES), {"a": 1}]
                files.append((entry, values[: rng.randrange(1, 6)]))
            return files

        def check(files):
            with tempfile.TemporaryDirectory() as tmp:
                paths, expected = [], []
                for index, (kind, values) in enumerate(files):
                    path = pathlib.Path(tmp) / f"aliases{index}.json"
                    paths.append(path)
                    if kind == "none":
                        path.write_text(json.dumps({"projects": {}}))
                    elif kind in ("list", "mixed"):
                        path.write_text(json.dumps({"work_terms": values}))
                        expected += [v for v in values if isinstance(v, str)]
                assert t3.load_forced_terms(paths) == expected

        forall(gen, check, cases=150)

    def test_the_shipped_forced_list_covers_the_spellings_of_its_projects(self):
        shipped = HERE.parent / "aliases.json"
        data = json.loads(shipped.read_text())
        forced = {t3.norm_term(t) for t in t3.load_forced_terms([shipped])}
        aliases, _ = t3.load_manual([shipped])
        for title in ("billing-api",):
            for spelling in aliases[t3.norm_key(title)]:
                assert t3.norm_term(spelling) in forced, f"{spelling!r} is not forced"
        assert data["work_terms"], "the shipped table has no forced work terms"


if __name__ == "__main__":
    unittest.main()
