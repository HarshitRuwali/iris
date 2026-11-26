"""The launcher resolves Hermes's Python at run time; install.sh copies, links and never enables unasked."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from iris_mail import __version__

from .helpers import JOB_DIR, IsolatedCase, write_stub

LAUNCHER = JOB_DIR / "iris-mail-run"
INSTALL = JOB_DIR / "install.sh"
PY_ECHO = '#!/bin/sh\necho "PY=$0"\nfor a in "$@"; do echo "ARG=$a"; done\n'


def python_stub(path: Path, body: str = PY_ECHO) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)
    return path


class LauncherCase(IsolatedCase):
    def setUp(self) -> None:
        super().setUp()
        self.home = self.tmp / "home"
        self.tools = self.home / ".hermes" / "tools"
        self.tools.mkdir(parents=True)

    def run_launcher(
        self, *args: str, launcher: Path = LAUNCHER, **extra_env: str
    ) -> subprocess.CompletedProcess[str]:
        env = {"PATH": os.environ["PATH"], "HOME": str(self.home), **extra_env}
        return subprocess.run(
            [str(launcher), *args],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )

    def managed(self, version: str) -> Path:
        return python_stub(
            self.tools / f"python-{version}-linux-x64" / "bin" / "python3"
        )

    def chosen(self, result: subprocess.CompletedProcess[str]) -> str:
        return next(
            line[3:] for line in result.stdout.splitlines() if line.startswith("PY=")
        )


class LauncherTests(LauncherCase):
    def test_the_newest_managed_python_wins_by_version_not_by_text_order(self) -> None:
        self.managed("3.9.1+20250101")
        self.managed("3.14.7+20260901")
        newest = self.managed("3.14.10+20261101")
        result = self.run_launcher("--version")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.chosen(result), str(newest))
        args = [line for line in result.stdout.splitlines() if line.startswith("ARG=")]
        self.assertEqual(
            args,
            ["ARG=-I", f"ARG={JOB_DIR}/iris-mail", "ARG=--version"],
            "isolated mode, entry script, user args",
        )

    def test_incomplete_installs_are_skipped(self) -> None:
        good = self.managed("3.14.7+20260901")
        (self.tools / "python-3.99.0-linux-x64" / "bin").mkdir(
            parents=True
        )  # no python3 at all
        broken = self.tools / "python-3.98.0-linux-x64" / "bin" / "python3"
        python_stub(broken)
        broken.chmod(0o644)  # present but not executable
        self.assertEqual(self.chosen(self.run_launcher()), str(good))

    def test_a_python_upgrade_is_picked_up_without_touching_anything_else(self) -> None:
        old = self.managed("3.14.7+20260901")
        self.assertEqual(self.chosen(self.run_launcher()), str(old))
        new = self.managed("3.15.0+20261201")
        self.assertEqual(self.chosen(self.run_launcher()), str(new))

    def test_it_works_through_a_symlink_like_the_installed_one(self) -> None:
        self.managed("3.14.7+20260901")
        link = self.home / ".local" / "bin" / "iris-mail"
        link.parent.mkdir(parents=True)
        link.symlink_to(LAUNCHER)
        result = self.run_launcher("fetch", launcher=link)
        self.assertIn(f"ARG={JOB_DIR}/iris-mail", result.stdout)

    def test_hermes_home_is_honoured(self) -> None:
        other = self.tmp / "elsewhere"
        stub = python_stub(
            other / "tools" / "python-3.14.7+x-linux-x64" / "bin" / "python3"
        )
        self.assertEqual(
            self.chosen(self.run_launcher(HERMES_HOME=str(other))), str(stub)
        )

    def test_override_wins_over_everything(self) -> None:
        self.managed("3.14.7+20260901")
        chosen = python_stub(self.tmp / "mine" / "python3")
        self.assertEqual(
            self.chosen(self.run_launcher(IRIS_MAIL_PYTHON=str(chosen))), str(chosen)
        )


class LauncherFallbackTests(LauncherCase):
    def hermes_wrapper(self, text: str) -> Path:
        path = self.home / ".hermes" / "hermes-agent" / ".hermes" / "bin" / "hermes"
        path.parent.mkdir(parents=True)
        path.write_text(text, encoding="utf-8")
        path.chmod(0o755)
        return path

    def test_falls_back_to_the_interpreter_in_the_hermes_launcher_exec_line(
        self,
    ) -> None:
        py = python_stub(self.tmp / "elsewhere" / "python3")
        self.hermes_wrapper(
            f"#!/bin/sh\nexec {py} -I -c 'import os, re, sys\nprint(1)' \"$@\"\n"
        )
        self.assertEqual(self.chosen(self.run_launcher()), str(py))

    def test_falls_back_to_a_python_shebang(self) -> None:
        py = python_stub(self.tmp / "elsewhere" / "python3")
        self.hermes_wrapper(f"#!{py} -I\nprint(1)\n")
        self.assertEqual(self.chosen(self.run_launcher()), str(py))

    def test_a_plain_sh_shebang_is_not_mistaken_for_an_interpreter(self) -> None:
        self.hermes_wrapper("#!/bin/sh\necho hello\n")
        result = self.run_launcher()
        self.assertEqual(result.returncode, 127)

    def test_managed_python_is_preferred_over_the_fallback(self) -> None:
        managed = self.managed_python()
        py = python_stub(self.tmp / "elsewhere" / "python3")
        self.hermes_wrapper(f"#!/bin/sh\nexec {py} -I -c 'x'\n")
        self.assertEqual(self.chosen(self.run_launcher()), str(managed))

    def managed_python(self) -> Path:
        return python_stub(
            self.tools / "python-3.14.7+20260901-linux-x64" / "bin" / "python3"
        )

    def test_a_fallback_that_points_nowhere_is_an_error(self) -> None:
        self.hermes_wrapper("#!/bin/sh\nexec /nonexistent/python3 -I -c 'x'\n")
        self.assertEqual(self.run_launcher().returncode, 127)


class LauncherFailureTests(LauncherCase):
    def test_nothing_found_stops_with_a_clear_message(self) -> None:
        result = self.run_launcher("--version")
        self.assertEqual(result.returncode, 127)
        self.assertEqual(result.stdout, "")
        for expected in (
            "cannot find Hermes's managed Python",
            "python-*/bin/python3",
            "hermes-agent/.hermes/bin/hermes",
            "IRIS_MAIL_PYTHON",
        ):
            self.assertIn(expected, result.stderr)

    def test_it_runs_the_real_cli_under_a_resolved_interpreter(self) -> None:
        real = self.tools / "python-3.14.7+20260901-linux-x64" / "bin" / "python3"
        real.parent.mkdir(parents=True)
        real.symlink_to(sys.executable)
        result = self.run_launcher("--version")
        self.assertEqual(
            (result.returncode, result.stdout.strip()),
            (0, f"iris-mail {__version__}"),
            result.stderr,
        )


# ---- install.sh ------------------------------------------------------------------------

STUBS = {
    "systemctl": 'echo "systemctl $*" >> "$STUB_LOG"\n',
    "systemd-analyze": 'echo "systemd-analyze $*" >> "$STUB_LOG"\nexit "${STUB_VERIFY_RC:-0}"\n',
    "loginctl": "echo yes\n",
}


def managed_files() -> list[str]:
    """Every file install.sh manages, as paths relative to the home directory."""
    share = ".local/share/iris-mail"
    modules = sorted(p.name for p in (JOB_DIR / "iris_mail").glob("*.py"))
    unit_files = sorted(p.name for p in (JOB_DIR / "systemd").iterdir())
    return (
        [f"{share}/iris-mail", f"{share}/iris-mail-run", ".local/bin/iris-mail"]
        + [f"{share}/iris_mail/{m}" for m in modules]
        + [f".config/systemd/user/{u}" for u in unit_files]
    )


class InstallCase(IsolatedCase):
    def setUp(self) -> None:
        super().setUp()
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.stubs = self.tmp / "stubs"
        for name, body in STUBS.items():
            write_stub(self.stubs, name, body)
        self.log = self.tmp / "stub.log"
        self.log.write_text("")
        self.scratch = (
            self.tmp / "scratch"
        )  # TMPDIR: must be empty again after every run
        self.scratch.mkdir()

    def env(self, **extra: str) -> dict[str, str]:
        return {
            "PATH": f"{self.stubs}:{os.environ['PATH']}",
            "HOME": str(self.home),
            "STUB_LOG": str(self.log),
            "TMPDIR": str(self.scratch),
            **extra,
        }

    def install(self, *flags: str, **extra: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(INSTALL), *flags],
            env=self.env(**extra),
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )

    def calls(self) -> list[str]:
        return self.log.read_text().splitlines()

    def snapshot(self) -> dict[str, int]:
        return {
            rel: (self.home / rel).lstat().st_mtime_ns
            for rel in managed_files()
            if (self.home / rel).exists() or (self.home / rel).is_symlink()
        }


class InstallTests(InstallCase):
    def test_first_install_copies_links_and_reloads_but_enables_nothing(self) -> None:
        result = self.install()
        self.assertEqual(result.returncode, 0, result.stderr)
        files = managed_files()
        for rel in files:
            self.assertTrue(
                (self.home / rel).exists() or (self.home / rel).is_symlink(), rel
            )
        share = self.home / ".local" / "share" / "iris-mail"
        for module in (JOB_DIR / "iris_mail").glob("*.py"):
            self.assertEqual(
                (share / "iris_mail" / module.name).read_bytes(), module.read_bytes()
            )
        link = self.home / ".local" / "bin" / "iris-mail"
        self.assertEqual(os.readlink(link), str(share / "iris-mail-run"))
        modes = {rel: (self.home / rel).stat().st_mode & 0o777 for rel in files}
        self.assertEqual(modes[".local/share/iris-mail/iris-mail"], 0o755)
        self.assertEqual(modes[".local/share/iris-mail/iris-mail-run"], 0o755)
        self.assertEqual(modes[".config/systemd/user/iris-mail-queue.service"], 0o644)
        calls = self.calls()
        self.assertIn("systemctl --user daemon-reload", calls)
        self.assertTrue(
            any(
                c.startswith("systemd-analyze --user verify")
                and "iris-mail-queue.service" in c
                for c in calls
            )
        )
        self.assertFalse(
            [c for c in calls if " enable" in c], "nothing may be enabled unasked"
        )
        self.assertIn(f"done: {len(files)} changed, 0 already current", result.stdout)

    def test_the_installed_launcher_runs_the_installed_package(self) -> None:
        self.install()
        tools = (
            self.home / ".hermes" / "tools" / "python-3.14.7+20260901-linux-x64" / "bin"
        )
        tools.mkdir(parents=True)
        (tools / "python3").symlink_to(sys.executable)
        result = subprocess.run(
            [str(self.home / ".local" / "bin" / "iris-mail"), "--version"],
            env={"PATH": os.environ["PATH"], "HOME": str(self.home)},
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        self.assertEqual(
            (result.returncode, result.stdout.strip()),
            (0, f"iris-mail {__version__}"),
            result.stderr,
        )

    def test_a_second_run_changes_nothing(self) -> None:
        self.install()
        before = self.snapshot()
        self.log.write_text("")
        again = self.install()
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertIn(
            f"done: 0 changed, {len(managed_files())} already current", again.stdout
        )
        self.assertNotIn("copied", again.stdout)
        self.assertEqual(self.snapshot(), before, "a file was rewritten")
        self.assertFalse([c for c in self.calls() if " enable" in c])

    def test_drift_is_repaired_and_reported(self) -> None:
        self.install()
        share = self.home / ".local" / "share" / "iris-mail"
        (share / "iris_mail" / "cli.py").write_text("tampered\n")
        (
            self.home / ".config" / "systemd" / "user" / "iris-mail-queue.service"
        ).unlink()
        (share / "iris-mail-run").chmod(0o644)
        result = self.install()
        self.assertIn("done: 3 changed", result.stdout)
        self.assertEqual(
            (share / "iris_mail" / "cli.py").read_bytes(),
            (JOB_DIR / "iris_mail" / "cli.py").read_bytes(),
        )
        self.assertEqual((share / "iris-mail-run").stat().st_mode & 0o777, 0o755)
        self.assertTrue(
            (
                self.home / ".config" / "systemd" / "user" / "iris-mail-queue.service"
            ).exists()
        )

    def test_modules_this_version_no_longer_ships_are_removed(self) -> None:
        self.install()
        package = self.home / ".local" / "share" / "iris-mail" / "iris_mail"
        (package / "retired_module.py").write_text("x = 1\n")
        (package / "__pycache__").mkdir()
        (package / "__pycache__" / "cli.cpython-314.pyc").write_bytes(b"\0")
        result = self.install()
        self.assertIn("removed", result.stdout)
        self.assertFalse((package / "retired_module.py").exists())
        self.assertTrue(
            (package / "__pycache__" / "cli.cpython-314.pyc").exists(),
            "bytecode caches are left alone",
        )

    def test_a_real_file_in_the_way_of_the_symlink_is_never_overwritten(self) -> None:
        (self.home / ".local" / "bin").mkdir(parents=True)
        mine = self.home / ".local" / "bin" / "iris-mail"
        mine.write_text("my own script\n")
        result = self.install()
        self.assertEqual(result.returncode, 1)
        self.assertIn("not a symlink", result.stderr)
        self.assertEqual(mine.read_text(), "my own script\n")

    def test_a_unit_systemd_rejects_stops_the_install_before_anything_is_enabled(
        self,
    ) -> None:
        (self.home / ".config" / "iris-mail").mkdir(parents=True)
        (self.home / ".config" / "iris-mail" / "google_token_personal.json").write_text(
            "{}"
        )
        result = self.install("--enable-timers", STUB_VERIFY_RC="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse([c for c in self.calls() if " enable" in c])

    def test_usage(self) -> None:
        self.assertEqual(self.install("--bogus").returncode, 2)
        self.assertEqual(self.install("--host").returncode, 2)
        helped = self.install("--help")
        self.assertEqual(helped.returncode, 0)
        for flag in ("--host", "--dry-run", "--enable-queue", "--enable-timers"):
            self.assertIn(flag, helped.stdout)
        self.assertEqual(list(self.home.iterdir()), [], "usage errors touch nothing")


class DryRunTests(InstallCase):
    def test_a_dry_run_on_a_fresh_home_changes_nothing_and_says_what_it_would_do(
        self,
    ) -> None:
        result = self.install("--dry-run")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(list(self.home.iterdir()), [])
        self.assertEqual(self.calls(), [], "no systemctl either")
        self.assertIn("would copy", result.stdout)
        self.assertIn("would link", result.stdout)
        self.assertIn(
            f"dry run: {len(managed_files())} would change, 0 already current",
            result.stdout,
        )

    def test_a_dry_run_on_a_current_install_reports_nothing_to_do(self) -> None:
        self.install()
        before = self.snapshot()
        result = self.install("--dry-run", "--enable-timers", "--enable-queue")
        self.assertIn("dry run: 0 would change", result.stdout)
        self.assertEqual(self.snapshot(), before)
        self.assertFalse(
            [c for c in self.calls() if " enable" in c], "a dry run never enables"
        )

    def test_a_dry_run_lists_stale_modules_without_removing_them(self) -> None:
        self.install()
        stale = (
            self.home
            / ".local"
            / "share"
            / "iris-mail"
            / "iris_mail"
            / "retired_module.py"
        )
        stale.write_text("x = 1\n")
        result = self.install("--dry-run")
        self.assertIn("would remove", result.stdout)
        self.assertTrue(stale.exists())


class EnableTests(InstallCase):
    def enables(self) -> list[str]:
        return [c for c in self.calls() if c.startswith("systemctl --user enable")]

    def test_timers_are_enabled_only_when_asked(self) -> None:
        result = self.install("--enable-timers")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            self.enables(),
            [
                "systemctl --user enable --now iris-mail-newsletters.timer iris-mail-gmail-todos.timer"
            ],
        )
        self.assertIn("no Gmail token yet", result.stderr)

    def test_no_warning_once_the_gmail_token_exists(self) -> None:
        (self.home / ".config" / "iris-mail").mkdir(parents=True)
        (self.home / ".config" / "iris-mail" / "google_token_personal.json").write_text(
            "{}"
        )
        self.assertNotIn("Gmail token", self.install("--enable-timers").stderr)

    def test_the_queue_server_needs_its_token_first(self) -> None:
        refused = self.install("--enable-queue")
        self.assertEqual(refused.returncode, 1)
        self.assertIn("queue token-show", refused.stderr)
        self.assertEqual(self.enables(), [])
        (self.home / ".config" / "iris-mail").mkdir(parents=True)
        (self.home / ".config" / "iris-mail" / "queue_token").write_text("t\n")
        self.assertEqual(self.install("--enable-queue").returncode, 0)
        self.assertEqual(
            self.enables(), ["systemctl --user enable --now iris-mail-queue.service"]
        )

    def test_enabling_twice_is_the_same_command_twice(self) -> None:
        self.install("--enable-timers")
        self.install("--enable-timers")
        self.assertEqual(len(set(self.enables())), 1)


class RemoteInstallTests(InstallCase):
    """--host: scp a scratch copy over, run this script there over ssh, clean up. Both are stubbed."""

    def setUp(self) -> None:
        super().setUp()
        self.remote_home = self.tmp / "remote-home"
        self.remote_home.mkdir()
        self.ssh_log = self.tmp / "ssh.log"
        self.ssh_log.write_text("")
        # ssh: skip options and `--`, then run the command string locally with the remote HOME.
        write_stub(
            self.stubs,
            "ssh",
            'echo "ssh $*" >> "$SSH_LOG"\n'
            'while [ "$1" = "-o" ]; do shift 2; done\n'
            '[ "$1" = "--" ] && shift\n'
            "shift\n"
            'exec env HOME="$REMOTE_HOME" sh -c "$*"\n',
        )
        write_stub(
            self.stubs,
            "scp",
            'echo "scp $*" >> "$SSH_LOG"\n'
            'while [ "$1" = "-q" ] || [ "$1" = "-r" ]; do shift; done\n'
            'while [ "$1" = "-o" ]; do shift 2; done\n'
            '[ "$1" = "--" ] && shift\n'
            "src=$1; dst=${2#*:}\n"
            'cp -r "$src" "$dst"\n',
        )

    def remote(
        self, *flags: str, host: str = "sp00f@100.71.146.71"
    ) -> subprocess.CompletedProcess[str]:
        return self.install(
            "--host",
            host,
            *flags,
            SSH_LOG=str(self.ssh_log),
            REMOTE_HOME=str(self.remote_home),
        )

    def test_installs_on_the_host_and_leaves_no_scratch_copy_anywhere(self) -> None:
        result = self.remote()
        self.assertEqual(result.returncode, 0, result.stderr)
        for rel in managed_files():
            self.assertTrue(
                (self.remote_home / rel).exists()
                or (self.remote_home / rel).is_symlink(),
                rel,
            )
        self.assertEqual(list(self.home.iterdir()), [], "the local home is untouched")
        self.assertEqual(
            list(self.scratch.iterdir()), [], "a scratch copy was left behind"
        )
        log = self.ssh_log.read_text()
        self.assertIn("ssh -o BatchMode=yes -- sp00f@100.71.146.71", log)
        self.assertIn("scp -q -r -o BatchMode=yes --", log)

    def test_a_second_remote_run_changes_nothing(self) -> None:
        self.remote()
        again = self.remote()
        self.assertIn(
            f"done: 0 changed, {len(managed_files())} already current", again.stdout
        )

    def test_flags_are_forwarded(self) -> None:
        dry = self.remote("--dry-run")
        self.assertIn("dry run:", dry.stdout)
        self.assertEqual(list(self.remote_home.iterdir()), [])
        self.remote("--enable-timers")
        self.assertTrue(
            [c for c in self.calls() if "enable --now iris-mail-newsletters.timer" in c]
        )

    def test_hosts_that_could_smuggle_options_are_refused_before_any_connection(
        self,
    ) -> None:
        for bad in ("-oProxyCommand=touch /tmp/x", "a b", "host;ls", "-J evil"):
            with self.subTest(host=bad):
                self.assertEqual(self.remote(host=bad).returncode, 2)
        self.assertEqual(self.ssh_log.read_text(), "")

    def test_a_failing_remote_install_is_reported_and_still_cleans_up(self) -> None:
        result = self.install(
            "--host",
            "sp00f@box",
            SSH_LOG=str(self.ssh_log),
            REMOTE_HOME=str(self.remote_home),
            STUB_VERIFY_RC="1",
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(list(self.scratch.iterdir()), [])
