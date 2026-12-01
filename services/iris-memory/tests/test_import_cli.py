"""Seed and Hermes import (dry run first, read-only source) and the command line."""

import contextlib
import hashlib
import importlib
import io
import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path[:0] = [
    str(Path(__file__).resolve().parent),
    str(Path(__file__).resolve().parent.parent),
]
from iris_memory.importer import (
    SEED_FILE,
    apply_plan,
    plan_hermes,
    plan_seed,
)
from support import MemoryCase

USER = "**Name:** Sam\n§\n**Timezone:** IST\n§\nThe owner's wifi password is hunter2hunter2.\n"
INDEX = "Index, kept short: detail lives in the topic files.\n§\nTopics: **Who** → `USER.md`.\n§\nStanding rule: ask before installing.\n"
TOPIC = (
    "# Title\n\n_intro_\n\n## Goals\n- learn rust\n- ship things\n\n## Huge\n"
    + "x " * 3000
    + "\n"
)


class HermesFixture(MemoryCase):
    def setUp(self):
        super().setUp()
        self.src = self.dir / "hermes-memories"
        self.src.mkdir()
        for name, text in (
            ("USER.md", USER),
            ("MEMORY.md", INDEX),
            ("MEMORY_CAREER.md", TOPIC),
            ("DASHBOARD.md", "## Week\n- x\n"),
            ("MEMORY.md.bak.pre-trim", "§\nold\n"),
        ):
            (self.src / name).write_text(text)

    def digest(self):
        return {
            p.name: hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(self.src.iterdir())
        }


class HermesImportTest(HermesFixture):
    def test_dry_run_plans_without_writing_and_source_is_untouched(self):
        before = self.digest()
        plan = plan_hermes(self.memory, str(self.src))
        self.assertEqual(self.digest(), before)
        self.assertEqual(self.store.list_facts(), [])
        by_name = {p.name: p for p in plan}
        self.assertEqual(by_name["user-name"].status, "create")
        self.assertEqual(by_name["user-name"].type, "user")
        self.assertEqual(by_name["user-timezone"].status, "create")
        self.assertEqual(by_name["memory-career-goals"].type, "project")
        skipped = {p.reason for p in plan if p.status == "skip"}
        self.assertTrue(any("sensitive" in r for r in skipped))
        self.assertTrue(any("index pointer" in r for r in skipped))
        self.assertTrue(any("longer than" in r for r in skipped))
        self.assertTrue(any("weekly tracker" in r for r in skipped))
        self.assertFalse([p for p in plan if "hunter2" in p.body])
        self.assertNotIn("MEMORY.md.bak.pre-trim", " ".join(p.source for p in plan))

    def test_apply_writes_only_creates_and_a_second_run_is_all_skips(self):
        plan = plan_hermes(self.memory, str(self.src))
        written = apply_plan(self.memory, plan)
        self.assertEqual(written, len([p for p in plan if p.status == "create"]))
        self.assertEqual(len(self.store.list_facts()), written)
        again = plan_hermes(self.memory, str(self.src))
        self.assertFalse([p for p in again if p.status == "create"])

    def test_missing_directory_is_an_empty_plan(self):
        self.assertEqual(plan_hermes(self.memory, str(self.dir / "nope")), [])


class SeedTest(MemoryCase):
    def test_seed_file_is_valid_and_has_the_owner_stated_facts(self):
        entries = json.loads(SEED_FILE.read_text(encoding="utf-8"))
        names = {e["name"] for e in entries}
        self.assertEqual(len(names), len(entries))
        text = " ".join(e["description"] + " " + e["body"] for e in entries).lower()
        for needle in (
            "r255 g126 b30",
            "brightness 100",
            "work t3 environment",
            "matrix",
            "spoken yes",
            "lives alone",
            "music",
            "lights",
            "never spoken out of the blue",
            "install",
        ):
            self.assertIn(needle, text, needle)
        plan = plan_seed(self.memory)
        self.assertEqual([p.status for p in plan], ["create"] * len(entries))
        self.assertEqual(self.store.list_facts(), [])  # a plan writes nothing
        apply_plan(self.memory, plan)
        self.assertEqual(len(self.store.list_facts()), len(entries))
        self.assertTrue(all(p.status == "skip" for p in plan_seed(self.memory)))
        # the rule about work content is a personal fact: it must reach personal prompts
        self.assertEqual(self.store.list_facts(scopes=("work",)), [])

    def test_seed_facts_lead_the_profile(self):
        apply_plan(self.memory, plan_seed(self.memory))
        lines = self.memory.profile().splitlines()
        self.assertTrue(all(line.startswith("- [preference]") for line in lines[1:6]))

    def test_no_em_dash_in_the_seed_file(self):
        self.assertNotIn(chr(0x2014), SEED_FILE.read_text(encoding="utf-8"))


