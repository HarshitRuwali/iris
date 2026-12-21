"""The runs API wire format: events, status documents, errors and server-sent frames.

Everything here is pure. The shapes are the ones the voice relay reads from the Hermes API
server (see CONTRACT.md in this service's folder): an event is a JSON object with "event",
"run_id" and "timestamp" first, then its own fields, and a "seq" added when it is written
to a stream.
"""

from __future__ import annotations

import json
import time
from typing import Any

# Run states that end a run; a run in any other state is busy (the relay's BUSY_STATES).
TERMINAL = frozenset({"completed", "failed", "cancelled", "interrupted"})
BUSY = frozenset({"queued", "running", "waiting_for_approval", "stopping"})

# The approval choices a run offers, and what a client may send back. Only a one-time yes or
# a no: a standing grant is a policy change, never a spoken answer.
APPROVAL_CHOICES = ("once", "deny")
APPROVAL_ALIASES = {
    "once": "once",
    "approve": "once",
    "approved": "once",
    "allow": "once",
    "yes": "once",
    "deny": "deny",
    "denied": "deny",
    "no": "deny",
    "reject": "deny",
}

# Claude's tool names as the relay's progress table (PROGRESS_KINDS) knows them: it matches
# "<tool name> <preview>" against names such as terminal, web_search and read_file.
TOOL_ALIASES = {
    "Bash": "terminal",
    "WebSearch": "web_search",
    "WebFetch": "web_extract",
    "Read": "read_file",
    "Write": "write_file",
    "Edit": "patch",
    "Glob": "search_files",
    "Grep": "search_files",
    "Skill": "skill_view",
    "Agent": "delegate_task",
}
PREVIEW_MAX = 200


def event(run_id: str, name: str, **fields: Any) -> dict[str, Any]:
    """One event payload; the key order is part of the wire format."""
    return {"event": name, "run_id": run_id, "timestamp": time.time(), **fields}


def wire_tool_name(name: str) -> str:
    """The name the relay sees for Claude's tool `name`: the Hermes name when the tool has
    one, else the Claude name (an MCP tool is already "mcp__server__tool")."""
    return TOOL_ALIASES.get(name, name)


def tool_preview(name: str, tool_input: dict[str, Any] | None) -> str:
    """A short, single-line description of a tool call for the "preview" field: the command,
    path, query or url the call carries. Bounded; the relay logs only the kind it matches."""
    data = tool_input if isinstance(tool_input, dict) else {}
    for key in ("command", "file_path", "path", "pattern", "query", "url", "skill"):
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            return " ".join(value.split())[:PREVIEW_MAX]
    return ""


def status_doc(run: dict[str, Any]) -> dict[str, Any]:
    """The GET /v1/runs/<id> document of a run record (a plain dict, see RunStore)."""
    doc = {
        "object": "hermes.run",
        "run_id": run["run_id"],
        "status": run["status"],
        "created_at": run["created_at"],
        "updated_at": run["updated_at"],
        "session_id": run["session_id"],
        "model": run["model"],
    }
    for key in ("last_event", "output", "usage", "error", "runtime", "approval"):
        if run.get(key) is not None:
            doc[key] = run[key]
    return doc


def error_body(
    message: str, err_type: str = "invalid_request_error", code: str | None = None
) -> dict[str, Any]:
    """The error envelope every non-2xx reply carries (the shape Hermes uses)."""
    return {
        "error": {"message": message, "type": err_type, "param": None, "code": code}
    }


def sse_frame(data: dict[str, Any], frame_id: int | None = None) -> bytes:
    """One server-sent-events frame: an optional id line, then `data: <json>`."""
    head = f"id: {frame_id}\n" if frame_id is not None else ""
    return f"{head}data: {json.dumps(data)}\n\n".encode()


def canonical_choice(value: Any) -> str | None:
    """The approval choice ("once" or "deny") a client's word means, else None."""
    if not isinstance(value, str):
        return None
    return APPROVAL_ALIASES.get(value.strip().lower())
