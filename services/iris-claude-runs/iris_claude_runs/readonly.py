"""Whether a shell command only looks.

Where the agent may change things after a yes (plans on), this decides what runs without one.
It is a list of what is known to be harmless, not of what is known to be harmful: a command,
an option or a construction that is not recognised here is asked about. It reads through
`ssh host '...'`, `docker exec`, `pct exec`, `sudo`, `timeout`, `xargs`, loops, pipes,
here-documents and `$(...)`, so a check on another machine is as free as one here.

Two questions are answered. `looks_only`: does it only look, wherever it is run?
`looks_locked`: does it when it is run in the read-only sandbox (`locked.py`)? There the disk
cannot be written but for the work folder and scripts are locked away, so scripts and files
in the work folder are fine as well. That holds on this machine only: not past an `ssh`.
"""

from __future__ import annotations

import os
import re
import shlex
from collections.abc import Callable
from typing import NamedTuple

MAX_DEPTH = 6
SSH_WITH_VALUE = frozenset(
    [
        "-B",
        "-b",
        "-c",
        "-D",
        "-E",
        "-e",
        "-F",
        "-I",
        "-i",
        "-J",
        "-L",
        "-l",
        "-m",
        "-O",
        "-o",
        "-p",
        "-Q",
        "-R",
        "-S",
        "-W",
        "-w",
    ]
)
SSH_OPTION = re.compile(
    r"(?i)(?:BatchMode|ConnectTimeout|ConnectionAttempts|StrictHostKeyChecking|UserKnownHostsFile=/dev/null|"
    r"LogLevel|IdentitiesOnly|ServerAlive\w+|PasswordAuthentication|NumberOfPasswordPrompts)\b"
)
EXEC_WITH_VALUE = frozenset(
    [
        "-e",
        "--env",
        "-u",
        "--user",
        "-w",
        "--workdir",
        "--env-file",
        "--timeout",
        "-c",
        "--container",
        "-n",
        "--namespace",
    ]
)
GUESTS = frozenset({"docker", "podman", "docker-compose", "pct", "qm", "kubectl"})
# Bash works out the arguments of these again, `$(...)` in single quotes included.
EVALUATES = frozenset({"[[", "[", "test", "printf", "read", "local", "wait"})
PHRASES_ONLY = frozenset({"pveum"})
HELD = "HELD_OUTPUT"  # stands for the output of a substitution that only looks

# Harmless whatever their arguments; what they write goes only to their output.
ANY = frozenset(
    [
        "[",
        "[[",
        "arch",
        "base64",
        "basename",
        "blkid",
        "break",
        "cal",
        "cat",
        "cd",
        "cksum",
        "cmp",
        "comm",
        "continue",
        "cut",
        "date",
        "df",
        "diff",
        "dig",
        "dir",
        "dirname",
        "du",
        "echo",
        "egrep",
        "exit",
        "expr",
        "false",
        "fgrep",
        "file",
        "findmnt",
        "fold",
        "free",
        "getent",
        "grep",
        "groups",
        "head",
        "hexdump",
        "host",
        "htop",
        "id",
        "iostat",
        "jq",
        "last",
        "lastlog",
        "locale",
        "logname",
        "ls",
        "lsblk",
        "lscpu",
        "lsmod",
        "lsof",
        "lspci",
        "lsusb",
        "man",
        "md5sum",
        "mpstat",
        "mtr",
        "netstat",
        "nl",
        "nproc",
        "nslookup",
        "numfmt",
        "od",
        "paste",
        "pgrep",
        "pidof",
        "ping",
        "popd",
        "printenv",
        "printf",
        "ps",
        "pstree",
        "pushd",
        "pveversion",
        "pwd",
        "readlink",
        "realpath",
        "return",
        "rev",
        "sar",
        "sensors",
        "seq",
        "sha1sum",
        "sha256sum",
        "sha512sum",
        "shift",
        "sleep",
        "ss",
        "stat",
        "strings",
        "tac",
        "tail",
        "test",
        "tracepath",
        "traceroute",
        "tr",
        "true",
        "tty",
        "type",
        "uname",
        "uptime",
        "vmstat",
        "w",
        "wait",
        "wc",
        "whatis",
        "whereis",
        "which",
        "who",
        "whoami",
        "zcat",
        "xzcat",
        "bzcat",
        "zstdcat",
        "zgrep",
        "pvs",
        "vgs",
        "lvs",
        "pvdisplay",
        "vgdisplay",
        "lvdisplay",
        "ansible-inventory",
        "ansible-doc",
        "column",
        "read",
        "local",
    ]
)
ALONE = frozenset({"done", "fi", "esac", "}", ")", ";;", ""})
KEYWORDS = frozenset(
    {"do", "then", "else", "elif", "if", "while", "until", "!", "time", "{"}
)