class CliTest(HermesFixture):
    def setUp(self):
        super().setUp()
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
        self.cli = importlib.import_module("iris_memory_cli")
        self.db = str(self.dir / "cli" / "m.db")

    def run_cli(self, *argv, expect=0):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = self.cli.main(["--db", self.db, "--no-semantic", *argv])
        self.assertEqual(code, expect, err.getvalue())
        return out.getvalue(), err.getvalue()

    def test_flow(self):
        self.run_cli(
            "remember",
            "--type",
            "device",
            "--name",
            "lamp",
            "--description",
            "the lamp",
            "--body",
            "warm look",
        )
        self.assertIn("the lamp", self.run_cli("profile")[0])
        self.assertIn("warm look", self.run_cli("recall", "lamp")[0])
        self.run_cli("recall", "zebra", expect=1)
        self.run_cli(
            "log",
            "--origin",
            "voice",
            "--said",
            "lamp on",
            "--reply",
            "done",
            "--actions",
            '[{"skill":"lamp"}]',
        )
        self.assertIn("lamp on", self.run_cli("episodes")[0])
        self.assertIn("lamp on", self.run_cli("episodes", "--query", "lamp")[0])
        self.assertIn("# Iris memory", self.run_cli("export")[0])
        out_file = self.dir / "export.md"
        self.run_cli("export", "--out", str(out_file))
        self.assertEqual(os.stat(out_file).st_mode & 0o777, 0o600)
        self.assertIn("warm look", out_file.read_text())
        self.run_cli("forget", "999", expect=1)
        self.run_cli("forget", "1")

    def remember_lamp(self):
        self.run_cli(
            "remember",
            *("--type", "device", "--name", "lamp"),
            *("--description", "the lamp", "--body", "warm look"),
        )

    def test_export_over_a_readable_file_replaces_it_privately(self):
        self.remember_lamp()
        out_file = self.dir / "export.md"
        out_file.write_text("old export")
        os.chmod(out_file, 0o644)
        before = os.stat(out_file).st_ino
        self.run_cli("export", "--out", str(out_file))
        self.assertEqual(os.stat(out_file).st_mode & 0o777, 0o600)
        self.assertIn("warm look", out_file.read_text())
        self.assertNotEqual(os.stat(out_file).st_ino, before)  # replaced, not rewritten
        self.assertEqual([p.name for p in self.dir.glob("*export*")], ["export.md"])

    def test_a_failed_export_leaves_the_old_file_and_no_temp_file(self):
        self.remember_lamp()
        out_file = self.dir / "export.md"
        out_file.write_text("old export")
        with mock.patch.object(
            self.cli.os, "replace", side_effect=OSError("disk full")
        ):
            _, err = self.run_cli("export", "--out", str(out_file), expect=1)
        self.assertIn("disk full", err)
        self.assertEqual(out_file.read_text(), "old export")
        self.assertEqual([p.name for p in self.dir.glob("*export*")], ["export.md"])

    def test_refusals_exit_1_with_a_message(self):
        _, err = self.run_cli(
            "remember",
            "--type",
            "user",
            "--name",
            "x",
            "--description",
            "d",
            "--body",
            "the password is hunter2hunter2",
            expect=1,
        )
        self.assertIn("sensitive", err)
        self.assertNotIn("hunter2", err)
        self.run_cli(
            "log", "--origin", "voice", "--said", "x", "--actions", "{}", expect=1
        )

    def test_seed_and_import_are_dry_runs_until_apply(self):
        out, _ = self.run_cli("seed")
        self.assertIn("dry run", out)
        self.assertEqual(
            self.run_cli("profile")[0].splitlines()[0].split("(")[1][:7], "0 facts"
        )
        self.run_cli("seed", "--apply")
        out, _ = self.run_cli("import-hermes", "--dir", str(self.src))
        self.assertIn("dry run", out)
        before = self.digest()
        self.run_cli("import-hermes", "--dir", str(self.src), "--apply")
        self.assertEqual(self.digest(), before)
        self.assertIn("user-name", self.run_cli("recall", "name")[0])

    def test_distill_with_the_model_down_is_a_clear_failure(self):
        os.environ["IRIS_MEMORY_MODEL_URL"] = "http://127.0.0.1:9/v1/chat/completions"
        os.environ["IRIS_MEMORY_ANTHROPIC_KEY_FILE"] = "/nonexistent/key"
        self.addCleanup(os.environ.pop, "IRIS_MEMORY_MODEL_URL")
        self.addCleanup(os.environ.pop, "IRIS_MEMORY_ANTHROPIC_KEY_FILE")
        self.run_cli(
            "log", "--origin", "voice", "--said", "hello there", "--reply", "hi"
        )
        _, err = self.run_cli("distill", expect=1)
        self.assertIn("model queue unavailable", err)

    def test_summarise_with_nothing_to_summarise(self):
        self.assertIn(
            "no exchanges", self.run_cli("summarise", "--date", "2020-01-01")[0]
        )


if __name__ == "__main__":
    unittest.main()
