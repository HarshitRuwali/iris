"""The native engine's tools: a shell, files, web pages, skills, plans, and whatever the MCP
servers and the other agents add.

A small set on purpose. Each tool's description is sent with every model call, and the shell
already does what a dozen narrow tools would. Nothing here decides whether a call is
allowed: the policy has judged it before `Toolbox.run` is reached.

A command gets a short, fixed environment, so no key the server holds can be read by it.
"""

from __future__ import annotations

import asyncio
import contextlib
import html.parser
import logging
import os
import pathlib
import re
import shutil
import signal
import tempfile
import urllib.request
import uuid
from collections.abc import Awaitable, Callable
from typing import Any, NamedTuple

_log = logging.getLogger("iris_claude_runs.localtools")

SHELL_TIMEOUT_S = 120
SHELL_TIMEOUT_MAX_S = 3600
OUTPUT_MAX = 16_000  # characters of one result the model sees
SKILL_MAX = 60_000
READ_MAX_BYTES = 10 << 20
READ_LINES = 2000
FETCH_MAX_BYTES = 5 << 20
FETCH_TIMEOUT_S = 30
ENV_KEPT = (
    "HOME",
    "USER",
    "LOGNAME",
    "PATH",
    "SHELL",
    "LANG",
    "LC_ALL",
    "TZ",
    "TERM",
    "TMPDIR",
    "XDG_RUNTIME_DIR",
    "DBUS_SESSION_BUS_ADDRESS",
    "HERMES_HOME",
)
PLAN_TOOL = "ProposePlan"
READ_ONLY = re.compile(
    r"Read-only file system|Network is unreachable|Temporary failure in name resolution|"
    r"Operation not permitted|EROFS|ENETUNREACH|EAI_AGAIN"
)
READ_ONLY_HINT = (
    "[This ran read-only: only your working folder can be written, and scripts have no "
    "network. Fetch with curl -o first; a real change needs ProposePlan.]"
)
MARK = "IRIS_CALL"  # in the environment of every process of a call
FETCHES = asyncio.Semaphore(8)  # nosafe: SAFE401

Result = tuple[str, bool]  # the text the model gets, and whether the call failed


class Where(NamedTuple):
    """The directory a call runs in, the session it belongs to, and the sandbox command its
    shell is started with."""

    cwd: str
    session: str
    wrap: tuple[str, ...] = ()
    notes: list[str] | None = None  # what the call did so far, for one that is stopped


Handler = Callable[[dict[str, Any], Where], Awaitable[Result]]


def schema(required: str, **properties: tuple[str, str]) -> dict[str, Any]:
    """A JSON schema: `required` names, then each property as (type, description)."""
    return {
        "type": "object",
        "properties": {
            name: {"type": kind, "description": text}
            for name, (kind, text) in properties.items()
        },
        "required": required.split(),
    }


def definition(name: str, description: str, spec: dict[str, Any]) -> dict[str, Any]:
    """A tool as the Messages API declares it."""
    return {"name": name, "description": description, "input_schema": spec}


TYPES: dict[str, type | tuple[type, ...]] = {
    "string": str,
    "integer": int,
    "number": (int, float),
    "boolean": bool,
    "array": list,
    "object": dict,
}


def bad_input(tools: list[dict[str, Any]], name: str, given: dict[str, Any]) -> str:
    """What is wrong with a call's arguments, "" when nothing is. The model wrote them, so
    they are checked before anything acts on them."""
    tool = next((t for t in tools if t["name"] == name), None)
    if tool is None:
        return f"There is no tool named {name}."
    if "INVALID_JSON" in given:
        return "The arguments were not valid JSON. Call the tool again."
    spec = tool["input_schema"]
    missing = [k for k in spec.get("required") or [] if given.get(k) in (None, "")]
    if missing:
        return f"Missing: {', '.join(missing)}."
    for key, value in given.items():
        wanted = (spec.get("properties") or {}).get(key, {}).get("type")
        kinds = TYPES.get(wanted) if isinstance(wanted, str) else None
        wrong_bool = isinstance(value, bool) and wanted in ("integer", "number")
        if value is not None and kinds and (not isinstance(value, kinds) or wrong_bool):
            return f"'{key}' must be of type {wanted}."
    return ""