# command -> the subcommands that only look ("a b" is `a` followed by `b`).
SUBCOMMANDS = {
    "git": """status log diff show rev-parse describe blame ls-files ls-remote ls-tree cat-file
        shortlog rev-list merge-base name-rev for-each-ref fetch grep count-objects|stash list|
        reflog show|worktree list|config --get|config --list|config -l|remote -v|remote show|remote get-url""",
    "systemctl": """status show cat list-units list-unit-files list-timers list-sockets list-jobs
        list-dependencies list-machines is-active is-enabled is-failed is-system-running get-default
        --failed help""",
    "docker": """ps images inspect logs stats top port version info diff history search|
        compose ps|compose logs|compose config|compose images|compose ls|compose top|compose version|
        container ls|container list|container inspect|container logs|container stats|container top|
        image ls|image inspect|image history|network ls|network inspect|volume ls|volume inspect|
        system df|system info|service ls|service ps|service logs|service inspect|node ls|node inspect|
        context ls|buildx ls""",
    "kubectl": """get describe logs top version explain api-resources api-versions cluster-info events
        diff|config view|config get-contexts|config current-context|auth can-i|rollout status|
        rollout history""",
    "helm": "list ls status get history show search version template",
    "qm": """list config status showcmd pending listsnapshot help|agent * ping|agent * info|
        agent * network-get-interfaces|guest cmd * ping|guest cmd * info|
        guest cmd * network-get-interfaces|guest exec-status""",
    "pct": "list config status pending listsnapshot df help",
    "pvesh": "get ls usage help",
    "pvesm": "status list path help",
    "pvecm": "status nodes",
    "pve-firewall": "status localnet compile",
    "pveum": "user list|group list|role list|acl list|realm list|user permissions",
    "ha-manager": "status config",
    "pvesr": "status list",
    "zfs": "list get version",
    "zpool": "list status iostat history get version",
    "tailscale": "status ip ping netcheck version whois|serve status|funnel status|dns status",
    "ufw": "status version",
    "nft": "list",
    "terraform": "plan show output validate version graph|state list|state show",
    "apt": "list show search policy",
    "apt-cache": "policy show search madison depends rdepends pkgnames stats showpkg",
    "virsh": "list dominfo domstate domblklist domiflist nodeinfo net-list pool-list vol-list version",
    "nvme": "list list-subsys smart-log error-log id-ctrl id-ns",
    "systemd-analyze": "blame critical-chain time security",
    "chronyc": "tracking sources sourcestats activity",
    "snap": "list info find version",
    "pip": "list show freeze check",
    "npm": "ls list view outdated",
    "gh": """status search|pr list|pr view|pr status|pr checks|pr diff|issue list|issue view|
        issue status|run list|run view|repo view|repo list|release list|release view|workflow list|
        workflow view|auth status|label list|cache list""",
    "loginctl": """list-sessions list-users list-seats show-session show-user show-seat
        session-status user-status seat-status""",
    "hostnamectl": "status",
    "timedatectl": "status show list-timezones timesync-status show-timesync",
    "resolvectl": "status query statistics dns domain",
    "networkctl": "status list lldp",
    "ansible-config": "dump list view",
    "ansible-galaxy": "list|collection list|role list",
    "restic": "snapshots stats ls find diff check version",
    "rclone": "ls lsl lsd lsf size about version check listremotes",
    "proxmox-backup-client": "list snapshots status version|snapshot list",
}
SUBCOMMANDS["podman"] = SUBCOMMANDS["docker"]
SUBCOMMANDS["docker-compose"] = "ps logs config images ls top version"
SUBCOMMANDS["tofu"] = SUBCOMMANDS["terraform"]
SUBCOMMANDS["pip3"] = SUBCOMMANDS["pip"]
BARE = frozenset(
    {
        "systemctl",
        "timedatectl",
        "hostnamectl",
        "resolvectl",
        "networkctl",
        "loginctl",
        "systemd-analyze",
    }
)
# Options before the subcommand that take a value.
VALUED = {
    "git": {"-C", "--git-dir", "--work-tree"},
    "docker": {
        "--context",
        "-c",
        "-H",
        "--host",
        "--env-file",
        "-f",
        "--file",
        "-p",
        "--project-name",
        "--profile",
    },
    "docker-compose": {
        "-f",
        "--file",
        "-p",
        "--project-name",
        "--profile",
        "--env-file",
    },
    "virsh": {"-c", "--connect"},
    "kubectl": {"-n", "--namespace", "--context", "--kubeconfig"},
    "helm": {"-n", "--namespace", "--kube-context"},
    "systemctl": {
        "-H",
        "--host",
        "-M",
        "--machine",
        "-n",
        "-o",
        "-p",
        "-t",
        "--type",
        "--state",
    },
    "restic": {"-r", "--repo", "-p", "--password-file"},
    "gh": {"-R", "--repo"},
}
VALUED["podman"] = VALUED["docker"]
# Options that make a looking subcommand write, run something, or ask for a change.
NEVER = {
    "git": re.compile(
        r"-c$|--(?:config-e|exec|o(?!neline|nly|rder)|ext|upl|text|open)|-O"
    ),
    "terraform": re.compile(r"--?out|--?generate"),
    "tofu": re.compile(r"--?out|--?generate"),
    "ansible-inventory": re.compile(r"--output|-i.*,$|--playbook-dir"),
    "restic": re.compile(r"--password-command|-o|--opt"),
    "helm": re.compile(r"--post-renderer|--output-dir"),
    "kubectl": re.compile(r"--output-directory"),
    "file": re.compile(r"-C$|--compile"),
    "date": re.compile(r"-(?!I)[a-zA-Z]*s|--s|\d{6}"),
    "lsof": re.compile(r"-[a-zA-Z]*D"),
    "rclone": re.compile(
        r"--(?:log-file|rc|dump|config|\w[\w-]*-(?:command|ssh))|:|.*,\s*\w+="
    ),
    "docker": re.compile(r"-o|--output|--lock-image"),
    "docker-compose": re.compile(r"-o|--output|--lock-image"),
    "podman": re.compile(r"-o|--output"),
    "sar": re.compile(r"-[a-zA-Z]*o"),
    "sensors": re.compile(r"-[a-zA-Z]*s|--set"),
    "lastlog": re.compile(r"-[a-zA-Z]*[CS]|--(?:c|s)"),
    "blkid": re.compile(r"-[a-zA-Z]*g|--garbage"),
    "ping": re.compile(r"-[a-zA-Z]*f"),
    "nft": re.compile(r"-[a-zA-Z]*[fiDI]|--(?:file|inter|define|include)"),
    "zpool": re.compile(r"-[a-zA-Z]*c"),
    "apt": re.compile(r"-[oc]|--(?:option|config)"),
    "apt-cache": re.compile(r"-[oc]|--(?:option|config)"),
    "pip": re.compile(r"--(?:log|python|config)"),
    "pip3": re.compile(r"--(?:log|python|config)"),
    **dict.fromkeys(
        ("pvs", "vgs", "lvs", "pvdisplay", "vgdisplay", "lvdisplay"),
        re.compile(r"--(?:config|profile|command|metadata)"),
    ),
    "diff": re.compile(r"--output"),
    "man": re.compile(r"-P|--pager|-H|--html"),
    "ss": re.compile(r"-K|--kill|-D|--diag"),
}
# Names that no program reads from its environment.
PURE_NAME = re.compile(r"[a-z_][a-z0-9_]*|(?!IFS|ENV|PWD|PS\d)[A-Z][A-Z0-9]{0,2}")
# Giving one of these a new value would change what the commands after it do.
RESET = re.compile(
    r"\b(?:read|for|select|local|printf|mapfile|readarray)\b[^;|&\n]*"
    r"(?<![$\w{])(?:PATH|HOME|TMPDIR|SHELL|IFS|ENV|BASH_\w+|LD_\w+|XDG_\w+|DBUS_\w+|\w*PAGER|"
    r"GIT_\w+|HERMES_\w+|USER|LOGNAME)\b"
)
SAFE_ENV = re.compile(
    r"(?:LC_\w+|LANG|TZ|NO_COLOR|COLUMNS|TERM|KUBECONFIG|DOCKER_HOST|RESTIC_REPOSITORY|"
    r"ANSIBLE_(?:NOCOLOR|FORCE_COLOR|STDOUT_CALLBACK|LOAD_CALLBACK_PLUGINS)|SYSTEMD_(?:COLORS|PAGER))"
)
# A connection test sends nothing.
PORT_TEST = re.compile(
    r"(?:echo(?:\s+-n)?|:|cat\s*<\s*/dev/null)?\s*>\s*/dev/(?:tcp|udp)/[\w.:${}-]+/[\w${}]+(?:\s*2>\s*(?:/dev/null|&1))?"
)
# So is one that opens a port as a file and does nothing with it: `exec 3<>/dev/tcp/host/22`.
# What may stand beside it can send nothing either.
OPENED = r"(?:exec\s+\d+<>?|<)\s*/dev/(?:tcp|udp)/[\w.:${}-]+/[\w${}]+"
OPEN_TEST = re.compile(
    rf"\(\s*{OPENED}\s*\)|{OPENED}|exec\s+\d+[<>]&-|(?:echo|exit|true|false)\b[^<>`(]*"
)
QUIET = re.compile(r"\s*(?:2>\s*/dev/null|>\s*/dev/null|2>\s*&1|&>\s*/dev/null)")
GROUP_AFTER = re.compile(r"^\s*(?:(?:if|while|until|then|else|do|!)\s+)+(?=\()")
HERE_DOC = re.compile(
    r"<<(-?)[ \t]*(?:'([\w.-]+)'|\"([\w.-]+)\"|([\w.]+))(?=[\s;|&)<>]|$)"
)
# In the read-only sandbox a file by a plain name is one in the work folder, as long as the
# command has not moved elsewhere. (/proc can be written there: a sandbox in it needs that.)
PLAIN_FILE = re.compile(r"(?!.*\.\.)\w[\w./+-]*")
MOVES = frozenset({"cd", "pushd", "popd"})
# Tools whose configuration can run something, and which look for it where they are.
CONFIGURED = re.compile(
    r"\b(?:ansible[\w-]*|terraform|tofu|helm|kubectl|npm|docker-compose|compose)\b"
)
GIT_FAR = frozenset({"fetch", "ls-remote", "remote"})
ASSIGNMENT = re.compile(r"([A-Za-z_]\w*)\+?=(.*)", re.DOTALL)
REDIRECT = re.compile(r"(?:\d*|&)>{1,2}\|?\s*(&\d|&-|[^\s;|&<>()]+)")
SAFE_TARGET = re.compile(
    r"&\d|&-|/dev/(?:null|stdout|stderr|(?:tcp|udp)/[\w.:${}-]+/[\w${}]+)"
)
READ_FROM = re.compile(r"\d*<(?:<<)?\s*(?:&\d|\S+)?")


