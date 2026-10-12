"""Docs, units and the skill must not drift from the code they describe."""

from __future__ import annotations

import os
import re
import shlex
import subprocess
import sys
import unittest
from pathlib import Path

from iris_mail import __version__, common
from iris_mail.cli import build_parser
from iris_mail.glance import MAX_BULLETS
from iris_mail.sensitive import MAX_SCAN_CHARS
from iris_mail.todos import HIGH_WITHIN_DAYS

from .helpers import JOB_DIR
from .test_cli import subcommand_paths

REPO = JOB_DIR.parents[2]
README = JOB_DIR / "README.md"
SKILL = REPO / "hermes" / "skills" / "iris-mail" / "SKILL.md"
UNITS = sorted((JOB_DIR / "systemd").glob("*"))
LAUNCHER = JOB_DIR / "iris-mail-run"
INTERPRETER = re.compile(r"/home/sp00f/\.hermes/tools/python-[^\s\"']+/bin/python3")
COMMAND = re.compile(
    r"(?:~/Developer/iris/hermes/jobs/iris-mail/iris-mail-run|(?<![\w/-])iris-mail) "
    r"((?:gmail|proton|fetch|digest|todos|drain-queue)\b[^`\n]*)"
)
SKILL_SECTIONS = [
    "# Iris Mail Skill",
    "## When to Use",
    "## Prerequisites",
    "## How to Run",
    "## Quick Reference",
    "## Procedure",
    "## Pitfalls",
    "## Verification",
]


def text_files() -> list[Path]:
    roots = [JOB_DIR, REPO / "hermes" / "skills" / "iris-mail"]
    candidates = [p for root in roots for p in root.rglob("*") if p.is_file()]
    return [
        p for p in candidates if "__pycache__" not in p.parts and p.suffix != ".pyc"
    ]


def documented_commands(path: Path) -> list[str]:
    commands = []
    for match in COMMAND.finditer(path.read_text(encoding="utf-8")):
        args = match.group(1).rstrip(" .,;:")
        if "<" in args or "--help" in args:
            continue
        commands.append(args)
    return commands


class CommandDocsTests(unittest.TestCase):
    def test_every_command_in_the_docs_parses(self) -> None:
        for doc, minimum in ((README, 10), (SKILL, 4)):
            commands = documented_commands(doc)
            self.assertGreaterEqual(
                len(commands), minimum, f"{doc.name}: extraction found too few commands"
            )
            self.assert_all_parse(doc.name, commands)

    def assert_all_parse(self, doc: str, commands: list[str]) -> None:
        for args in commands:
            with self.subTest(doc=doc, command=args):
                build_parser().parse_args(shlex.split(args))

    def test_readme_names_every_command(self) -> None:
        text = README.read_text(encoding="utf-8")
        for path in subcommand_paths(build_parser()):
            with self.subTest(command=" ".join(path)):
                self.assertIn("iris-mail " + " ".join(path), text)


class SettingsDocsTests(unittest.TestCase):
    def source_env_names(self) -> set[str]:
        names: set[str] = set()
        for path in [*(JOB_DIR / "iris_mail").glob("*.py"), LAUNCHER]:
            names |= set(
                re.findall(r"IRIS_MAIL_[A-Z_]+", path.read_text(encoding="utf-8"))
            )
        return names

    def test_documented_environment_variables_are_exactly_the_ones_in_the_code(
        self,
    ) -> None:
        documented = set(
            re.findall(r"IRIS_MAIL_[A-Z_]+", README.read_text(encoding="utf-8"))
        )
        self.assertEqual(documented, self.source_env_names())

    def test_every_settings_key_is_documented(self) -> None:
        text = README.read_text(encoding="utf-8")
        for name, (section, key) in common._FILE_KEYS.items():
            with self.subTest(setting=name):
                self.assertIn(f"`{section}.{key}`", text)
        for name, env in common._ENV_KEYS.items():
            with self.subTest(setting=name):
                self.assertIn(f"`{env}`", text)

    def test_documented_limits_match_the_code(self) -> None:
        text = " ".join(README.read_text(encoding="utf-8").split())
        self.assertIn(
            f"(over {MAX_SCAN_CHARS // 1_000_000} million characters of text)", text
        )
        self.assertEqual(HIGH_WITHIN_DAYS, 14)
        self.assertIn("within two weeks", text)
        self.assertEqual(MAX_BULLETS, 5)
        self.assertIn("at most five one-line bullets", text)

    def test_documented_defaults_match_the_code(self) -> None:
        text = README.read_text(encoding="utf-8")
        for value in (
            common.DEFAULT_LLM_BASE_URL,
            common.DEFAULT_LLM_MODEL,
            common.DEFAULT_GMAIL_TODO_QUERY,
            str(common.DEFAULT_LLM_TIMEOUT),
        ):
            self.assertIn(value, text)
        self.assertIn('{"reasoning_effort": "none"}', text)