def clip(text: str, limit: int = OUTPUT_MAX) -> str:
    """`text`, its middle left out when it is too long (errors tend to be at the end)."""
    if len(text) <= limit:
        return text
    head, tail = limit // 3, limit - limit // 3
    left_out = len(text) - limit
    return f"{text[:head]}\n[... {left_out} characters left out ...]\n{text[-tail:]}"


# ---- the shell ------------------------------------------------------------------------------


def shell_env() -> dict[str, str]:
    """The environment of a command: the names in ENV_KEPT and nothing else."""
    kept = {k: os.environ[k] for k in ENV_KEPT if k in os.environ}
    return {**kept, "PAGER": "cat", "GIT_TERMINAL_PROMPT": "0", "SYSTEMD_PAGER": "cat"}


async def _drain(stream: asyncio.StreamReader, kept: bytearray) -> int:
    """Read a stream to its end, keeping its start and its latest part; bytes dropped."""
    dropped, half = 0, OUTPUT_MAX * 2
    while chunk := await stream.read(65536):
        kept += chunk
        extra = len(kept) - 2 * half
        if extra > 0:
            del kept[half : half + extra]
            dropped += extra
    return dropped


def _kill(process: asyncio.subprocess.Process, mark: str) -> None:
    """Kill the command and everything it started, also what left its process group: every
    process of a call has the call's mark in its environment."""
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(process.pid, signal.SIGKILL)
    for _ in range(3):  # one that was starting another is found on the next pass
        found = [
            int(p.name)
            for p in pathlib.Path("/proc").glob("[0-9]*")
            if _marked(p, mark)
        ]
        for pid in found:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.kill(pid, signal.SIGKILL)
        if not found:
            break


def _marked(process: pathlib.Path, mark: str) -> bool:
    try:
        return mark.encode() in (process / "environ").read_bytes()
    except OSError:
        return False


async def _start(
    command: str, where: Where, mark: str
) -> tuple[asyncio.subprocess.Process, asyncio.StreamReader, asyncio.ReadTransport]:
    """Start a command; it, its output, and what to close when no more output is wanted.
    The pipe is made here, so the end of the command is seen as soon as it ends, whoever else
    still holds the pipe."""
    reading, writing = os.pipe()
    out = asyncio.StreamReader()
    pipe = os.fdopen(reading, "rb", buffering=0)
    transport, _ = await asyncio.get_running_loop().connect_read_pipe(
        lambda: asyncio.StreamReaderProtocol(out), pipe
    )
    try:
        process = await asyncio.create_subprocess_exec(
            *where.wrap,
            "bash",
            "-c",
            command,
            cwd=where.cwd,
            env={**shell_env(), MARK: mark},
            stdin=asyncio.subprocess.DEVNULL,
            stdout=writing,
            stderr=writing,
            start_new_session=True,
        )
    except BaseException:
        transport.close()
        raise
    finally:
        os.close(writing)
    return process, out, transport


async def shell(given: dict[str, Any], where: Where) -> Result:
    """Run a command with bash; its output and, when not 0, its exit status."""
    limit = min(int(given.get("timeout") or SHELL_TIMEOUT_S), SHELL_TIMEOUT_MAX_S)
    mark = uuid.uuid4().hex
    process, out, transport = await _start(given["command"], where, mark)
    kept = bytearray()
    reader = asyncio.create_task(_drain(out, kept))
    late = False
    try:
        # The command's end, not its output's: something it left running holds the pipe open.
        await asyncio.wait_for(process.wait(), max(1, limit))
        await asyncio.wait({reader}, timeout=1)
    except asyncio.TimeoutError:
        late = True
    finally:
        if process.returncode is None:
            _kill(process, f"{MARK}={mark}")
            await process.wait()
        if not reader.done():
            reader.cancel()
        transport.close()  # what is left running has nobody to talk to
    dropped = reader.result() if reader.done() and not reader.cancelled() else 0
    text = clip(kept.decode("utf-8", "replace").rstrip())
    if dropped:
        text += f"\n[{dropped} bytes of output were not kept]"
    if late:
        return f"{text}\n[killed after {limit} s; pass a longer timeout]".strip(), True
    if process.returncode:
        return f"{text}\n[exit status {process.returncode}]".strip(), True
    return text or "(no output)", False