class Ctx(NamedTuple):
    """What a command is judged with. `extra`: the owner's own harmless commands.
    `root`: whether looking as root (`sudo cat ...`) counts.
    `unknown`: a variable may hold something that is not in the text (read from input, or
    looking like an option), so a variable given to a command that has harmful options is
    not taken on trust.
    `locked`: the programs that are locked away where this is run; empty where the disk can be
    written (outside the read-only sandbox, or on another machine)."""

    extra: tuple[str, ...] = ()
    root: bool = True
    unknown: bool = False
    depth: int = 0
    locked: frozenset[str] = frozenset()
    moved: bool = False  # it may have left the work folder

    def deeper(self) -> Ctx:
        """The same, one command further in."""
        return self._replace(depth=self.depth + 1)

    def elsewhere(self) -> Ctx:
        """One command further in, and out of the read-only sandbox."""
        return self._replace(depth=self.depth + 1, locked=frozenset())


def looks_only(text: str, extra: tuple[str, ...] = (), root: bool = True) -> bool:
    """Whether running `text` with bash can only look. `extra` holds the owner's own commands
    known to be harmless, each as its first words ("central", "iris-lamp status")."""
    return _text(text, Ctx(extra, root))


def looks_locked(text: str, locked: frozenset[str], root: bool = True) -> bool:
    """Whether running `text` with bash in the read-only sandbox, where the programs `locked`
    are locked away, can only look or write in the work folder."""
    plain = without_here_docs(text)
    if not locked or plain is None or CONFIGURED.search(plain):
        return False  # a script beside such a tool could write its configuration
    return _text(text, Ctx(root=root, locked=locked))


def without_here_docs(text: str) -> str | None:
    """`text` without its here-documents, None when it is not certain where one ends or when
    bash would run something in one."""
    if "<<" not in text:
        return text
    read = _HereDocs(text)
    return None if read.bad else read.out


class _HereDocs:
    """Reads a command line once, left to right, as bash does to find its here-documents.
    `out` is the line without them and without comments."""

    def __init__(self, text: str) -> None:
        self.text = text
        self.out = ""
        self.index = 0
        self.quote = ""
        self.waiting: list[tuple[str, bool, bool]] = []  # word, tabs dropped, literal
        self.bad = "\r" in text
        while self.index < len(text) and not self.bad:
            self._step()
        # Inside a substitution the rules for where a here-document starts are others.
        unclear = re.search(r"\$\(|`|\(\(|\$['\"]|\[\[", self.out)
        self.bad = bool(self.bad or self.quote or self.waiting or unclear)

    def _take(self, length: int = 1) -> None:
        self.out += self.text[self.index : self.index + length]
        self.index += length

    def _step(self) -> None:
        char = self.text[self.index]
        if char == "\\" and self.quote != "'":
            self._take(2)
        elif self.quote or char in "'\"":
            self.quote = "" if char == self.quote else self.quote or char
            self._take()
        elif char == "#" and (not self.out or self.out[-1] in " \t\n;|&("):
            end = self.text.find("\n", self.index)
            self.index = len(self.text) if end < 0 else end
        elif char == "\n" and self.waiting:
            self._bodies()
        elif self.text.startswith("<<<", self.index):
            self._take(3)
        elif self.text.startswith("<<", self.index):
            self._starts()
        else:
            self._take()

    def _starts(self) -> None:
        found = HERE_DOC.match(self.text, self.index)
        if found is None:
            self.bad = True
            return
        word = found.group(2) or found.group(3) or found.group(4)
        self.waiting.append((word, bool(found.group(1)), found.group(4) is None))
        self.out += " "
        self.index = found.end()

    def _bodies(self) -> None:
        after = _past_bodies(self.text, self.index + 1, self.waiting)
        self.bad = after is None
        self.index = after or self.index
        self.out += "\n"
        self.waiting = []