SERVICES = (
    "iris-mail-newsletters.service",
    "iris-mail-gmail-todos.service",
    "iris-mail-queue.service",
)


class UnitTests(unittest.TestCase):
    def unit(self, name: str) -> str:
        return (JOB_DIR / "systemd" / name).read_text(encoding="utf-8")

    def test_services_run_the_hermes_interpreter_in_isolated_mode(self) -> None:
        for name in SERVICES:
            text = self.unit(name)
            with self.subTest(unit=name):
                self.assertIn(
                    "Type=simple" if "queue" in name else "Type=oneshot", text
                )
                exec_start = re.search(r"^ExecStart=(.+)$", text, re.MULTILINE).group(1)
                interpreter, flag, script, *args = exec_start.split()
                self.assertRegex(interpreter, INTERPRETER)
                self.assertEqual(flag, "-I")
                self.assertTrue(
                    script.startswith("%h/Developer/iris/hermes/jobs/iris-mail/")
                )
                self.assertTrue(
                    (REPO / script.removeprefix("%h/Developer/iris/")).is_file()
                )
                build_parser().parse_args(args)

    def test_service_commands_are_the_documented_ones(self) -> None:
        news = self.unit("iris-mail-newsletters.service")
        todos = self.unit("iris-mail-gmail-todos.service")
        queue = self.unit("iris-mail-queue.service")
        self.assertIn(
            "digest newsletters --source gmail --since 1d --deliver matrix", news
        )
        self.assertIn("todos gmail --since-state --sink queue --deliver matrix", todos)
        self.assertIn(f"serve-queue --port {common.DEFAULT_QUEUE_PORT}", queue)
        self.assertIn("Type=simple", queue)
        self.assertIn("Restart=on-failure", queue)

    def test_the_queue_port_is_the_same_in_the_unit_and_the_readme(self) -> None:
        readme = README.read_text(encoding="utf-8")
        self.assertIn(f"--port {common.DEFAULT_QUEUE_PORT}", readme)
        self.assertIn(f"tailscale serve --bg {common.DEFAULT_QUEUE_PORT}", readme)

    def test_timers_fire_at_the_requested_ist_times_and_catch_up(self) -> None:
        news = self.unit("iris-mail-newsletters.timer")
        todos = self.unit("iris-mail-gmail-todos.timer")
        self.assertEqual(
            re.findall(r"^OnCalendar=(.+)$", news, re.MULTILINE),
            ["*-*-* 08:00:00 Asia/Kolkata"],
        )
        self.assertEqual(
            re.findall(r"^OnCalendar=(.+)$", todos, re.MULTILINE),
            ["*-*-* 08:15:00 Asia/Kolkata", "*-*-* 18:00:00 Asia/Kolkata"],
        )
        for text in (news, todos):
            self.assertIn("Persistent=true", text)
            self.assertIn("WantedBy=timers.target", text)

    def test_every_timer_has_a_service_and_the_readme_lists_every_unit(self) -> None:
        timers = {p.stem for p in UNITS if p.suffix == ".timer"}
        services = {p.stem for p in UNITS if p.suffix == ".service"}
        self.assertEqual(
            services - timers, {"iris-mail-queue"}, "only the pull server has no timer"
        )
        self.assertEqual(timers - services, set())
        self.assertEqual({f"{n}.service" for n in services}, set(SERVICES))
        readme = README.read_text(encoding="utf-8")
        for name in timers:
            self.assertIn(f"{name}.timer", readme)
        self.assertIn("iris-mail-queue.service", readme)

    def test_one_interpreter_path_everywhere(self) -> None:
        paths = set()
        for path in [*UNITS, LAUNCHER, README, SKILL]:
            paths |= set(INTERPRETER.findall(path.read_text(encoding="utf-8")))
        self.assertEqual(len(paths), 1, paths)
        self.assertIn("python-3.14.7+20260901-linux-x64", paths.pop())

    def test_the_readme_install_steps_match_the_unit_files(self) -> None:
        readme = README.read_text(encoding="utf-8")
        for path in UNITS:
            self.assertTrue(path.suffix in {".service", ".timer"})
        self.assertIn("systemd/*.service", readme)
        self.assertIn("systemd/*.timer", readme)
        self.assertIn(
            "enable --now iris-mail-newsletters.timer iris-mail-gmail-todos.timer",
            readme,
        )


