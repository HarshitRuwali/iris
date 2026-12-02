"""The signs that a text holds content from his work, shared by the voice relay and the
background helper (hermes/skills/iris-background/bg_task.py): the `=> work` header line
and the work terms. One copy, so the relay and a background job decide the same way.

Standard library only; importing this module touches no files. The relay keeps the work
terms file's path and the cache, so each caller passes its own.
"""

import json
import re

# What may wrap or lead a header line, on top of blanks, quotes and backticks (the relay's
# HEADER_FRILLS): bold and italic marks, curly quotes, a quote or heading or bullet mark.
# is_header_line (what is never spoken or posted) and the work mark read headers through it,
# so "**=> work**" is both removed and counted.
HEADER_FRILLS = " \t\r\n'\"`"
MARK_FRILLS = HEADER_FRILLS + "*_“”‘’>#-•"
# The work header: a reply that holds content from his work starts with the line "=> work".
# Any header line whose first word after => is "work" counts, "=> work." and "**=> work**"
# included (is_work_header).
WORK_HEADER = re.compile(r"work(?![^\W_])", re.IGNORECASE)  # the word, not worker

BUILTIN_WORK_TERMS = ("optimuslabs", "optimus labs")
MIN_TERM_CHARS = 5  # a shorter term would match everyday words


def marker_name(session):
    """The file name of a Hermes session's work marker (written by the work-mark plugin in
    IRIS_DATA_DIR/work-runs); "" when the id leaves nothing usable."""
    if not isinstance(session, str):
        return ""
    return re.sub(r"[^A-Za-z0-9_.-]", "_", session).lstrip(".")[:200]


def is_header_line(line):
    """True when `line` is a header line, quoted, bold or not: it starts with =>."""
    return line.lstrip(MARK_FRILLS).startswith("=>")


def is_work_header(line):
    """True when `line` is a header line (is_header_line) whose first word after => is
    `work`, however the rest reads: "=> work", "=> work.", "=> work The build failed.",
    "**=> work**", "> => work: T3". The model's near-misses count: a mark that is missed
    is a leak, and a word after => that is not a route is not a route anyway."""
    core = line.strip().lstrip(MARK_FRILLS)
    if not core.startswith("=>"):
        return False
    return WORK_HEADER.match(core[2:].lstrip(MARK_FRILLS)) is not None


def is_work_reply(text):
    """True when any line of the reply `text` is the work header. Wherever it stands, like
    every header (without_headers): a mark that is missed is a leak."""
    return any(is_work_header(x) for x in text.split("\n"))


def without_headers(text):
    """`text` with every header line removed: a header is never spoken, posted or
    remembered, wherever the model wrote it."""
    return "\n".join(x for x in text.split("\n") if not is_header_line(x)).strip()


def without_work_headers(text):
    """`text` with each work header line removed and nothing else."""
    kept = [x for x in text.split("\n") if not is_work_header(x)]
    return "\n".join(kept).strip()


def norm_words(text):
    """`text` lower case, hyphens and underscores as spaces, runs of whitespace as one."""
    return " ".join(text.lower().replace("-", " ").replace("_", " ").split())


def read_work_terms(path):
    """The terms of the file `path` (`{"terms": [...]}`) and a note on its state, "ok",
    "missing" or "bad"; the built-in terms apply in every case."""
    try:
        data = json.loads(path.read_text())
        terms = data["terms"]
    except FileNotFoundError:
        return [], "missing"
    except (OSError, ValueError, KeyError, TypeError):
        return [], "bad"
    if not isinstance(terms, list):
        return [], "bad"
    return [t for t in terms if isinstance(t, str)], "ok"


def work_terms_regex(path, cache, log):
    """The compiled pattern of every work term (built-in and file `path`), reloaded when the
    file changes. `cache` is the caller's `{"mtime": False, "regex": None}`. A missing or
    unreadable file is reported once through `log(text)` and the built-in terms alone
    apply."""
    try:
        mtime = path.stat().st_mtime_ns
    except OSError:
        mtime = None
    if cache["regex"] is not None and cache["mtime"] == mtime:
        return cache["regex"]
    listed, state = read_work_terms(path)
    if state != "ok":  # once: the pattern is cached until the file changes
        log(f"work terms file {state}: only the built-in terms apply")
    terms = {norm_words(t) for t in (*BUILTIN_WORK_TERMS, *listed)}
    terms = sorted(
        (t for t in terms if len(t) >= MIN_TERM_CHARS), key=len, reverse=True
    )
    alt = "|".join(re.escape(t) for t in terms)
    cache["regex"] = re.compile(rf"(?<![a-z0-9])(?:{alt})(?![a-z0-9])")
    cache["mtime"] = mtime
    return cache["regex"]


def work_words(pattern, *texts):
    """True when any of `texts` (None skipped) holds a term of the compiled `pattern` as
    whole words."""
    return any(pattern.search(norm_words(t)) for t in texts if t)