def _past_bodies(
    text: str, index: int, waiting: list[tuple[str, bool, bool]]
) -> int | None:
    """Where the text goes on after the here-documents that start at `index`."""
    for number, (word, tabs, literal) in enumerate(waiting, 1):
        start = index
        while True:
            if index >= len(text):
                return None
            end = text.find("\n", index)
            end = len(text) if end < 0 else end
            line = text[index:end]
            if (line.lstrip("\t") if tabs else line) == word:
                break
            index = end + 1
        # bash works out what is in one whose word has no quotes
        if not literal and re.search(r"[`\\]|\$[(\[{]", text[start:index]):
            return None
        index = end if number == len(waiting) else end + 1
    return index


def _opens_port(text: str) -> bool:
    """A connection test that opens the port as a file and sends nothing: no other command
    may be there, as it would have the open connection too."""
    if "/dev/tcp/" not in text and "/dev/udp/" not in text:
        return False
    parts = [QUIET.sub("", p).strip() for p in split(text) or [">"]]
    parts = [re.sub(r"^(?:(?:if|then|else|do|!|\{)\s+)+", "", p) for p in parts]
    return all(p in ("", "fi", "done") or OPEN_TEST.fullmatch(p) for p in parts)


def _text(text: str, ctx: Ctx) -> bool:
    if _opens_port(text):
        return True
    plain = without_here_docs(text)
    if plain is None or ctx.depth > MAX_DEPTH or "`" in plain or RESET.search(plain):
        return False
    if re.search(r"(?<!<)<<(?!<)", plain):
        return False
    text = plain
    flat = _Flat(text.replace("\\\n", " "), ctx)
    segments = None if flat.bad else split(flat.out)
    if segments is None:
        return False
    if any(_fills_unknown(s) for s in segments):
        ctx = ctx._replace(unknown=True)
    if any(_moves(s) for s in segments):
        ctx = ctx._replace(moved=True)
    return all(_segment(s.strip(), ctx) for s in segments)


def _moves(segment: str) -> bool:
    """Whether a segment may go to a folder that is not in the one it is in."""
    try:
        words = shlex.split(segment.replace("(", " ").replace(")", " "))
    except ValueError:
        return True
    return any(
        w in MOVES and not PLAIN_FILE.fullmatch("".join(words[i + 1 : i + 2]))
        for i, w in enumerate(words)
    )


def _fills_unknown(segment: str) -> bool:
    """Whether a segment gives a variable a value that is not plain text."""
    words = segment.split()
    while words and words[0] in KEYWORDS:
        words.pop(0)
    if not words:
        return False
    if words[0] in ("read", "mapfile", "readarray"):
        return True
    if words[0] == "for":
        return any(w.startswith("-") or HELD in w or "*" in w for w in words[3:])
    value = ASSIGNMENT.fullmatch(segment.strip())
    return bool(value) and bool(re.search(rf"^[\"']?-|\s-|{HELD}|\$", value.group(2)))


def split(text: str) -> list[str] | None:
    """The segments of a command line, cut at `;`, `&`, `|` and line ends outside quotes;
    None when a quote is left open."""
    out, start, quote, index = [], 0, "", 0
    while index < len(text):
        char = text[index]
        if char == "\\" and quote != "'":
            index += 2
            continue
        if quote:
            quote = "" if char == quote else quote
        elif char in "'\"":
            quote = char
        elif char in ";|\n" or (char == "&" and not _redirects(text, index)):
            out.append(text[start:index])
            start = index + 1
        index += 1
    return None if quote else [*out, text[start:]]


def _redirects(text: str, index: int) -> bool:
    """Whether the `&` or `|` at `index` belongs to a redirect (`2>&1`, `&>`)."""
    return text[index - 1 : index] in (">", "<") or text[index + 1 : index + 2] == ">"


class _Flat:
    """Reads a command line once, left to right. `out` is the line without comments and with
    every `$(...)` and `<(...)` that only looks replaced by HELD; `bad` is set when one does
    more, or when the line cannot be read with certainty."""

    def __init__(self, text: str, ctx: Ctx) -> None:
        self.text = text
        self.ctx = ctx
        self.out = ""
        self.quote = ""
        self.index = 0
        self.bad = False
        self.commented = self.held = False
        while self.index < len(text) and not self.bad:
            self._step()
        self.bad = self.bad or (self.commented and self.held)

    def _step(self) -> None:
        char, pair = self.text[self.index], self.text[self.index : self.index + 2]
        if char == "\\" and self.quote != "'":
            self._take(pair)
        elif not self.quote and pair in ("$'", '$"'):
            self.bad = True
        elif not self.quote and char == "#" and self._starts_word():
            self._comment()
        elif self.quote != "'" and (pair == "$(" or (not self.quote and pair == "<(")):
            self._substitution()
        else:
            if char == self.quote:
                self.quote = ""
            elif char in "'\"" and not self.quote:
                self.quote = char
            self._take(char)

    def _take(self, part: str) -> None:
        self.out += part
        self.index += len(part)

    def _starts_word(self) -> bool:
        return not self.out or self.out[-1] in " \t\n;|&("

    def _comment(self) -> None:
        self.commented = True
        end = self.text.find("\n", self.index)
        self.index = len(self.text) if end < 0 else end

    def _substitution(self) -> None:
        start = self.index + 2
        end = _closing(self.text, start)
        if end is None or not _inner_looks(self.text[start:end], self.ctx):
            self.bad = True
            return
        self.held = True
        self.out += HELD
        self.index = end + 1


def _inner_looks(inner: str, ctx: Ctx) -> bool:
    if inner.startswith("("):  # arithmetic: numbers, names and operators only
        return (
            re.fullmatch(r"\([\w\s+*/%<>=!&|?:()-]*\)", inner) is not None
            and not ctx.unknown
        )
    return "#" not in inner and _text(inner, ctx.deeper())


def _closing(text: str, start: int) -> int | None:
    """The index of the parenthesis that closes the one just before `start`."""
    depth, quote, index = 1, "", start
    while index < len(text):
        char = text[index]
        if char == "\\" and quote != "'":
            index += 2
            continue
        if quote:
            quote = "" if char == quote else quote
        elif char in "'\"":
            quote = char
        elif char in "()":
            depth += 1 if char == "(" else -1
            if depth == 0:
                return index
        index += 1
    return None


