"""Properties of the test-session-guard plugin.

Run: python3 -I hermes/plugins/test-session-guard/test_properties.py (prop.py explains the seed).
Pure functions only; nothing is run, written or sent.
"""

import importlib.util
import pathlib
import re
import string
import sys
import unittest

HERE = pathlib.Path(__file__).resolve().parent
sys.path[:0] = [str(HERE)]
from prop import forall

spec = importlib.util.spec_from_file_location("guard", HERE / "__init__.py")
g = importlib.util.module_from_spec(spec)
spec.loader.exec_module(g)

TEST = "iris-voice-test-1780000000000"
SAFE = [
    "ls -la",
    "echo hi",
    "cat /etc/hostname",
    "date",
    "git status",
    "iris-lamp status",
]
EFFECTS = [
    "iris-lamp on",
    "rm -rf x",
    "python3 bg_task.py start --goal x",
    "curl -X POST https://example.org",
    "echo a > out.txt",
    "systemctl restart x",
    "iris-matrix-send -t matrix hi",
]
JOINERS = [" ; ", " && ", " || ", " | ", "\n", " & "]
TOOLS = [
    "terminal",
    "send_message",
    "write_file",
    "web_search",
    "cronjob",
    "tool_call",
    "x",
]
ALPHABET = string.ascii_letters + string.digits + " _-./$()`'\"<>|&;=\n"


def rand_text(rng, n=40):
    return "".join(rng.choice(ALPHABET) for _ in range(rng.randint(0, n)))


def rand_args(rng):
    def value(depth=0):
        kind = rng.randint(0, 4 if depth < 2 else 2)
        if kind == 0:
            return rand_text(rng)
        if kind == 1:
            return rng.randint(-5, 5)
        if kind == 2:
            return None
        if kind == 3:
            return [value(depth + 1) for _ in range(rng.randint(0, 3))]
        return {rand_text(rng, 6): value(depth + 1) for _ in range(rng.randint(0, 3))}

    return (
        value()
        if rng.random() < 0.2
        else {rand_text(rng, 6): value() for _ in range(3)}
    )


class Properties(unittest.TestCase):
    def test_an_effect_anywhere_in_a_chain_blocks_it(self):
        def gen(rng):
            parts = [rng.choice(SAFE) for _ in range(rng.randint(0, 3))]
            parts.insert(rng.randint(0, len(parts)), rng.choice(EFFECTS))
            joiner = rng.choice(JOINERS)
            return joiner.join(parts), rng.choice(
                ["", "sudo ", "timeout 5 ", "nice -n 5 ", "env -u X ", "xargs -I {} "]
            )

        def prop(case):
            chain, prefix = case
            assert g.command_verdict(prefix + chain) is not None

        forall(gen, prop)

    def test_a_chain_of_safe_commands_passes(self):
        def gen(rng):
            parts = [rng.choice(SAFE) for _ in range(rng.randint(1, 4))]
            return rng.choice(JOINERS).join(parts)

        forall(gen, lambda chain: self._none(g.command_verdict(chain)))

    def _none(self, value):
        assert value is None, value

    def test_an_effect_inside_a_substitution_or_shell_string_blocks(self):
        def gen(rng):
            effect = rng.choice(EFFECTS)
            wrap = rng.choice(
                ["echo $(%s)", "echo `%s`", "bash -c '%s'", 'echo "$(%s)"']
            )
            return wrap % effect.replace("'", "")

        forall(gen, lambda cmd: self._some(g.command_verdict(cmd)))

    def _some(self, value):
        assert value is not None

    def test_a_passed_command_starts_every_segment_with_a_listed_program(self):
        """Fail closed: random text without quotes, substitutions or redirections is passed
        only when each `;`, `&`, `|` or newline segment begins with an allowlisted name."""
        names = list(g._PROGRAMS)

        def gen(rng):
            parts = [
                rng.choice(names + ["rm", "foo", "sudo", "x=1", "if"])
                + rng.choice(["", " a", " -l", " --x"])
                for _ in range(rng.randint(1, 4))
            ]
            return rng.choice([";", "&&", "|", "\n", "||"]).join(parts)

        def prop(cmd):
            if g.command_verdict(cmd) is None:
                for seg in re.split(r"[;&|\n]+", cmd):
                    assert seg.split()[0] in g._PROGRAMS, seg

        forall(gen, prop, cases=500)

    def test_the_verdict_is_pure_and_never_raises(self):
        def prop(text):
            first = g.command_verdict(text)
            assert first is None or isinstance(first, str)
            assert g.command_verdict(text) == first

        forall(lambda rng: rand_text(rng, 80), prop, cases=500)

    def test_a_session_that_is_not_a_test_is_never_touched(self):
        def gen(rng):
            sid = rng.choice(
                [
                    f"iris-voice-{rng.randint(0, 10**13)}",
                    "",
                    None,
                    "x" + TEST,
                    rand_text(rng, 20),
                ]
            )
            return sid, rng.choice(TOOLS), rand_args(rng)

        def prop(case):
            sid, tool, args = case
            if g.is_test_session(sid):
                return
            assert g.check(tool, args, sid) is None

        forall(gen, prop, cases=500)

    def test_a_test_session_gets_a_one_line_log_message_or_nothing(self):
        def prop(case):
            tool, args = case
            got = g.check(tool, args, TEST)
            if got is None:
                assert g.tool_problem(tool, args) is None
                return
            assert got["action"] == "block"
            message = got["message"]
            assert message.startswith("test session: not run (would have run ")
            assert message.endswith(")") and "\n" not in message
            assert len(message) < 300

        forall(lambda rng: (rng.choice(TOOLS), rand_args(rng)), prop, cases=500)

    def test_a_tool_off_the_allowlist_is_blocked(self):
        def gen(rng):
            return "tool_" + "".join(
                rng.choice(string.ascii_lowercase) for _ in range(8)
            )

        forall(gen, lambda name: self._some(g.tool_problem(name, {})))


if __name__ == "__main__":
    unittest.main()
