"""The sandboxes commands run in, made with bubblewrap (`bwrap`).

Three, from open to closed:

- `opened`: the disk as it is, but for this service's own folders and secrets, which are empty.
  What the owner approved, and the owner's own commands, run here.
- `looking`: the same with the whole disk read-only except the work folder. What the policy
  knows to only look runs here, with the network, so checks on other machines work.
- A program in PROGRAMS (python3, git, tar, ...) that is started in `looking` gets a third one
  of its own: no network, no other processes, no way to talk to a program outside, and the
  owner's keys and logins empty. Whatever a script does there, nothing outside the work
  folder changes and nothing leaves, so nobody has to read it first.

The third is entered by a small launcher of the program's name that comes first on PATH.
`readonly.py` lets these programs through only where that launcher is what runs.
"""

from __future__ import annotations

import logging
import os
import pathlib
import platform
import shlex
import shutil
import struct
import subprocess

_log = logging.getLogger("iris_claude_runs.locked")

# Programs that run code or have options that do, and those that write files. Each works on
# local files only.
PROGRAMS = (
    *("mkdir", "rmdir", "touch", "cp", "mv", "rm", "ln", "tee", "chmod", "truncate"),
    "mktemp",
    *("python3", "python", "perl", "ruby", "node", "awk", "gawk", "mawk", "sed"),
    *("git", "sqlite3", "tar", "gzip", "gunzip", "bzip2", "xz", "zstd", "zip", "unzip"),
    *("7z", "pdftotext", "ffprobe"),
)
# In the home folder: keys, logins and what other programs keep to themselves. (The policy's
# own list of secret places is added to these.)
PRIVATE = (
    *(".ssh", ".gnupg", ".aws", ".kube", ".docker", ".netrc", ".git-credentials"),
    *(".password-store", ".claude", ".claude.json", ".codex", ".hermes", ".t3", ".pi"),
    *(
        ".mozilla",
        ".config/gh",
        ".config/iris",
        ".config/iris-google",
        ".config/iris-mail",
    ),
    *(".config/chromium", ".config/google-chrome", ".local/share/keyrings"),
    *(".local/share/iris", ".bash_history", ".zsh_history"),
)
SSH_CONFIG = pathlib.Path("/etc/ssh/ssh_config.d")
FILE_MAX = 2 << 30  # bytes of one file a looking command may write


def _hide(folders: list[pathlib.Path], files: list[pathlib.Path]) -> list[str]:
    words: list[str] = []
    for folder in folders:
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        words += ["--tmpfs", str(folder.resolve())]
    for path in files:
        if path.exists():
            words += ["--ro-bind", "/dev/null", str(path.resolve())]
    return words


def ssh_config(data: pathlib.Path) -> list[str]:
    """In a sandbox the system's files seem to belong to nobody, and ssh then refuses the
    ones its configuration includes. It gets copies that belong to us instead."""
    if not SSH_CONFIG.is_dir():
        return []
    copies = data / "ssh_config.d"
    shutil.rmtree(copies, ignore_errors=True)
    copies.mkdir(mode=0o700, parents=True)
    for path in SSH_CONFIG.glob("*.conf"):
        try:
            shutil.copyfile(path, copies / path.name)
        except OSError:
            _log.warning("%s cannot be read; ssh goes on without it", path)
    return ["--ro-bind", str(copies.resolve()), str(SSH_CONFIG)]


def opened(
    work: pathlib.Path, folders: list[pathlib.Path], files: list[pathlib.Path]
) -> tuple[str, ...]:
    """The command that starts a shell in which the service's own folders and files are
    empty: its tokens (or a command could answer its own approval), the other agents' and
    the conversations. Everything else is as it is outside."""
    inside = str(work.resolve())
    return (
        *("bwrap", "--dev-bind", "/", "/", "--die-with-parent"),
        *_hide(folders, files),
        *ssh_config(folders[0]),
        *("--bind", inside, inside, "--chdir", inside),
    )


def looking(
    work: pathlib.Path,
    folders: list[pathlib.Path],
    files: list[pathlib.Path],
    home: pathlib.Path,
) -> tuple[tuple[str, ...], frozenset[str]]:
    """The command that starts a shell that can only look, and the programs that are locked
    away in it. Nothing and none when this machine cannot do it."""
    data = folders[0]
    launchers = data / "launchers"
    shutil.rmtree(launchers, ignore_errors=True)
    launchers.mkdir(mode=0o700, parents=True)
    inside = str(work.resolve())
    place = f"{data.resolve()}/launchers"
    nvidia = [str(p) for p in pathlib.Path("/dev").glob("nvidia*") if not p.is_dir()]
    words = (
        *("prlimit", f"--fsize={FILE_MAX}"),
        *("bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--bind", "/proc", "/proc"),
        *(w for node in nvidia for w in ("--dev-bind", node, node)),
        "--die-with-parent",
        *_hide(folders, files),
        *ssh_config(data),
        *("--ro-bind", str(launchers.resolve()), place),
        *("--bind", inside, inside, "--chdir", inside),
        *("--setenv", "PATH", f"{place}:{os.environ.get('PATH', os.defpath)}"),
    )
    (launchers / "calls.bpf").write_bytes(call_filter(platform.machine()))
    for name in PROGRAMS:
        real = shutil.which(name)
        if real:
            launcher = launchers / name
            launcher.write_text(_launcher(real, place, work, home), encoding="utf-8")
            launcher.chmod(0o755)
    if not _works(words):
        _log.warning("no read-only sandbox here; scripts need the owner's yes")
        return (), frozenset()
    return words, frozenset(n for n in PROGRAMS if (launchers / n).exists())