def _segment(segment: str, ctx: Ctx) -> bool:
    """One simple command, between the separators."""
    segment = GROUP_AFTER.sub("", segment)
    bare = _blank_quotes(segment)
    targets = REDIRECT.findall(bare)
    if (
        ctx.locked
        and not ctx.moved
        and all(
            SAFE_TARGET.fullmatch(m) or PLAIN_FILE.fullmatch(m)
            for m in REDIRECT.findall(_blank_quotes(segment, "?"))
        )
    ):
        targets = [m for m in targets if SAFE_TARGET.fullmatch(m)]
    if any(not SAFE_TARGET.fullmatch(m) for m in targets):
        return False
    if any(m.startswith(("/dev/tcp", "/dev/udp")) for m in targets):
        return bool(PORT_TEST.fullmatch(bare.strip()))
    if ">" in REDIRECT.sub(" ", bare):
        return False
    grouped = (
        segment.strip().lstrip("(").rstrip(")")
        if "(" in bare or ")" in bare
        else segment
    )
    if re.search(r"[()]", _blank_quotes(grouped)):
        return False
    try:
        words = shlex.split(grouped)
    except ValueError:
        return False
    return _words(_drop_redirects(words), ctx)


def _blank_quotes(text: str, instead: str = "") -> str:
    """`text` with quoted parts emptied, so what is left is syntax."""
    return re.sub(r"\\.|'[^']*'|\"(?:\\.|[^\"\\])*\"", instead, text, flags=re.DOTALL)


def _drop_redirects(words: list[str]) -> list[str]:
    out, skip = [], False
    for word in words:
        if skip:
            skip = False
        elif re.fullmatch(r"(?:\d*|&)>{1,2}\|?|\d*<(?:<<)?", word):
            skip = True
        elif not re.match(r"(?:\d*|&)>{1,2}|\d*<", word):
            out.append(word)
    return out


def _bare_words(words: list[str]) -> list[str] | None:
    """`words` without the keywords and assignments in front; None when an assignment could
    change what the command does."""
    while words and (words[0] in KEYWORDS or ASSIGNMENT.fullmatch(words[0])):
        match = ASSIGNMENT.fullmatch(words[0])
        if match and not (
            (SAFE_ENV.fullmatch(match.group(1)) or PURE_NAME.fullmatch(match.group(1)))
            and not re.search(r"\$\(|`|\[", match.group(2))
        ):
            return None
        words = words[1:]
    return words


def _words(given: list[str], ctx: Ctx) -> bool:
    """A command as its words: past keywords and assignments, then by name."""
    words = _bare_words(given)
    if words and words[0] in ALONE:  # `done | sort`: the pipe already cut it off
        return len(words) == 1
    if words is None or not words:
        return words is not None
    if words[0] in ("for", "case", "select"):
        return True  # `for x in ...`: only names things; the body is its own segments
    if any(words[: len(e.split())] == e.split() for e in ctx.extra if e.strip()):
        return True
    name = os.path.basename(words[0])
    if name != words[0] and not re.match(r"/(?:usr/)?(?:local/)?s?bin/", words[0]):
        return False
    if name != words[0]:  # by its path, a program is not the one that is locked away
        ctx = ctx.elsewhere()
    return _command(name, words[1:], ctx)


def _in_sandbox(name: str, args: list[str], ctx: Ctx) -> bool | None:
    """The verdict on what the read-only sandbox makes harmless; None for the rest."""
    if name not in ctx.locked:
        return None
    if name != "git":
        return True
    asked = _leading(name, args)  # what changes or needs the network would only fail
    return asked[:1] not in ([f] for f in GIT_FAR) and _subcommand(name, asked)


def _command(name: str, args: list[str], ctx: Ctx) -> bool:
    if ctx.locked:
        found = _in_sandbox(name, args, ctx)
        if found is not None:
            return found
        args = _curl_saves(name, args, ctx)
    if name in EVALUATES and any("$(" in a or "`" in a for a in args):
        return False
    if any(re.match(NEVER[name], a) for a in args if name in NEVER):
        return False
    if name in ANY:
        return True
    if any(HELD in a or (ctx.unknown and "$" in a) for a in _trusted(name, args)):
        return False
    if name in CHECKS:
        return CHECKS[name](args)
    if name in SUBCOMMANDS:
        return _with_subcommand(name, _leading(name, args), ctx)
    return _wrapper(name, args, ctx)


def _wrapper(name: str, args: list[str], ctx: Ctx) -> bool:
    """A command that runs another, judged by that one."""
    if name == "xargs":  # what it adds to the command is not in the text
        inner = _skip(args, {"-I", "-n", "-P", "-d", "-L", "-s"}) or ["echo"]
        return inner[0] in ANY - EVALUATES and inner[0] not in NEVER
    if name not in WRAPPERS or (name == "sudo" and not ctx.root):
        return False
    found = WRAPPERS[name](args)
    if found is None:
        return False
    # These set PATH anew, so the locked programs would not be the ones that run.
    login = name in ("bash", "sh", "dash") and "l" in args[0]
    far = login or name in ("zsh", "ssh", "sudo", "ansible")
    inside = ctx.elsewhere() if far else ctx.deeper()
    return _text(found, inside) if isinstance(found, str) else _words(found, inside)


def _with_subcommand(name: str, rest: list[str], ctx: Ctx) -> bool:
    """`docker ps`, or `docker exec c <command>` judged by the command."""
    if name in GUESTS and _is_exec(rest):
        guest = _guest(name, rest[rest.index("exec") + 1 :])
        return bool(guest) and _words(guest, ctx.elsewhere())
    return _subcommand(name, rest)


def _trusted(name: str, args: list[str]) -> list[str]:
    """The arguments that must be plain text: all of them, but the command given to `ssh`
    and the like is judged by itself."""
    if name == "ssh":
        return args[: len(args) - len(_after_ssh_options(args)) + 1]
    return [] if name in WRAPPERS else args


def _leading(name: str, args: list[str]) -> list[str]:
    """`args` from the subcommand on (options before it, and their values, dropped)."""
    valued = VALUED.get(name, set())
    rest = _skip(args, valued)
    if name in ("docker", "podman") and rest[:1] == ["compose"]:
        rest = ["compose", *_skip(rest[1:], valued)]
    return rest


def _is_exec(rest: list[str]) -> bool:
    return rest[:1] == ["exec"] or (
        rest[1:2] == ["exec"] and rest[0] in ("compose", "container", "guest")
    )


def _guest(name: str, args: list[str]) -> list[str]:
    """The command of `docker exec c cmd`, `pct exec 103 -- cmd`, `kubectl exec p -c c -- cmd`."""
    after = _skip(args, EXEC_WITH_VALUE, 1)
    if name == "kubectl":
        after = _skip(after, EXEC_WITH_VALUE) if after[:1] != ["--"] else after[1:]
        return after
    if name in ("qm", "pct"):  # their options may follow the id, up to `--`
        return after[after.index("--") + 1 :] if "--" in after else []
    return after[1:] if after[:1] == ["--"] else after