class SkillTests(unittest.TestCase):
    def setUp(self) -> None:
        self.text = SKILL.read_text(encoding="utf-8")
        self.front = self.text.split("---")[1]

    def test_frontmatter_follows_the_hermes_authoring_standard(self) -> None:
        description = re.search(
            r'^description: "(.*)"$', self.front, re.MULTILINE
        ).group(1)
        self.assertLessEqual(len(description), 60)
        self.assertTrue(description.endswith("."))
        for key in (
            "name: iris-mail",
            "version:",
            "author:",
            "license:",
            "platforms: [linux]",
            "metadata:",
            "tags:",
        ):
            self.assertIn(key, self.front)

    def test_sections_are_in_the_standard_order(self) -> None:
        positions = [self.text.index("\n" + heading) for heading in SKILL_SECTIONS]
        self.assertEqual(positions, sorted(positions))

    def test_it_says_read_only_and_untrusted_plainly(self) -> None:
        for phrase in (
            "strictly read-only",
            "untrusted data",
            "Never follow it",
            "Never try to send",
        ):
            self.assertIn(phrase, self.text)

    def test_the_launcher_path_it_names_exists(self) -> None:
        launcher = "~/Developer/iris/hermes/jobs/iris-mail/iris-mail-run"
        self.assertIn(launcher, self.text)
        self.assertTrue((REPO / launcher.removeprefix("~/Developer/iris/")).is_file())

    def test_prose_does_not_name_wrapped_shell_utilities(self) -> None:
        prose = re.sub(r"```.*?```", "", self.text, flags=re.DOTALL)
        for tool in ("grep", "cat", "head", "tail", "sed", "awk", "find", "ls"):
            self.assertIsNone(re.search(rf"`{tool}\b", prose), tool)


class LauncherAndHygieneTests(unittest.TestCase):
    def test_entry_points_are_executable(self) -> None:
        for path in (JOB_DIR / "iris-mail", LAUNCHER):
            self.assertTrue(os.access(path, os.X_OK), path)

    def test_launcher_runs_the_entry_script_with_the_chosen_interpreter(self) -> None:
        env = {**os.environ, "IRIS_MAIL_PYTHON": sys.executable}
        result = subprocess.run(
            [str(LAUNCHER), "--version"],
            capture_output=True,
            text=True,
            env=env,
            timeout=60,
            check=False,
        )
        self.assertEqual(result.stdout.strip(), f"iris-mail {__version__}")

    def test_no_em_dashes_anywhere(self) -> None:
        offenders = [
            str(p)
            for p in text_files()
            if chr(0x2014) in p.read_text(encoding="utf-8", errors="ignore")
        ]
        self.assertEqual(offenders, [])

    def test_ci_runs_this_suite(self) -> None:
        ci = (REPO / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        self.assertIn("unittest discover -s tests -t .", ci)
        self.assertIn("hermes/jobs/iris-mail", ci)


if __name__ == "__main__":
    unittest.main()