# ---- files ----------------------------------------------------------------------------------


def _file(given: dict[str, Any], where: Where) -> pathlib.Path:
    """The file a call names, resolved the way the policy resolved it."""
    name = given["file_path"].strip()
    if name.startswith("~/"):
        name = f"{pathlib.Path.home()}{name[1:]}"
    path = pathlib.Path(name)
    return path if path.is_absolute() else pathlib.Path(where.cwd) / path


async def read_file(given: dict[str, Any], where: Where) -> Result:
    """Some lines of a text file, numbered."""
    path = _file(given, where)
    if not path.is_file():
        return f"There is no file {path}.", True
    if path.stat().st_size > READ_MAX_BYTES:
        return (
            "The file is too large to read whole; use the shell (sed -n, tail).",
            True,
        )
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    start = max(int(given.get("offset") or 1), 1)
    count = max(int(given.get("limit") or READ_LINES), 1)
    part = lines[start - 1 : start - 1 + count]
    text = "\n".join(f"{n}\t{line}" for n, line in enumerate(part, start))
    more = len(lines) - (start - 1 + len(part))
    note = f"\n[{more} more lines]" if more > 0 else ""
    return clip(text) + note or "(empty)", False


async def write_file(given: dict[str, Any], where: Where) -> Result:
    """Write a whole file."""
    path = _file(given, where)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(given["content"], encoding="utf-8")
    return f"Wrote {path}.", False


async def edit_file(given: dict[str, Any], where: Where) -> Result:
    """Replace one exact piece of text, which must occur once."""
    path = _file(given, where)
    if not path.is_file():
        return f"There is no file {path}.", True
    text = path.read_text(encoding="utf-8")
    found = text.count(given["old_string"])
    if found != 1:
        return f"old_string occurs {found} times; it must occur exactly once.", True
    path.write_text(
        text.replace(given["old_string"], given.get("new_string") or ""), "utf-8"
    )
    return f"Edited {path}.", False


# ---- web pages ------------------------------------------------------------------------------


class _Text(html.parser.HTMLParser):
    """The readable text of a page."""

    SKIPPED = frozenset({"script", "style", "noscript", "svg", "template"})
    BREAKS = frozenset(
        [
            "p",
            "div",
            "br",
            "li",
            "tr",
            "h1",
            "h2",
            "h3",
            "h4",
            "h5",
            "h6",
            "section",
            "article",
            "pre",
        ]
    )

    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self.hidden = 0

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        self.hidden += tag in self.SKIPPED
        if tag in self.BREAKS:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in self.SKIPPED and self.hidden:
            self.hidden -= 1

    def handle_data(self, data: str) -> None:
        if not self.hidden:
            self.parts.append(data)


def page_text(body: str) -> str:
    """The text of an HTML page, without markup or blank runs."""
    parser = _Text()
    parser.feed(body)
    text = re.sub(r"[ \t\r\f\v]+", " ", "".join(parser.parts))
    return re.sub(r"\s*\n\s*", "\n", text).strip()


def _fetch(url: str) -> Result:
    request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(request, timeout=FETCH_TIMEOUT_S) as reply:
        raw = reply.read(FETCH_MAX_BYTES)
        kind = reply.headers.get_content_type()
        charset = reply.headers.get_content_charset() or "utf-8"
    try:
        text = raw.decode(charset, "replace")
    except LookupError:
        text = raw.decode("utf-8", "replace")
    if kind == "text/html":
        text = page_text(text)
    elif not (kind.startswith("text/") or kind.endswith(("json", "xml"))):
        return f"Not a text page ({kind}).", True
    return clip(text) or "(empty page)", False


