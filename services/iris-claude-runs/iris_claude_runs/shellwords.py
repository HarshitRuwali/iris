"""What a shell command does, for the policy: its text without the parts that only look.

`grep shutdown /var/log/syslog` mentions a shutdown and causes none. Matching the rules
against such a command's words is what makes an assistant ask about harmless things, so the
segments whose command can only read are taken out first, also inside `ssh host '...'`,
`bash -c '...'` and `timeout 5 ...`. Anything that cannot be read with certainty (an open
quote, a here-document, a substitution, output sent to a file) is left in and judged whole.
"""

from __future__ import annotations

import os
import re
import shlex

# Commands that cannot change anything, whatever their arguments (output redirects are
# checked apart).
LOOKERS = frozenset(
    [
        "grep",
        "egrep",
        "fgrep",
        "zgrep",
        "cat",
        "head",
        "tail",
        "wc",
        "cut",
        "tr",
        "echo",
        "printf",
        "ls",
        "stat",
        "du",
        "df",
        "last",
        "journalctl",
        "uptime",
        "date",
        "true",
        "false",
        "pwd",
    ]
)
JOURNAL_CHANGES = re.compile(r"\s--(?:vacuum|rotate|flush|relinquish|setup|update)")
SUBSTITUTION = re.compile(r"\$\(|`|<\(|>\(|<<")
HARMLESS_REDIRECT = re.compile(r"[0-9&]?>{1,2}\s*(?:&[0-9]|/dev/null\b)")
KEYWORDS = frozenset(
    {"do", "then", "else", "elif", "if", "while", "until", "!", "time"}
)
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
SHELLS = frozenset({"sh", "bash", "zsh", "dash", "ksh"})
RUNNERS = frozenset({"docker", "podman", "pct", "kubectl", "qm"})  # `<name> ... exec`
EXEC_WITH_VALUE = frozenset(
    ["-e", "--env", "-u", "--user", "-w", "--workdir", "--env-file", "--timeout"]
)
MAX_DEPTH = 4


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
    """Whether the `&` at `index` belongs to a redirect (`2>&1`, `&>`)."""
    return text[index - 1 : index] in (">", "<") or text[index + 1 : index + 2] == ">"


def acting(text: str, depth: int = 0) -> str:
    """`text` without the segments that only look."""
    segments = split(text) if depth <= MAX_DEPTH else None
    if segments is None or "<<" in text:
        return text
    kept = [_judged(segment, depth) for segment in segments]
    return "\n".join(part for part in kept if part)


def _judged(segment: str, depth: int) -> str:
    """The part of one segment that has to be judged, "" for none."""
    try:
        words = shlex.split(segment.strip().lstrip("({ "))
    except ValueError:
        return segment
    while words and (words[0] in KEYWORDS or re.match(r"[A-Za-z_]\w*=", words[0])):
        words.pop(0)
    if not words or SUBSTITUTION.search(segment):
        return segment
    name = os.path.basename(words[0])
    if name in LOOKERS:
        writes = ">" in HARMLESS_REDIRECT.sub("", segment)
        changes = name == "journalctl" and JOURNAL_CHANGES.search(segment)
        return segment if writes or changes else ""
    inner = _inner(name, words[1:])
    if inner is None:
        return segment
    options, command = inner
    rest = ">" in HARMLESS_REDIRECT.sub("", _outside_quotes(segment))
    return "\n".join(
        p for p in (options, acting(command, depth + 1), segment if rest else "") if p
    )


def _outside_quotes(segment: str) -> str:
    return re.sub(r"'[^']*'|\"(?:\\.|[^\"\\])*\"", "", segment)


def _guest(args: list[str]) -> tuple[str, str] | None:
    """(options, command) of `docker exec c cmd`, `pct exec 103 -- cmd` and the like."""
    if "--" in args:
        index = args.index("--")
        return "", shlex.join(args[index + 1 :])
    index = args.index("exec") + 1
    while index < len(args) and args[index].startswith("-"):
        index += 2 if args[index] in EXEC_WITH_VALUE else 1
    return "", shlex.join(args[index + 1 :])


def _inner(name: str, args: list[str]) -> tuple[str, str] | None:
    """(options, command) of a command that runs another, None when it is not one."""
    if name == "ssh":
        index = 0
        while index < len(args) and args[index].startswith("-"):
            index += 2 if args[index] in SSH_WITH_VALUE else 1
        return " ".join(args[:index]), " ".join(args[index + 1 :])
    if name in RUNNERS and "exec" in args[:2]:
        return _guest(args)
    if name in SHELLS and len(args) == 2 and re.fullmatch(r"-l?c", args[0]):
        return "", args[1]
    if name == "timeout":
        index = 0
        while index < len(args) and args[index].startswith("-"):
            index += 2 if args[index] in ("-k", "-s") else 1
        return "", shlex.join(args[index + 1 :])
    return None