def _launcher(real: str, place: str, work: pathlib.Path, home: pathlib.Path) -> str:
    """A script that runs the program `real` with nothing in reach but files to read and the
    work folder. (`exec 9<` gives bwrap the filter of system calls.)"""
    inside = str(work.resolve())
    words = [
        *("bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc"),
        *("--unshare-net", "--unshare-pid", "--unshare-ipc", "--unshare-uts"),
        *("--cap-drop", "ALL", "--new-session", "--die-with-parent"),
    ]
    for name in PRIVATE:
        path = home / name
        if path.is_dir():
            words += ["--tmpfs", str(path.resolve())]
        elif path.exists():
            words += ["--ro-bind", "/dev/null", str(path.resolve())]
    skills = home / ".hermes/skills"
    if skills.is_dir():
        words += ["--ro-bind", str(skills.resolve()), str(skills.resolve())]
    words += ["--bind", inside, inside, "--setenv", "TMPDIR", inside]
    words += ["--setenv", "PATH", os.environ.get("PATH", os.defpath)]
    start = shlex.join([shutil.which("bwrap") or "bwrap", *words[1:]])
    return (
        "#!/bin/bash\n"
        f"exec 9< {shlex.quote(place + '/calls.bpf')} || exit 126\n"
        f'exec {start} --chdir "$PWD" --seccomp 9 -- {shlex.quote(real)} "$@"\n'
    )


def _works(words: tuple[str, ...]) -> bool:
    """Whether a script in the sandbox runs, and is as locked away as it should be."""
    probe = (
        "import socket,sys\n"
        "try: open('/etc/iris-probe','w'); sys.exit(3)\n"
        "except OSError: pass\n"
        "try: socket.socket(socket.AF_UNIX); sys.exit(4)\n"
        "except PermissionError: pass\n"
        "try: socket.create_connection(('192.0.2.1',9),1); sys.exit(5)\n"
        "except OSError as e: sys.exit(0 if e.errno==101 else 6)\n"
    )
    try:
        done = subprocess.run(
            [*words, "bash", "-c", 'python3 -I -c "$0"', probe],
            capture_output=True,
            timeout=20,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    if done.returncode:
        text = done.stderr.decode("utf-8", "replace").strip()[-200:]
        _log.warning("the sandbox probe ended with %s: %s", done.returncode, text)
    return done.returncode == 0


# ---- which system calls a locked program may make ---------------------------------------------

LOAD, EQUAL, AT_LEAST, RETURN = 0x20, 0x15, 0x35, 0x06
ALLOW, REFUSE = 0x7FFF0000, 0x00050001  # the second is "operation not permitted"
# name -> (audit architecture, the call `socket`, `symlinkat`, `symlink` where there is one)
MACHINES = {
    "x86_64": (0xC000003E, 41, 266, 88),
    "aarch64": (0xC00000B7, 198, 36, 36),
}
IO_URING_SETUP = 425  # it can open sockets without calling `socket`
FAMILIES = (2, 10, 16)  # IPv4, IPv6 and netlink, which end inside the sandbox


def call_filter(machine: str) -> bytes:
    """A seccomp filter: no socket but of FAMILIES, and no symbolic link. A Unix socket is a
    file, so without this a program could talk to the session bus, a container engine or any
    other service. A link in the work folder would lead what is written there elsewhere."""
    arch, socket_call, link, old_link = MACHINES.get(machine, (0, 0, 0, 0))
    allow, refuse = 12, 13  # the numbers of the last two steps
    steps = [  # (what, value, the step after a yes, the step after a no)
        (LOAD, 4, 0, 0),
        (EQUAL, arch, 2, refuse),  # another architecture's calls
        (LOAD, 0, 0, 0),
        (AT_LEAST, 0x40000000, refuse, 4),  # the x32 numbers
        (EQUAL, IO_URING_SETUP, refuse, 5),
        (EQUAL, link, refuse, 6),
        (EQUAL, old_link, refuse, 7),
        (EQUAL, socket_call, 8, allow),
        (LOAD, 16, 0, 0),
        *((EQUAL, f, allow, 10 + i) for i, f in enumerate(FAMILIES[:-1])),
        (EQUAL, FAMILIES[-1], allow, refuse),
        (RETURN, ALLOW, 0, 0),
        (RETURN, REFUSE, 0, 0),
    ]
    return b"".join(
        struct.pack("=HBBI", what, yes and yes - i - 1, no and no - i - 1, value)
        for i, (what, value, yes, no) in enumerate(steps)
    )
