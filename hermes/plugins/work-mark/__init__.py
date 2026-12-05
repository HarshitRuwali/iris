# ruff: noqa: N999  (Hermes plugin directories are hyphenated by convention)
"""Mark a Hermes session as work when it used a work tool.

The voice relay posts a session that holds work content to the work room instead of the
voice notes room (docs/voice/work-room.md). The model is asked to start such a reply
with ``=> work``, and a model can forget. This plugin is the sign that does not depend on it:
a ``pre_tool_call`` hook that writes an empty marker file, named after the Hermes session id,
into ``<IRIS_DATA_DIR or ~/.local/share/iris>/work-runs/`` when a call is one of

* any tool whose arguments carry the environment id of a work T3 environment (a string holding
  the id), or a key naming an environment whose value is a work environment's label;
* a ``terminal``, ``execute_code`` or ``process_manage`` call running ``iris-mail`` with
  ``--account work`` or ``--account all``.

The relay (``Relay.work_decision``) reads the marker when the run ends, treats the reply as
work and deletes the marker. It never reads the marker's content, so the file is empty; each
call refreshes its time, and the relay ignores one nobody touched for an hour.

What Hermes passes to a hook is ``session_id`` (and ``task_id``, the same value for an API
run), not the relay's run id, so the marker is keyed by the session id the relay posted in
``/v1/runs``. A session reused by several runs shares one marker; the relay deletes it only
when no other run of that session is in flight, so the worst case is a later reply of the same
session treated as work: the safe side.

Which environments are work: a T3 environment is work when ``t3-digest.json``
(``~/.local/share/iris/context``, written by the t3-digest job) flags its label ``work: true``,
or its label is a line of the owner's site file (``$IRIS_SITE_WORK_TERMS``, else
``${XDG_CONFIG_HOME:-~/.config}/iris/work-terms``: plain text, one label per line, blank lines
and lines starting with ``#`` ignored, read on every call; missing or unreadable means none). Their ids come from the digest when it carries one
(``environmentId`` or ``environment_id`` on the environment), and from the ``post_tool_call``
hook: the result of ``t3_environment_links`` lists ``label`` and ``environmentId`` of every
linked machine, and the ids of the work ones are kept in ``<data dir>/work-environments.json``
(ids and labels only). Hermes has to call ``t3_environment_links`` before it can address
another machine, so the id is known before the first call that carries it.

The hook only observes: it never blocks a call, never asks for approval and never raises.
It adds the mark and never removes one.

Config (``~/.hermes/config.yaml``)::

    plugins:
      enabled:
        - work-mark
"""

from __future__ import annotations

import json
import logging
import os
import pathlib
import re
from typing import Any

_log = logging.getLogger(__name__)

# Tools whose arguments are run as shell commands or code (the same set as sudo-approval-gate).
SHELL_TOOLS = frozenset({"terminal", "execute_code", "process_manage"})
# `iris-mail ... --account work` or `--account=all`, in one command line.
_MAIL_WORK_RE = re.compile(
    r"(?<![\w.-])iris-mail(?![\w-])[^\n]*?--account(?:=|\s+)[\"']?(?:work|all)(?![\w-])",
    re.IGNORECASE,
)
_MAX_NODES = 10_000  # bound on the argument nodes walked
_NAME_RE = re.compile(r"[^A-Za-z0-9_.-]")


def data_dir() -> pathlib.Path:
    """IRIS_DATA_DIR, else ~/.local/share/iris (the relay's own default)."""
    configured = os.environ.get("IRIS_DATA_DIR")
    return (
        pathlib.Path(configured)
        if configured
        else pathlib.Path.home() / ".local/share/iris"
    )


def marker_path(session_id: str) -> pathlib.Path | None:
    """The marker file of `session_id`; the same name the relay's marker_path makes."""
    name = _NAME_RE.sub("_", session_id).lstrip(".")[:200]
    return data_dir() / "work-runs" / name if name else None


def _walk(value: Any):
    """Every (key, string) pair and bare string inside `value`, via a bounded worklist; the
    key is "" for a string in a list."""
    work: list[tuple[str, Any]] = [("", value)]
    for _ in range(_MAX_NODES):
        if not work:
            return
        key, item = work.pop()
        if isinstance(item, str):
            yield key, item
        elif isinstance(item, dict):
            work.extend((str(k), v) for k, v in item.items())
        elif isinstance(item, (list, tuple)):
            work.extend(("", v) for v in item)


def _norm(text: str) -> str:
    return " ".join(text.lower().replace("-", " ").replace("_", " ").split())


def site_labels_path() -> pathlib.Path:
    """The owner's always-work labels: $IRIS_SITE_WORK_TERMS, else
    ${XDG_CONFIG_HOME:-~/.config}/iris/work-terms."""
    given = os.environ.get("IRIS_SITE_WORK_TERMS")
    if given:
        return pathlib.Path(given).expanduser()
    config = os.environ.get("XDG_CONFIG_HOME") or "~/.config"
    return pathlib.Path(config).expanduser() / "iris" / "work-terms"