def _subcommand(name: str, rest: list[str]) -> bool:
    """Whether what follows the options is a looking subcommand."""
    if not rest:
        return name in BARE
    special = SPECIAL.get((name, rest[0]))
    if special is not None:
        return special(rest[1:])
    if name == "gh" and any(re.match(r"-t|--show-t", a) for a in rest):
        return False
    singles, *phrases = SUBCOMMANDS[name].split("|")
    if name in PHRASES_ONLY:
        phrases, singles = [singles, *phrases], ""
    if rest[0] in singles.split():
        return True
    return any(_starts(rest, phrase.split()) for phrase in phrases)


def _starts(rest: list[str], words: list[str]) -> bool:
    return len(rest) >= len(words) and all(
        w in ("*", r) for w, r in zip(words, rest, strict=False)
    )


def _git_names(what: str, args: list[str]) -> bool:
    """`git branch`, `git tag` and `git remote` when they list."""
    if what == "remote":
        return args[:1] in ([], ["-v"], ["show"], ["get-url"])
    listing = {"-l", "--list"} & set(args)
    shown = r"-(?:a|r|v|vv|l|n\d*)|--(?:all|remotes|list|show-current|no-color|sort=[\w:-]+|contains|merged|no-merged)"
    return all(
        re.fullmatch(shown, a) if a.startswith("-") else bool(listing) for a in args
    )


def _git_fetch(args: list[str]) -> bool:
    """A fetch that moves no local branch: no refspec with `:` or `+`."""
    return not any(
        a.startswith("+") or (":" in a and not re.match(r"\w+://|git@", a))
        for a in args
    )


# Subcommands judged by their arguments.
SPECIAL: dict[tuple[str, str], Callable[[list[str]], bool]] = {
    ("git", "branch"): lambda a: _git_names("branch", a),
    ("git", "tag"): lambda a: _git_names("tag", a),
    ("git", "remote"): lambda a: _git_names("remote", a),
    ("git", "fetch"): _git_fetch,
    ("git", "reflog"): lambda a: a[:1] in ([], ["show"]),
    ("resolvectl", "dns"): lambda a: len(a) <= 1,
    ("resolvectl", "domain"): lambda a: len(a) <= 1,
}


# ---- commands that run another ------------------------------------------------------------------


def _skip(
    args: list[str], valued: set[str] | frozenset[str], positional: int = 0
) -> list[str]:
    """`args` past the leading options (and their values) and `positional` more words."""
    index = 0
    while index < len(args) and args[index].startswith("-") and args[index] != "--":
        index += 2 if args[index] in valued else 1
    index += args[index : index + 1] == ["--"]
    return args[index + positional :]


def _after_ssh_options(args: list[str]) -> list[str]:
    """From the host on."""
    return _skip(args, SSH_WITH_VALUE)


def _ssh(args: list[str]) -> str | None:
    """The remote command, None when there is none or an option does more than connect."""
    after = _after_ssh_options(args)
    options = args[: len(args) - len(after)]
    for index, option in enumerate(options):
        if (
            not option.startswith("-")
            and options[index - 1] == "-o"
            and not SSH_OPTION.match(option)
        ):
            return None
        if (
            option.startswith("-o")
            and option != "-o"
            and not SSH_OPTION.match(option[2:])
        ):
            return None
        if (
            option.startswith("-")
            and re.match(r"-[a-zA-Z]*[LRDwFESOWfNMQ]", option)
            and option[:2] != "-o"
        ):
            return None
    return " ".join(after[1:]) or None


def _shell(args: list[str]) -> str | None:
    return args[1] if len(args) == 2 and re.fullmatch(r"-[lec]*c", args[0]) else None


def _env(args: list[str]) -> list[str] | None:
    return None if args[:1] and args[0].startswith("-") else args


def _ansible(args: list[str]) -> str | list[str] | None:
    """An ad-hoc run: a looking module, or a command that only looks."""
    module, given, index = "command", "", 0
    while index < len(args):
        word = args[index]
        if word in ("-m", "--module-name", "-a", "--args") and index + 1 < len(args):
            module, given = (
                (args[index + 1], given)
                if word in ("-m", "--module-name")
                else (module, args[index + 1])
            )
            index += 1
        index += 1
    module = module.removeprefix("ansible.builtin.")
    if "{{" in " ".join(args):  # a template can run anything
        return None
    if module in (
        "ping",
        "setup",
        "stat",
        "debug",
        "service_facts",
        "package_facts",
        "getent",
    ):
        return ["true"]
    return given if module in ("command", "shell") and given else None


WRAPPERS: dict[str, Callable[[list[str]], str | list[str] | None]] = {
    "ssh": _ssh,
    "bash": _shell,
    "sh": _shell,
    "zsh": _shell,
    "dash": _shell,
    "timeout": lambda a: _skip(a, {"-k", "-s", "--kill-after", "--signal"}, 1) or None,
    "nice": lambda a: _skip(a, {"-n"}) or None,
    "ionice": lambda a: _skip(a, {"-c", "-n"}) or None,
    "stdbuf": lambda a: _skip(a, {"-i", "-o", "-e"}) or None,
    "command": lambda a: ["true"] if a[:1] in (["-v"], ["-V"]) else a or None,
    "sudo": lambda a: (
        ["true"] if a == ["-l"] else _skip(a, {"-u", "-g", "--user", "--group"}) or None
    ),
    "env": _env,
    "ansible": _ansible,
}


# ---- commands judged by their arguments ----------------------------------------------------------


def _without(*patterns: str) -> Callable[[list[str]], bool]:
    """No argument starts with a match of any pattern."""
    regexes = [re.compile(p) for p in patterns]
    return lambda args: not any(r.match(a) for r in regexes for a in args)


CURL_LONG = re.compile(
    r"--(?:silent|show-error|fail|fail-with-body|location|head|get|max-time|connect-timeout|insecure|"
    r"header|user-agent|write-out|include|verbose|compressed|resolve|cacert|retry|retry-delay|url|"
    r"http1\.1|http2|user|ipv4|ipv6|noproxy|referer|range|tlsv1\.[23]|no-progress-meter)(?:=.*)?"
)


