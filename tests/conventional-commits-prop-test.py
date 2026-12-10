#!/usr/bin/env python3
"""Properties of tests/conventional-commits.sh over generated titles and commit histories.

For every title, with or without control characters: exit 0 exactly when the cleaned title is
a Conventional Commit (or a Revert), and nothing printed carries a control character, so a
carriage return cannot start a second workflow command. For every history built in a
throwaway repo (merge commits and subjects with control characters included): --commits warns
about exactly the non-conventional non-merge commits, exits 0, and an unreadable range exits 2
with a message instead of passing. Run: python3 -I tests/conventional-commits-prop-test.py
"""

import os
import pathlib
import re
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "tests")]
from prop import forall

SCRIPT = ROOT / "tests/conventional-commits.sh"
TYPES = (
    "feat",
    "fix",
    "perf",
    "refactor",
    "docs",
    "test",
    "build",
    "ci",
    "chore",
    "style",
    "revert",
)
SCOPES = ("", "(fleet)", "(a.b/c-d)", "(Fleet)", "()", "(x y)", "(-x)")
DESCRIPTIONS = (
    "handle a missing key",
    " leading space",
    "",
    "x",
    "100% done",
    "::error::y",
)
CONTROLS = ("\r", "\t", "\x1b", "\x7f", "\x01")
TITLE_ENV = {"PATH": os.environ["PATH"], "LC_ALL": "C.UTF-8"}
VALID = re.compile(r"^(" + "|".join(TYPES) + r")(\([a-z0-9][a-z0-9._/-]*\))?!?: [^ ].*")


def oracle(title):
    clean = "".join(c for c in title if ord(c) > 31 and ord(c) != 127)
    return bool(VALID.match(clean)) or clean.startswith('Revert "')


def gen_title(rng):
    if rng.random() < 0.15:
        return rng.choice(('Revert "feat: x"', "Revert it", 'Revert "'))
    title = (
        rng.choice(TYPES + ("Feat", "update", "A4-S3"))
        + rng.choice(SCOPES)
        + rng.choice(("", "", "!"))
        + rng.choice((": ", ":", " "))
        + rng.choice(DESCRIPTIONS)
    )
    for _ in range(rng.choice((0, 0, 1, 2))):
        title = (
            title[: (cut := rng.randrange(len(title) + 1))]
            + rng.choice(CONTROLS)
            + title[cut:]
        )
    return title.replace("\n", "")


def check_title(title):
    done = subprocess.run(
        [str(SCRIPT), "--title", title],
        capture_output=True,
        text=True,
        env=TITLE_ENV,
        timeout=30,
        check=False,
    )
    assert done.returncode == (0 if oracle(title) else 1), (
        done.returncode,
        done.stderr,
    )
    shown = done.stdout + done.stderr
    assert not re.search(r"[\x00-\x09\x0b-\x1f\x7f]", shown), (
        "a control character was printed"
    )
    assert shown.count("\n") == (0 if done.returncode == 0 else 1), (
        "the output is not one line"
    )
    if done.returncode == 1:
        clean = "".join(c for c in title if ord(c) > 31 and ord(c) != 127)
        assert f'"{clean}"' in shown


def git(cwd, *args, stdin=None):
    env = {
        **os.environ,
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@t",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@t",
    }
    done = subprocess.run(
        ["git", *args],
        cwd=cwd,
        input=stdin,
        capture_output=True,
        text=True,
        env=env,
        check=True,
    )
    return done.stdout.strip()


def gen_history(rng):
    return [
        (gen_title(rng) if rng.random() < 0.7 else "plain subject", rng.random() < 0.2)
        for _ in range(rng.randrange(1, 7))
    ], rng.random() < 0.25


def check_history(case):
    commits, bad_range = case
    with tempfile.TemporaryDirectory() as tmp:
        git(tmp, "init", "-q")
        tree = git(tmp, "hash-object", "-t", "tree", "-w", "/dev/null")
        base = git(tmp, "commit-tree", tree, stdin="base\n")
        head, merged_in, expected_bad = base, None, 0
        for subject, as_merge in commits:
            parents = ["-p", head] + (
                ["-p", merged_in] if as_merge and merged_in else []
            )
            merged_in = head if merged_in is None else merged_in
            head = git(tmp, "commit-tree", tree, *parents, stdin=subject + "\n")
            if not (as_merge and len(parents) == 4):
                clean = "".join(c for c in subject if ord(c) > 31 and ord(c) != 127)
                expected_bad += 0 if oracle(clean) else 1
        target = "no-such-ref" if bad_range else head
        done = subprocess.run(
            [str(SCRIPT), "--commits", base, target],
            cwd=tmp,
            capture_output=True,
            text=True,
            env={
                **TITLE_ENV,
                "GIT_CONFIG_GLOBAL": "/dev/null",
                "GIT_CONFIG_NOSYSTEM": "1",
            },
            timeout=60,
            check=False,
        )
        shown = done.stdout + done.stderr
        assert not re.search(r"[\x00-\x09\x0b-\x1f\x7f]", shown.replace("\n", "")), (
            "a control character was printed"
        )
        if bad_range:
            assert done.returncode == 2 and "none were checked" in shown, (
                done.returncode,
                shown,
            )
            return
        assert done.returncode == 0, shown
        assert shown.count("::warning ") == expected_bad, (shown, expected_bad)
        for line in shown.splitlines():
            if line.startswith("::warning "):
                assert not re.search(r"%(?!25)", line.split("::", 2)[2]), (
                    f"unescaped % in a workflow command: {line}"
                )


class ConventionalCommitsTest(unittest.TestCase):
    def test_a_title_passes_exactly_when_its_cleaned_form_matches_and_nothing_unclean_is_printed(
        self,
    ):
        """For every title with or without control characters: exit status and output rules."""
        forall(gen_title, check_title, cases=120)

    def test_commits_warns_about_exactly_the_bad_non_merge_commits_and_an_unreadable_range_is_exit_2(
        self,
    ):
        """For every generated history: warning count, exit 0, no control characters, exit 2 on a bad range."""
        forall(gen_history, check_history, cases=14)


if __name__ == "__main__":
    unittest.main()
