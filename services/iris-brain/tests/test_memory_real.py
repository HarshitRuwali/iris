"""Run: python3 -I services/iris-brain/tests/test_memory_real.py (from the repo root).

The router's memory block against the REAL iris_memory package (the iris-memory service),
not a fake module: load_memory must build `iris_memory.Memory()` and the block must carry what
the store holds. A fake module with `profile()` and `recall()` at module level hid for a while
that the package exports `Memory`, `Store` and friends, not those functions.
The package is found where the relay finds it after install (IRIS_MEMORY_DIR, else
~/.local/bin). While that service is not in this tree or installed, it is read from the branch
origin/feature/iris-memory into a temporary folder (git archive; nothing is committed here).
Without any of them the tests are skipped with a message."""

import os
import pathlib
import subprocess
import sys
import tempfile
import time
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from fakes import NOW, FakeClient
from loader import brain

HERE = pathlib.Path(__file__).resolve().parent


def package_folder():
    """The folder that holds the iris_memory package, or None."""
    for folder in (
        os.environ.get("IRIS_MEMORY_DIR"),
        str(pathlib.Path.home() / ".local/bin"),
    ):
        if folder and (pathlib.Path(folder) / "iris_memory/__init__.py").is_file():
            return folder
    return from_branch()


def git(*args):
    return subprocess.run(
        ["git", *args], cwd=HERE, capture_output=True, check=True, timeout=20
    ).stdout


def from_branch(ref="origin/feature/iris-memory"):
    """The package as it is on `ref`, unpacked to a temporary folder; None without git or
    without that ref. The package is found by its __init__.py in the branch's file list."""
    folder = tempfile.mkdtemp(prefix="iris-memory-pkg-")
    try:
        top = git("rev-parse", "--show-toplevel").decode().strip()
        names = (
            git("ls-tree", "-r", "--full-tree", "--name-only", ref)
            .decode()
            .splitlines()
        )
        inits = [n for n in names if n.endswith("/iris_memory/__init__.py")]
        if not inits:
            return None
        package = inits[0].rsplit("/", 1)[0]
        archive = subprocess.run(
            ["git", "archive", ref, package],
            cwd=top,
            capture_output=True,
            check=True,
            timeout=20,
        ).stdout
        subprocess.run(
            ["tar", "-x", "-C", folder, f"--strip-components={package.count('/')}"],
            input=archive,
            check=True,
            timeout=20,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return (
        folder if (pathlib.Path(folder) / "iris_memory/__init__.py").is_file() else None
    )


FOLDER = package_folder()


@unittest.skipUnless(
    FOLDER,
    "iris_memory is not installed and not on origin/feature/iris-memory: "
    "the real-package check did not run",
)
class RealMemory(unittest.TestCase):
    def setUp(self):
        self.db = pathlib.Path(tempfile.mkdtemp(prefix="iris-brain-mem-")) / "memory.db"
        self.env = {"IRIS_MEMORY_DIR": FOLDER, "IRIS_MEMORY_DB": str(self.db)}
        os.environ["IRIS_MEMORY_DB"] = str(self.db)
        self.addCleanup(os.environ.pop, "IRIS_MEMORY_DB", None)

    def memory(self):
        mem = brain.router.load_memory(self.env)
        self.assertIsNotNone(mem, "load_memory could not build iris_memory.Memory()")
        return mem

    def test_load_memory_builds_a_memory_with_no_network(self):
        mem = self.memory()
        self.assertEqual(type(mem).__name__, "Memory")
        self.assertIsNone(mem.semantic, "keyword search only: no network client")

    def test_the_block_holds_the_real_profile_and_the_matching_note(self):
        mem = self.memory()
        mem.remember(
            "preference", "lamp-look", "Evening lamp look", "warm, never white"
        )
        mem.remember("preference", "music-taste", "Music taste", "likes jazz")
        router = brain.router.Router(
            brain.skills.load(), [FakeClient("{}")], memory=mem
        )
        block = router.memory_block("which lamp look in the evening")
        self.assertIn("Profile:", block)
        self.assertIn("Evening lamp look", block)
        self.assertIn("Relevant notes:", block)
        self.assertIn("- Evening lamp look: warm, never white", block)

    def test_the_block_reaches_the_prompt_within_the_cap(self):
        mem = self.memory()
        mem.remember("preference", "lamp-look", "Evening lamp look", "warm")
        client = FakeClient('{"agent": "x"}')
        router = brain.router.Router(brain.skills.load(), [client], memory=mem)
        started = time.monotonic()
        router.pick("evening lamp look", NOW)
        self.assertLess(time.monotonic() - started, brain.router.MEMORY_S + 0.2)
        self.assertIn("Evening lamp look", client.calls[0][1])

    def test_an_empty_store_gives_no_block(self):
        router = brain.router.Router(
            brain.skills.load(), [FakeClient("{}")], memory=self.memory()
        )
        self.assertNotIn("Relevant notes", router.memory_block("anything"))


class WrongApi(unittest.TestCase):
    """A package that exports other names (the real one's shape) must not break routing."""

    def test_a_module_with_no_memory_class_is_none(self):
        folder = pathlib.Path(tempfile.mkdtemp(prefix="iris-brain-fake-mem-"))
        (folder / "iris_memory").mkdir()
        (folder / "iris_memory/__init__.py").write_text("Store = object\n")
        saved_path, saved_mods = list(sys.path), dict(sys.modules)
        sys.path[:] = [p for p in sys.path if p != FOLDER]
        for name in [n for n in sys.modules if n.split(".")[0] == "iris_memory"]:
            del sys.modules[name]

        def restore():
            sys.path[:] = saved_path
            for name in [n for n in sys.modules if n.split(".")[0] == "iris_memory"]:
                del sys.modules[name]
            sys.modules.update(saved_mods)

        self.addCleanup(restore)
        self.assertIsNone(brain.router.load_memory({"IRIS_MEMORY_DIR": str(folder)}))


if __name__ == "__main__":
    unittest.main()