async def fetch(given: dict[str, Any], where: Where) -> Result:
    """A web page as text."""
    if not re.match(r"https?://", given["url"]):
        return "Only http and https addresses can be fetched.", True
    async with FETCHES:
        return await asyncio.to_thread(_fetch, given["url"])


# ---- plans ----------------------------------------------------------------------------------


async def run_plan(given: dict[str, Any], where: Where) -> Result:
    """Run an approved plan: exactly the commands the owner was shown, in order, up to the
    first that fails, in a new folder that holds only the files shown with them. (Reached
    only after the yes.) What each step did is noted as it ends, so a stop halfway does not
    leave the model guessing."""
    commands = [c.strip() for c in given["commands"] if str(c).strip()]
    folder = tempfile.mkdtemp(prefix="plan-", dir=_plans(where))
    inside = (*where.wrap, "--bind", folder, where.cwd) if where.wrap else ()
    notes = where.notes if where.notes is not None else []
    place = where._replace(cwd=where.cwd if where.wrap else folder, wrap=inside)
    try:
        for entry in given.get("files") or []:
            path = pathlib.Path(folder) / entry["name"]
            path.write_text(entry["content"], encoding="utf-8")
        for number, command in enumerate(commands, 1):
            notes.append(f"Step {number} was started: $ {command}")
            step = {"command": command, "timeout": SHELL_TIMEOUT_MAX_S}
            text, failed = await shell(step, place)
            notes[-1] = f"$ {command}\n{clip(text, OUTPUT_MAX // len(commands))}"
            if failed:
                left = len(commands) - number
                note = f"Step {number} failed; the {left} after it were not run."
                return "\n\n".join([*notes, note]), True
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    done = "The owner approved the plan and every step ran."
    return "\n\n".join([*notes, done]), False


def _plans(where: Where) -> str:
    """The folder plans get theirs in: beside the work directory, out of a command's reach."""
    parent = pathlib.Path(where.cwd).parent / "plans"
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    return str(parent)


BUILT_IN: list[tuple[dict[str, Any], Handler]] = [
    (
        definition(
            "Bash",
            "Run a shell command and get its output. Use it for anything a terminal does: "
            "checking hosts and services, reading logs, git, curl, ssh. Combine related "
            "checks in one command, and print only what you need: count, filter, head. Your "
            "working folder, where it starts, keeps files between calls.",
            schema(
                "command",
                command=("string", "The command, run by bash"),
                timeout=("integer", "Seconds before it is killed (120; at most 3600)"),
            ),
        ),
        shell,
    ),
    (
        definition(
            "Read",
            "Read a text file, with line numbers.",
            schema(
                "file_path",
                file_path=("string", "The file"),
                offset=("integer", "First line (1)"),
                limit=("integer", "How many lines (2000)"),
            ),
        ),
        read_file,
    ),
    (
        definition(
            "Write",
            "Write a whole file in the working directory.",
            schema(
                "file_path content",
                file_path=("string", "The file"),
                content=("string", "Its new content"),
            ),
        ),
        write_file,
    ),
    (
        definition(
            "Edit",
            "Replace one exact piece of text in a file of the working directory.",
            schema(
                "file_path old_string",
                file_path=("string", "The file"),
                old_string=("string", "The text to replace; it must occur once"),
                new_string=("string", "What replaces it"),
            ),
        ),
        edit_file,
    ),
    (
        definition(
            "WebFetch",
            "Get a web page as text.",
            schema("url", url=("string", "The full address")),
        ),
        fetch,
    ),
]
PLAN = definition(
    PLAN_TOOL,
    "Do a job that changes something: the owner is asked once, and after a yes the listed "
    "commands are run for you, in order, each in its own shell, stopping at the first that "
    "fails. They start in an empty folder that holds only the plan's own files, and it is "
    "removed afterwards. Do every read-only check first, list every command the job needs, "
    "and do not run them again afterwards. Never use it for commands that only look.",
    {
        "type": "object",
        "properties": {
            "summary": {
                "type": "string",
                "description": "What changes, on which host, what it interrupts, how to undo it",
            },
            "commands": {
                "type": "array",
                "items": {"type": "string"},
                "description": "The exact commands, in order",
            },
            "files": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                        "content": {"type": "string"},
                    },
                    "required": ["name", "content"],
                },
                "description": "Scripts or files the commands use, by name. The owner reads them",
            },
        },
        "required": ["summary", "commands"],
    },
)