def site_labels() -> set[str]:
    """Normalised lines of the site file; none when it is missing or unreadable."""
    path = site_labels_path()
    try:
        text = path.read_text()
    except (OSError, ValueError) as e:
        _log.debug("work-mark: site labels not read: %s", type(e).__name__)
        return set()
    lines = (x.strip() for x in text.splitlines())
    return {_norm(x) for x in lines if x and not x.startswith("#")} - {""}


def work_labels() -> set[str]:
    """Normalised labels of the work environments: the site file's and the digest's."""
    labels = site_labels()
    for env in _digest_environments():
        if env.get("work") is True and isinstance(env.get("label"), str):
            labels.add(_norm(env["label"]))
    return labels


def _read_json(path: pathlib.Path) -> Any:
    """The JSON in `path`, or None when it is missing or unreadable (logged at debug)."""
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError) as e:
        _log.debug("work-mark: %s not read: %s", path.name, type(e).__name__)
        return None


def _digest_environments() -> list[dict]:
    data = _read_json(data_dir() / "context" / "t3-digest.json")
    envs = data.get("environments") if isinstance(data, dict) else None
    return [e for e in envs if isinstance(e, dict)] if isinstance(envs, list) else []


def _learned_ids() -> set[str]:
    data = _read_json(data_dir() / "work-environments.json")
    ids = data.get("ids") if isinstance(data, dict) else None
    return (
        {v for v in ids if isinstance(v, str) and v} if isinstance(ids, list) else set()
    )


def work_environment_ids() -> set[str]:
    """Ids of the work environments: from the digest, and from the file the
    ``t3_environment_links`` result fills."""
    ids = _learned_ids()
    for env in _digest_environments():
        if env.get("work") is True:
            keys = (env.get("environmentId"), env.get("environment_id"))
            ids.update(v for v in keys if isinstance(v, str) and v)
    return ids


def _parsed(item: str) -> Any:
    """`item` parsed as JSON when it holds a JSON object or array, else None."""
    try:
        parsed = json.loads(item)
    except ValueError:
        _log.debug("work-mark: a result string is not JSON")
        return None
    return parsed if isinstance(parsed, (dict, list)) else None


def _pair(item: Any) -> tuple[str, str] | None:
    """(label, environmentId) of a link object, else None."""
    if not isinstance(item, dict):
        return None
    label, env_id = item.get("label"), item.get("environmentId")
    if isinstance(label, str) and isinstance(env_id, str) and env_id:
        return label, env_id
    return None


def _children(item: Any) -> list[Any]:
    if isinstance(item, dict):
        return list(item.values())
    return list(item) if isinstance(item, (list, tuple)) else []


def _links(result: Any) -> list[tuple[str, str]]:
    """(label, environmentId) pairs in a ``t3_environment_links`` result: JSON, or JSON
    inside a string, nested anywhere."""
    pairs: list[tuple[str, str]] = []
    work: list[Any] = [result]
    for _ in range(_MAX_NODES):
        if not work:
            break
        item = work.pop()
        if isinstance(item, str):
            item = _parsed(item)
        pair = _pair(item)
        if pair is not None:
            pairs.append(pair)
        work.extend(_children(item))
    return pairs


def learn_environments(result: Any, labels: set[str] | None = None) -> bool:
    """Keep the ids of the work environments among the links in `result`; True when the file
    changed."""
    labels = work_labels() if labels is None else labels
    found = {env_id for label, env_id in _links(result) if _norm(label) in labels}
    known = _learned_ids()
    if not found or found <= known:
        return False
    path = data_dir() / "work-environments.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps({"ids": sorted(known | found)}) + "\n")
    tmp.replace(path)
    return True


def is_work_call(
    tool_name: str,
    args: Any,
    env_ids: set[str] | None = None,
    labels: set[str] | None = None,
) -> str:
    """Why this tool call is work ("t3 environment" or "work mail"), else ""."""
    env_ids = work_environment_ids() if env_ids is None else env_ids
    labels = work_labels() if labels is None else labels
    pairs = list(_walk(args or {}))
    for key, text in pairs:
        if any(i in text for i in env_ids):
            return "t3 environment"
        if "environment" in key.lower() and _norm(text) in labels:
            return "t3 environment"
    if tool_name in SHELL_TOOLS and any(_MAIL_WORK_RE.search(t) for _, t in pairs):
        return "work mail"
    return ""


def mark(session_id: str, why: str) -> None:
    """Write (or touch) the marker of `session_id`."""
    path = marker_path(session_id)
    if path is None:
        return
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.touch()
    _log.info("work-mark: session marked as work (%s)", why)


def _pre_tool_call(
    tool_name: str = "", args: dict | None = None, session_id: str = "", **_: Any
) -> None:
    try:
        if session_id and (why := is_work_call(tool_name, args)):
            mark(session_id, why)
    except Exception as e:  # noqa: BLE001  # an observer must never break a tool call
        _log.warning("work-mark: %s", type(e).__name__)


def _post_tool_call(tool_name: str = "", result: Any = None, **_: Any) -> None:
    try:
        if tool_name.endswith("t3_environment_links"):
            learn_environments(result)
    except Exception as e:  # noqa: BLE001
        _log.warning("work-mark: %s", type(e).__name__)


def register(ctx) -> None:
    ctx.register_hook("pre_tool_call", _pre_tool_call)
    ctx.register_hook("post_tool_call", _post_tool_call)