def _curl(args: list[str]) -> bool:
    """A GET or HEAD whose answer goes to the output or /dev/null."""
    if any("%output" in a or "%{stderr}%" in a for a in args):
        return False
    asks = any(re.fullmatch(r"-[a-zA-Z]*G[a-zA-Z]*|--get", a) for a in args)
    return all(
        _curl_option(word, args[i + 1] if i + 1 < len(args) else "", asks)
        for i, word in enumerate(args)
        if word.startswith("-")
    )


def _curl_saves(name: str, args: list[str], ctx: Ctx) -> list[str]:
    """The arguments of a curl without the options that save the answer in the work folder."""
    if name != "curl" or ctx.moved:
        return args
    out: list[str] = []
    index = 0
    while index < len(args):
        word, after = args[index], args[index + 1 : index + 2]
        short = re.fullmatch(r"-([a-zA-Z#]*)o", word)
        if (short or word == "--output") and after and PLAIN_FILE.fullmatch(after[0]):
            out += [f"-{short.group(1)}"] if short and short.group(1) else []
            index += 2
            continue
        named = re.fullmatch(r"-([sSfLkgiIv#46]*)O([sSfLkgiIv#46]*)", word)
        if named:
            word = f"-{named.group(1)}{named.group(2)}"
        if word not in ("-", "--remote-name"):
            out.append(word)
        index += 1
    return out


def _curl_option(word: str, after: str, asks: bool) -> bool:
    """One option with the word after it; `asks`: the data goes into the address (-G)."""
    if word.startswith("--"):
        if word in ("--request", "--output"):
            return _curl_value(word[2:], after)
        data = re.fullmatch(r"--data(?:-urlencode|-raw)?", word)
        return bool(CURL_LONG.fullmatch(word) or (asks and data and "@" not in after))
    found = re.match(r"-([a-zA-Z#0-9]*?)([XodFTKcODQ:])(.*)", word)
    if not found:
        return True
    value = found.group(3) or after
    if found.group(2) == "d":
        return asks and "@" not in value
    return _curl_value(found.group(2), value)


def _curl_value(option: str, value: str) -> bool:
    if option in ("X", "request"):
        return value in ("GET", "HEAD", "OPTIONS")
    return option in ("o", "output") and bool(re.fullmatch(r"-|/dev/null", value))


SED_PLAIN = re.compile(
    r"\s*(?:[\d,$~+ ]*|/[^/\n]*/(?:,(?:/[^/\n]*/|\d+|\$))?)\s*[pdq=]\s*"
)
SED_CHANGE = re.compile(
    r"\s*(?:[\d,$]*|/[^/\n]*/)s([/|#,])(?:(?!\1)[^\n])*\1(?:(?!\1)[^\n])*\1[gIp\d]*\s*"
)


def _sed(args: list[str]) -> bool:
    """Printing lines or a plain substitution, to the output."""
    if any(
        re.match(
            r"-[a-zA-Z]*[if]|-[a-zA-Z]*e.|--(?!quiet$|silent$|regexp-extended$)", a
        )
        for a in args
    ):
        return False
    scripts = [a for a in args if not a.startswith("-")][:1]
    scripts += [
        args[i + 1] for i, a in enumerate(args[:-1]) if re.fullmatch(r"-[a-zA-Z]*e", a)
    ]
    return all(
        SED_PLAIN.fullmatch(part) or SED_CHANGE.fullmatch(part)
        for script in scripts
        for part in ([script] if SED_CHANGE.fullmatch(script) else script.split(";"))
    )


def _awk(args: list[str]) -> bool:
    """A program that prints: no command run, no file written."""
    index = 0
    while index < len(args) and args[index].startswith("-"):
        if not re.match(r"-[vF]", args[index]):
            return False
        index += 2 if len(args[index]) == 2 else 1
    program = args[index] if index < len(args) else ""
    if re.search(
        r"system|getline|close|fflush|@|\bprintf?\b[^;{}\n]*\|(?!\|)", program
    ):
        return False
    code = re.sub(r'"(?:\\.|[^"\\])*"', "S", program)
    code = re.sub(r"(^|[{;(,!~&\n])\s*/(?:\\.|[^/\\\n])+/", r"\1R", code).replace(
        "||", " "
    )
    return "|" not in code and not re.search(r"print[^;{}\n]*>", code)


def _find(args: list[str]) -> bool:
    if any(re.match(r"-(?:ok|delete|fprint|fls)", a) for a in args):
        return False
    runs = [args[i + 1 : i + 2] for i, a in enumerate(args) if a.startswith("-exec")]
    return all(r and r[0] in ANY - EVALUATES and r[0] not in NEVER for r in runs)


def _playbook(args: list[str]) -> bool:
    dry = {
        "--check",
        "-C",
        "--syntax-check",
        "--list-tasks",
        "--list-hosts",
        "--list-tags",
    }
    return args == ["--version"] or (
        bool(dry & set(args)) and "{{" not in " ".join(args)
    )


def _ip(args: list[str]) -> bool:
    if any(re.match(r"-b(?!r)|-batch|-force", a) for a in args):
        return False
    words = _skip(args, {"-n", "-netns", "-f", "-family"})
    return len(words) < 2 or words[1] in ("show", "list", "ls", "get")


def _iptables(args: list[str]) -> bool:
    return (
        bool(args)
        and all(
            re.fullmatch(
                r"-[LSnvx]+|--line-numbers|--list|--list-rules|-t|[a-zA-Z_][\w-]*", a
            )
            for a in args
        )
        and args != ["-t"]
    )


def _gh_api(args: list[str]) -> bool:
    if args[:1] != ["api"]:
        return _subcommand("gh", _leading("gh", args))
    return not any(
        re.match(r"-(?:X|f|F)|--(?:method|field|raw-field|input)", a) for a in args
    )


WG_SHOWN = frozenset(
    {"latest-handshakes", "transfer", "endpoints", "peers", "allowed-ips"}
)
NVIDIA_SHOWS = re.compile(
    r"-q|-L|-x|-i|-d|-l|-lms|-l=\d+|--(?:query|format|id|display|loop)(?:-[a-z-]+)?(?:=[\w.,-]+)?|"
    r"--list-gpus|dmon|pmon|topo|-m|-s|-c|-o|\d+|[A-Z][A-Z_,]*|[a-z]{1,8}"
)


