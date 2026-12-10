"""Rebuild the recorded `tools/list` fixtures of the Google MCP servers.

Run by hand when Google changes a schema; it is not part of any test run. Standard library
only. It makes no authenticated call and sends no user data: it asks each endpoint for
`initialize` and `tools/list` once, without credentials, which Google answers. Then it trims the
answers (see README.md in this folder) and writes the three fixture files next to this script.

    python3 -I record_fixtures.py                 ask Google (three endpoints, two requests each)
    python3 -I record_fixtures.py --from DIR      read DIR/gmail.list.body, DIR/calendar.list.body and
                                                  DIR/tasks.list.body (raw answers saved earlier; a
                                                  missing file is skipped) and make no request
"""

import json
import sys
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
ENDPOINTS = {
    "gmail": ("https://gmailmcp.googleapis.com/mcp/v1self", "gmail-self-tools.json"),
    "calendar": ("https://calendarmcp.googleapis.com/mcp/v1", "calendar-tools.json"),
    "tasks": ("https://tasksmcp.googleapis.com/mcp/v1self", "tasks-self-tools.json"),
}
# The tools the wrappers in libs/iris-google call: these keep their full schemas.
CALLED = {
    "search_threads",
    "get_thread",
    "get_message",
    "list_labels",
    "list_calendars",
    "list_events",
    "get_event",
    "search_events",
    "create_event",
    "list_task_lists",
    "list_tasks",
    "get_task",
    "create_task",
    "complete_task",
    "uncomplete_task",
}
MAX_DESCRIPTION = 160
HEADERS = {
    "content-type": "application/json",
    "accept": "application/json, text/event-stream",
}


def post(url, payload):
    request = urllib.request.Request(
        url, data=json.dumps(payload).encode(), headers=HEADERS, method="POST"
    )
    with urllib.request.urlopen(request, timeout=30) as reply:
        return json.loads(reply.read())


def fetch(url):
    init = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-11-25",
            "capabilities": {},
            "clientInfo": {"name": "mcp-client", "version": "0"},
        },
    }
    post(url, init)
    return post(url, {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})


def shorten_one(current, pending):
    """Cut the `description` strings of one dict, drop its enum descriptions, queue the rest."""
    current.pop("x-google-enum-descriptions", None)
    for key, value in list(current.items()):
        is_description = key == "description" and isinstance(value, str)
        if is_description and len(value) > MAX_DESCRIPTION:
            current[key] = value[:MAX_DESCRIPTION] + " [cut]"
        elif not is_description:
            pending.append(value)


def shorten(node):
    """Cut every `description` string and drop the enum descriptions, in place."""
    pending = [node]
    while pending:
        current = pending.pop()
        if isinstance(current, dict):
            shorten_one(current, pending)
        elif isinstance(current, list):
            pending.extend(current)


def trim(answer):
    tools = []
    for tool in answer["result"]["tools"]:
        if tool["name"] in CALLED:
            kept = {
                k: tool[k]
                for k in (
                    "name",
                    "description",
                    "annotations",
                    "inputSchema",
                    "outputSchema",
                )
            }
        else:
            kept = {"name": tool["name"], "annotations": tool.get("annotations", {})}
        shorten(kept)
        tools.append(kept)
    return {"jsonrpc": "2.0", "id": answer["id"], "result": {"tools": tools}}


def main(argv):
    source = None
    if argv[1:2] == ["--from"] and len(argv) == 3:
        source = Path(argv[2])
    elif len(argv) != 1:
        print(__doc__)
        return 2
    for name, (url, target) in ENDPOINTS.items():
        if source is None:
            answer = fetch(url)
        else:
            body = source / f"{name}.list.body"
            if not body.exists():
                print(f"skipped {target}: no {body.name}")
                continue
            answer = json.loads(body.read_text())
        (HERE / target).write_text(json.dumps(trim(answer), indent=1) + "\n")
        print(f"wrote {target}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
