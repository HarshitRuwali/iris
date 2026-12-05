#!/usr/bin/env python3
"""iris-memory: the command line of Iris's own memory.

  iris-memory profile [--scope S]           the always-loaded index
  iris-memory recall QUERY [-k N] [--scope S]   facts relevant to QUERY
  iris-memory remember --type T --name N --description D --body B [--scope S]
  iris-memory forget ID
  iris-memory episodes [-n N] [--query Q] [--since TS] [--scope S]
  iris-memory log --origin O --said S [--reply R] [--actions JSON] [--work]
  iris-memory summarise [--date YYYY-MM-DD] [--force] [--scope S]   a model call per scope
  iris-memory distill [--since TS] [--dry-run] [--scope S]   the writer, one model call
  iris-memory export [--out FILE] [--all] [--scope S]   one scope as Markdown
  iris-memory seed [--apply] [--file F]                 the owner-stated facts
  iris-memory import-hermes [--apply] [--dir D]         one-time seed from Hermes's notes
  iris-memory sync                                      push facts to the semantic index
  iris-memory mcp                                       the MCP server on stdio

Every reader shows the personal scope unless --scope work is given: work content (the
T3 environments flagged as work, the Google work account) is never mixed into it. A write whose text
matches a work signal is filed as work whatever --scope says.

The store is ~/.local/share/iris/memory/memory.db (IRIS_MEMORY_DB or --db). Semantic search
uses the open-memory service (IRIS_MEMORY_SEMANTIC_URL, empty turns it off, --no-semantic
skips it). The writer and the summary use the model queue, or Anthropic only when
IRIS_MEMORY_REMOTE_MODEL=1 and ~/.config/iris/anthropic.key exists (mode 0600).
See services/iris-memory/README.md.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import logging
import os
import sys
import tempfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from iris_memory import Memory, SensitiveText, Store, ValidationError
from iris_memory.distill import DistillError, distill
from iris_memory.exporter import export_markdown
from iris_memory.importer import (
    HERMES_DIR,
    SEED_FILE,
    apply_plan,
    plan_hermes,
    plan_seed,
)
from iris_memory.mcp import McpServer
from iris_memory.models import ModelError
from iris_memory.scope import PERSONAL, SCOPES, WORK, ScopeError
from iris_memory.semantic import Semantic
from iris_memory.store import TYPES


def _add_scope(
    parser, default: str = PERSONAL, choices=SCOPES, what: str = "read"
) -> None:
    parser.add_argument(
        "--scope",
        choices=choices,
        default=default,
        help=f"which scope to {what} (default {default}; work content never mixes in)",
    )


def _add_job_commands(sub) -> None:
    """The commands that log, summarise, distill, export, seed, import and sync."""
    log = sub.add_parser("log", help="record one exchange")
    log.add_argument("--origin", required=True, help="voice, matrix, skill:lamp, ...")
    log.add_argument("--said", required=True)
    log.add_argument("--reply", default="")
    log.add_argument("--actions", default="[]", help="a JSON list")
    log.add_argument("--work", action="store_true", help="file it in the work scope")
    summarise = sub.add_parser("summarise", help="summarise a day with a model")
    summarise.add_argument("--date", help="YYYY-MM-DD, default yesterday")
    summarise.add_argument(
        "--force", action="store_true", help="redo a day that has a summary"
    )
    _add_scope(summarise, "all", (*SCOPES, "all"), "summarise")
    dist = sub.add_parser("distill", help="extract durable facts from recent exchanges")
    dist.add_argument(
        "--since",
        help="ISO time, from the first exchange at or after it; default where the last pass stopped",
    )
    dist.add_argument(
        "--dry-run", action="store_true", help="show the operations, write nothing"
    )
    _add_scope(dist, what="read and write")
    export = sub.add_parser("export", help="the memory as Markdown")
    export.add_argument("--out", help="write this file (0600) instead of printing")
    export.add_argument("--all", action="store_true", help="include superseded facts")
    _add_scope(export)
    seed = sub.add_parser("seed", help="the owner-stated facts in seed.json")
    seed.add_argument(
        "--apply", action="store_true", help="write them (default: show the plan)"
    )
    seed.add_argument("--file", default=str(SEED_FILE), help="another seed file")
    imp = sub.add_parser(
        "import-hermes", help="one-time seed from Hermes's notes (read-only)"
    )
    imp.add_argument(
        "--apply", action="store_true", help="write them (default: show the plan)"
    )
    imp.add_argument("--dir", default=HERMES_DIR, help="Hermes's memories folder")
    sub.add_parser("sync", help="push every active fact to the semantic index")
    sub.add_parser("mcp", help="the MCP server on stdio")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="iris-memory", description="Iris's own memory."
    )
    parser.add_argument(
        "--db", help="the SQLite file (default IRIS_MEMORY_DB or the data dir)"
    )
    parser.add_argument(
        "--no-semantic", action="store_true", help="keyword search only"
    )
    sub = parser.add_subparsers(dest="command", required=True)
    _add_scope(sub.add_parser("profile", help="print the always-loaded index"))
    recall = sub.add_parser("recall", help="facts relevant to a query")
    _add_scope(recall)
    recall.add_argument("query")
    recall.add_argument(
        "-k", "--limit", type=int, default=5, help="how many (default 5)"
    )
    remember = sub.add_parser("remember", help="save a fact")
    remember.add_argument("--type", required=True, choices=TYPES)
    remember.add_argument("--name", required=True)
    remember.add_argument("--description", required=True, help="one line")
    remember.add_argument("--body", required=True)
    remember.add_argument("--source", default="cli")
    _add_scope(remember, what="save into; a work signal in the text forces work")
    forget = sub.add_parser("forget", help="delete a fact by id")
    forget.add_argument("id", type=int)
    episodes = sub.add_parser("episodes", help="recent or searched exchanges")
    episodes.add_argument(
        "-n", "--count", type=int, default=10, help="how many (default 10)"
    )
    episodes.add_argument("--query", help="search instead of listing the latest")
    episodes.add_argument(
        "--since", help="with --query: only exchanges after this ISO time"
    )
    _add_scope(episodes)
    _add_job_commands(sub)
    return parser


def _show_plan(memory: Memory, plan: list, apply: bool) -> int:
    for item in plan:
        print(item.line())
    creates = sum(1 for item in plan if item.status == "create")
    if apply:
        print(f"wrote {apply_plan(memory, plan)} facts, skipped {len(plan) - creates}")
    else:
        print(
            f"dry run: {creates} would be written, {len(plan) - creates} skipped; add --apply"
        )
    return 0


def _cmd_remember(memory: Memory, args) -> int:
    fact = memory.remember(
        args.type, args.name, args.description, args.body, args.source, args.scope
    )
    print(
        f"saved [{fact.id}] {fact.name}"
        + (" (work scope)" if fact.scope == WORK else "")
    )
    return 0


def _cmd_episodes(memory: Memory, args) -> int:
    if args.query:
        found = memory.search_episodes(
            args.query, args.since, args.count, scope=args.scope
        )
    else:
        found = memory.recent(args.count, scope=args.scope)
    for e in found:
        print(f"{e.ts} {e.origin}: {e.said} => {e.reply}")
    return 0


def _cmd_summarise(memory: Memory, args) -> int:
    day = (
        date.fromisoformat(args.date)
        if args.date
        else datetime.now(timezone.utc).astimezone().date() - timedelta(days=1)
    )
    if args.scope == "all":
        personal = memory.summarise_day(day, args.force)
        work = memory.store.get_summary(day.isoformat(), WORK)
        print(personal if personal else f"no exchanges to summarise on {day}")
        if work:
            print(f"work summary written for {day} (show it with --scope work)")
        return 0
    text = memory.summarise_day(day, args.force, args.scope)
    print(text if text else f"no {args.scope} exchanges to summarise on {day}")
    return 0


def _cmd_distill(memory: Memory, args) -> int:
    result = distill(memory, None, args.since, args.dry_run, args.scope)
    print(
        f"{result.episodes} exchanges read"
        + (f" with {result.model}" if result.model else "")
    )
    for outcome in result.outcomes:
        print(outcome.line())
    return 0


def _cmd_export(memory: Memory, args) -> int:
    text = export_markdown(memory, args.all, args.scope)
    if not args.out:
        print(text, end="")
        return 0
    _write_private(Path(args.out), text)
    print(f"wrote {args.out}")
    return 0


def _write_private(path: Path, text: str) -> None:
    """Write `text` to `path` (mode 0600) so a reader sees the old file or the new, never half.

    The text goes to a temp file in the same directory (so the rename stays on one filesystem),
    created 0600, is flushed to disk and then renamed over `path`. On any failure the temp file
    is removed and `path` is untouched.
    """
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp, 0o600)
        os.replace(temp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temp)
        raise


def _cmd_log(memory: Memory, args) -> int:
    try:
        actions = json.loads(args.actions)
    except ValueError:
        raise ValidationError("--actions must be a JSON list") from None
    if not isinstance(actions, list):
        raise ValidationError("--actions must be a JSON list")
    episode = memory.log_episode(args.origin, args.said, args.reply, actions, args.work)
    print(f"logged episode {episode}")
    return 0


def _cmd_sync(memory: Memory, args) -> int:
    pushed, skipped = memory.sync()
    print(
        f"pushed {pushed}, skipped {skipped} (semantic service down, off, or text not sendable)"
    )
    return 0


def _cmd_forget(memory: Memory, args) -> int:
    done = memory.forget(args.id)
    print(f"forgot [{args.id}]" if done else f"no fact with id {args.id}")
    return 0 if done else 1


COMMANDS = {
    "profile": lambda memory, args: print(memory.profile(scope=args.scope)) or 0,
    "recall": lambda memory, args: _print_facts(
        memory.recall(args.query, args.limit, scope=args.scope)
    ),
    "remember": _cmd_remember,
    "forget": _cmd_forget,
    "episodes": _cmd_episodes,
    "log": _cmd_log,
    "summarise": _cmd_summarise,
    "distill": _cmd_distill,
    "export": _cmd_export,
    "seed": lambda memory, args: _show_plan(
        memory, plan_seed(memory, Path(args.file)), args.apply
    ),
    "import-hermes": lambda memory, args: _show_plan(
        memory, plan_hermes(memory, args.dir), args.apply
    ),
    "sync": _cmd_sync,
    "mcp": lambda memory, args: McpServer(memory).serve(sys.stdin, sys.stdout) or 0,
}


def _print_facts(facts: list) -> int:
    for fact in facts:
        print(
            f"[{fact.id}] ({fact.type}) {fact.name}: {fact.description}\n    {fact.body}"
        )
    return 0 if facts else 1


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.WARNING, format="iris-memory: %(message)s", stream=sys.stderr
    )
    args = build_parser().parse_args(argv)
    memory = Memory(Store(args.db), None if args.no_semantic else _semantic())
    try:
        return COMMANDS[args.command](memory, args)
    except (
        SensitiveText,
        ValidationError,
        ModelError,
        DistillError,
        ScopeError,
        OSError,
        ValueError,
    ) as err:
        print(f"iris-memory: {err}", file=sys.stderr)
        return 1
    finally:
        memory.store.close()


def _semantic() -> Semantic | None:
    semantic = Semantic()
    return semantic if semantic.enabled else None


if __name__ == "__main__":
    sys.exit(main())