# ---- skills ---------------------------------------------------------------------------------


def skill_line(folder: pathlib.Path) -> str:
    """`name: description` from a skill's front matter."""
    text = (folder / "SKILL.md").read_text(encoding="utf-8", errors="replace")
    found = re.search(r"^description:\s*(.+?)\s*$", text, re.MULTILINE)
    about = found.group(1).strip("\"'") if found else ""
    return f"{folder.name}: {about[:300]}"


def skill_tool(folders: dict[str, pathlib.Path]) -> tuple[dict[str, Any], Handler]:
    """The tool that opens one of the skills in `folders`."""
    listing = "\n".join(f"- {skill_line(f)}" for _, f in sorted(folders.items()))

    async def open_skill(given: dict[str, Any], where: Where) -> Result:
        folder = folders.get(given["skill"].strip())
        if folder is None:
            return f"There is no skill named {given['skill']}.", True
        text = (folder / "SKILL.md").read_text(encoding="utf-8", errors="replace")
        return f"Folder: {folder}\n\n{clip(text, SKILL_MAX)}", False

    about = (
        f"Open the instructions for a kind of task before doing it. Skills:\n{listing}"
    )
    return definition(
        "Skill", about, schema("skill", skill=("string", "The skill's name"))
    ), open_skill


# ---- the set --------------------------------------------------------------------------------


class Toolbox:
    """Every tool a session can be given. `extra` holds the tools of other parts (the other
    agents); `mcp` is the MCP hub, or None; `allowed(name)` says whether the policy could
    ever let an MCP tool run (one it never would is not offered)."""

    def __init__(
        self,
        skills: dict[str, pathlib.Path] | None = None,
        extra: list[tuple[dict[str, Any], Handler]] | None = None,
        mcp: Any = None,
        allowed: Callable[[str], bool] = lambda name: True,
        plans: bool = False,
        looking: tuple[str, ...] = (),
        runs_locked: Callable[[dict[str, Any]], bool] = lambda given: False,
    ) -> None:
        """`looking` starts the read-only sandbox; the shell calls `runs_locked` says yes to
        were let through because they run in it."""
        self.looking = looking
        self.runs_locked = runs_locked
        tools = [*BUILT_IN, *(extra or [])]
        if skills:
            tools.append(skill_tool(skills))
        if plans:
            tools.append((PLAN, run_plan))
        self.tools = {spec["name"]: (spec, run) for spec, run in tools}
        self.mcp = mcp
        self.allowed = allowed

    async def definitions(self) -> list[dict[str, Any]]:
        """The tools of a new session."""
        own = [spec for spec, _ in self.tools.values()]
        remote = await self.mcp.definitions() if self.mcp else []
        return own + [t for t in remote if self.allowed(t["name"])]

    async def run(self, name: str, given: dict[str, Any], where: Where) -> Result:
        """Run one call the policy has allowed."""
        if name == "Bash" and self.runs_locked(given):
            if not self.looking:  # never outside the sandbox it was allowed for
                return "The read-only sandbox is not there, so this was not run.", True
            text, failed = await shell(given, where._replace(wrap=self.looking))
            hint = failed and READ_ONLY.search(text)
            return f"{text}\n{READ_ONLY_HINT}" if hint else text, failed
        if name in self.tools:
            return await self.tools[name][1](given, where)
        if self.mcp:
            text, failed = await self.mcp.call(name, given)
            return clip(text), failed
        return f"There is no tool named {name}.", True