def _smartctl(args: list[str]) -> bool:
    """Reading a disk's state, not setting anything on it or starting a test."""
    index = 0
    while index < len(args):
        word, after = args[index], args[index + 1] if index + 1 < len(args) else ""
        if word in ("-n", "-d", "-l", "-f", "-T"):
            if not re.fullmatch(r"[\w+,]+", after) or (
                word == "-l" and re.search(r",\d", after)
            ):
                return False
            index += 1
        elif not re.fullmatch(
            r"-[aiHxAcj]+|--(?:all|info|health|xall|attributes|capabilities|json(?:=\w+)?|scan|scan-open)|/dev/[\w./-]+",
            word,
        ):
            return False
        index += 1
    return True


def _tar(args: list[str]) -> bool:
    """Listing an archive."""
    first = "".join(args[:1])
    return bool(re.fullmatch(r"-?[tvfzjJa]*t[tvfzjJa]*|--list", first)) and all(
        re.fullmatch(r"-[fvzjJa]+|--(?:verbose|gzip|xz|zstd|bzip2|wildcards)|[^-].*", a)
        for a in args[1:]
    )


CHECKS: dict[str, Callable[[list[str]], bool]] = {
    "journalctl": _without(
        r"--(?:v(?!er)|ro|re(?!verse)|se|u(?!nit|ser)|sy(?!stem)|sm|fl)"
    ),
    "sort": _without(r"-[a-zA-Z]*[oTS]", r"--(?:o|co|t|b|files)"),
    "uniq": lambda a: len([x for x in a if not x.startswith("-")]) <= 1,
    "tree": _without(r"-[a-zA-Z]*[oR]", r"--o"),
    "yq": _without(r"-[a-zA-Z]*i", r"--in-?place", r"-s"),
    "dmesg": _without(r"-[a-zA-Z]*[cCDEn]", r"--(?:c|console|read)"),
    "less": _without(r"-[a-zA-Z]*[oOkP]", r"--(?:log|LOG|lesskey)", r"\+"),
    "rg": _without(r"--(?:pre|hostname-bin|search-zip)"),
    "kill": lambda a: a[:1] in (["-0"], ["-l"]),
    "mount": lambda a: a in ([], ["-l"]),
    "hostname": lambda a: all(re.fullmatch(r"-[fsdiIAy]", x) for x in a),
    "set": lambda a: all(re.fullmatch(r"[-+][euxo]+|pipefail", x) for x in a),
    "fdisk": lambda a: a[:1] == ["-l"],
    "sfdisk": lambda a: a[:1] in (["-l"], ["-d"]),
    "parted": lambda a: a == ["-l"],
    "wipefs": lambda a: all(x.startswith("/dev/") for x in a),
    "sysctl": lambda a: all(re.fullmatch(r"-[aenNr]+|[a-z][\w./-]*", x) for x in a),
    "swapon": lambda a: a[:1] in (["-s"], ["--show"], ["--summary"]),
    "mdadm": lambda a: (
        a[:1] in (["-D"], ["--detail"], ["-E"], ["--examine"], ["-Q"], ["--query"])
        and all(
            re.fullmatch(r"/dev/\S+|--(?:scan|brief|export|test)", x) for x in a[1:]
        )
    ),
    "ethtool": lambda a: (
        bool(re.fullmatch(r"-[iSkgacmTx]|[a-z][\w.@-]*", "".join(a[:1])))
        and len(a) <= 2
        and (a[0].startswith("-") or len(a) == 1)
    ),
    "dmidecode": _without(r"--dump"),
    "lshw": _without(r"-dump", r"-X"),
    "wg": lambda a: (
        a[:1] in ([], ["show"])
        and len(a) <= 3
        and (len(a) < 3 or a[2] in WG_SHOWN)
        and a[1:2] not in (["dump"], ["private-key"], ["preshared-keys"])
    ),
    "showmount": lambda a: a[:1] in (["-e"], ["-a"], ["-d"], ["--exports"]),
    "dpkg-query": lambda a: (
        a[:1] in (["-W"], ["-l"], ["-s"], ["-L"], ["-S"], ["--show"])
    ),
    "tar": _tar,
    "top": lambda a: any(re.match(r"-[a-zA-Z]*b", x) for x in a),
    "nmap": lambda a: all(
        re.fullmatch(
            r"-s[TSVnLP]|-P[nE]|-n|-p[\d,-]*|-T[0-5]|-F|-v|--(?:top-ports|open|reason|"
            r"host-timeout|max-retries)(?:=\w+)?|--version|[\w$][\w.,:/$-]*",
            x,
        )
        for x in a
    ),
    "nc": lambda a: (
        any(re.fullmatch(r"-[a-zA-Z]*z[a-zA-Z]*", x) for x in a)
        and not any(re.match(r"-[a-zA-Z]*[eco]|--", x) for x in a)
    ),
    "find": _find,
    "awk": _awk,
    "gawk": _awk,
    "mawk": _awk,
    "sed": _sed,
    "curl": _curl,
    "wget": lambda a: (
        (
            any(x in ("--spider", "-O-", "-qO-") for x in a)
            or any(a[i : i + 2] in (["-O", "-"], ["-qO", "-"]) for i in range(len(a)))
        )
        and all(
            re.fullmatch(
                r"--spider|-|-q?O-?|-q|-nv|-S|-[Tt]\d+|--(?:timeout|tries)=\d+|[^-].*",
                x,
            )
            for x in a
        )
    ),
    "ip": _ip,
    "iptables": _iptables,
    "ip6tables": _iptables,
    "crontab": lambda a: "-l" in a and not {"-r", "-e", "-i"} & set(a),
    "passwd": lambda a: a[:1] in (["-S"], ["--status"]),
    "service": lambda a: a[1:] == ["status"] or a == ["--status-all"],
    "ansible-playbook": _playbook,
    "dpkg": lambda a: (
        bool(a)
        and bool(
            re.match(
                r"-[lLsSpV]|--(?:list|status|search|get-selections|print|verify|compare)",
                a[0],
            )
        )
    ),
    "rpm": lambda a: (
        bool(a)
        and a[0].startswith("-q")
        and not any(
            re.match(
                r"--(?:pipe|define|undefine|eval|macros|rcfile|load|root)|-[DE]", x
            )
            for x in a
        )
    ),
    "smartctl": _smartctl,
    "nvidia-smi": lambda a: all(re.fullmatch(NVIDIA_SHOWS, x) for x in a),
    "openssl": lambda a: (
        a[:1] in (["s_client"], ["x509"], ["version"])
        and not any(
            re.match(
                r"-(?:out|signkey|CA|key|req|engine|provider|writerand|keylog|sess_out|keymat)",
                x,
            )
            for x in a
        )
    ),
    "python3": lambda a: a == ["-m", "json.tool"] or a == ["--version"],
    "gh": _gh_api,
}
