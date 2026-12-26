#!/usr/bin/env python3
"""Keep a small, current digest of every T3 Code project on every linked environment, so
Iris can answer "where are we on <project>" from one file read instead of walking T3 live.

Run every five minutes by t3-digest.timer. For the local T3 server and each linked
environment that answers it lists the projects, the threads updated in the last 14 days (state,
branch, pull requests, the latest assistant message) and writes, in
~/.local/share/iris/context/ (directory 0700, files 0600, written atomically):

- t3-digest.json   everything collected, with the generation time
- t3-digest.md     the same, one section per project, newest first, capped near 6 KB
- t3-aliases.json  how a speech recogniser may write each project name
- t3-hotwords.txt  the canonical project names in the listener's hotword format (a candidate
                   list; `--print-hotwords` shows what the live hotword file lacks, and
                   nothing here ever edits the live file)

A thread is read (one call each, a quarter of a second for a linked machine) only when it
changed since the last digest: see `unchanged`. The environments are collected side by side.

T3 is reached through its MCP endpoint (`t3_environment_links`, `t3_project_list`,
`t3_thread_list`, `t3_thread_read`), the only interface that covers linked environments.
The calls are small JSON-RPC requests over streamable HTTP, made here with the standard
library and authenticated by Hermes's own OAuth access token (~/.hermes/mcp-tokens/t3code.json,
renewed by t3-links-renew). The token is read, sent to the T3 endpoint and never printed or
stored elsewhere. An environment that does not answer keeps its last good data, dated and
marked unreachable. Nothing in T3 is changed: only read tools are called.

usage: t3-digest [--dry-run] [--print-hotwords] [--days N] [--work-env LABEL]...

The work environments are the lines of the owner's site file ($IRIS_SITE_WORK_TERMS, else
${XDG_CONFIG_HOME:-~/.config}/iris/work-terms: one label per line, blank lines and lines
starting with # ignored; none when it is missing). --work-env replaces that list.
"""

import argparse
import concurrent.futures
import datetime as dt
import ipaddress
import itertools
import json
import os
import pathlib
import re
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

HOME = pathlib.Path.home()
DEFAULT_URL = "http://127.0.0.1:3773/mcp"
DEFAULT_TOKEN = HOME / ".hermes" / "mcp-tokens" / "t3code.json"
DEFAULT_CONTEXT = HOME / ".local" / "share" / "iris" / "context"
DEFAULT_ALIASES = HOME / ".local" / "share" / "iris" / "t3-digest" / "aliases.json"
EXTRA_ALIASES = HOME / ".config" / "iris" / "t3-aliases.json"
LIVE_HOTWORDS = HOME / ".local" / "share" / "iris" / "hotwords-iris.txt"
SITE_WORK_TERMS_ENV = "IRIS_SITE_WORK_TERMS"
MIN_TERM = 5  # shorter normalised work terms would match ordinary speech
WINDOW_DAYS = 14
SUMMARY_CHARS = 600
MD_CAP = 6144
PAGE = 100
MAX_PAGES = 20
MAX_LINKS = 4  # linked environments collected at a time
STATE = {
    "idle": "idle",
    "preparing": "running",
    "queued": "running",
    "starting": "running",
    "running": "running",
    "waiting": "waiting",
    "completed": "done",
    "interrupted": "stopped",
    "cancelled": "stopped",
    "rolled_back": "stopped",
    "failed": "error",
}


class DigestError(Exception):
    """A step failed; the message is safe to print (it never holds a token or a body)."""


def site_work_terms_path():
    """The owner's always-work file: $IRIS_SITE_WORK_TERMS, else
    ${XDG_CONFIG_HOME:-~/.config}/iris/work-terms."""
    given = os.environ.get(SITE_WORK_TERMS_ENV)
    if given:
        return pathlib.Path(given).expanduser()
    config = os.environ.get("XDG_CONFIG_HOME") or str(HOME / ".config")
    return pathlib.Path(config).expanduser() / "iris" / "work-terms"


def site_work_envs():
    """The lines of the site file (see site_work_terms_path): plain text, one work
    environment label per line, blank lines and lines starting with # ignored, whitespace
    stripped. A missing file gives an empty list; an unreadable one is reported on stderr
    and counts as missing."""
    path = site_work_terms_path()
    try:
        text = path.read_text()
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as e:
        print(
            f"t3-digest: site work terms file unreadable ({type(e).__name__}): "
            "treated as missing",
            file=sys.stderr,
        )
        return []
    lines = (x.strip() for x in text.splitlines())
    return [x for x in lines if x and not x.startswith("#")]


def now_utc():
    return dt.datetime.now(dt.timezone.utc)


def iso(t):
    return t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_time(s):
    return dt.datetime.fromisoformat(str(s).replace("Z", "+00:00"))


# ---- MCP client ---------------------------------------------------------------------


def parse_json(text):
    """The JSON value in `text`, or None when it is not JSON."""
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        return None


def private_host(host):
    """True for localhost, a *.ts.net name, or a loopback, private or tailnet address."""
    if host == "localhost" or host.endswith(".ts.net"):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return (
        ip.is_loopback or ip.is_private or ip in ipaddress.ip_network("100.64.0.0/10")
    )


def check_endpoint(url, allow_remote=False):
    """The token only goes to a loopback, private, tailnet or *.ts.net host."""
    parts = urllib.parse.urlsplit(url)
    host = parts.hostname or ""
    if parts.scheme not in ("http", "https") or not host:
        raise DigestError("the T3 MCP url must be http(s) with a host")
    if not (allow_remote or private_host(host)):
        raise DigestError("refusing to send the T3 token to a public host")


def load_token(path):
    """The OAuth access token Hermes holds for T3; raises when it is missing or expired."""
    try:
        data = json.loads(pathlib.Path(path).read_text())
        token = data["access_token"]
    except (OSError, ValueError, KeyError, TypeError):
        raise DigestError("no T3 sign-in token (run t3-mcp-login)") from None
    expires = data.get("expires_at")
    if isinstance(expires, (int, float)) and expires < time.time():
        raise DigestError("the T3 sign-in token has expired (run t3-mcp-login)")
    return token


def default_url(token_file):
    """The MCP url: the issuer recorded beside Hermes's token, else the local server."""
    meta = pathlib.Path(token_file).with_name("t3code.meta.json")
    try:
        issuer = json.loads(meta.read_text())["issuer"]
        return issuer.rstrip("/") + "/mcp"
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return DEFAULT_URL


class McpClient:
    """Just enough streamable-HTTP MCP: initialize, tools/call, close. Once `start` has
    returned, `call` may be used from several threads at a time."""

    def __init__(self, url, token, timeout=20):
        self.url = url
        self.token = token
        self.timeout = timeout
        self.session = None
        self.ids = itertools.count(
            1
        )  # next() on it is atomic: every call gets its own id
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def _request(self, body, method="POST"):
        headers = {
            "Authorization": "Bearer " + self.token,
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        }
        if self.session:
            headers["Mcp-Session-Id"] = self.session
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.url, data, headers, method=method)
        try:
            with self.opener.open(req, timeout=self.timeout) as r:
                self.session = r.headers.get("Mcp-Session-Id") or self.session
                return r.headers.get("Content-Type", ""), r.read().decode(
                    "utf-8", "replace"
                )
        except urllib.error.HTTPError as e:
            e.close()
            raise DigestError(f"T3 MCP answered HTTP {e.code}") from None
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise DigestError(f"T3 MCP unreachable ({type(e).__name__})") from None

    @staticmethod
    def _message(ctype, raw, want_id):
        """The JSON-RPC message with id `want_id`, from a JSON body or an event stream."""
        if "text/event-stream" in ctype:
            candidates = [
                line[5:].strip()
                for line in raw.splitlines()
                if line.startswith("data:")
            ]
        else:
            candidates = [raw]
        for msg in map(parse_json, candidates):
            if isinstance(msg, dict) and msg.get("id") == want_id:
                return msg
        raise DigestError("T3 MCP sent no answer to the request")

    def _rpc(self, method, params=None):
        rid = next(self.ids)
        body = {"jsonrpc": "2.0", "id": rid, "method": method}
        if params is not None:
            body["params"] = params
        ctype, raw = self._request(body)
        msg = self._message(ctype, raw, rid)
        if "error" in msg:
            raise DigestError(f"T3 MCP error on {method}")
        return msg.get("result") or {}

    def start(self):
        self._rpc(
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "iris-t3-digest", "version": "1"},
            },
        )
        self._request({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def call(self, tool, args=None):
        """Call a tool and return its structured result (a dict)."""
        result = self._rpc("tools/call", {"name": tool, "arguments": args or {}})
        if result.get("isError"):
            raise DigestError(f"T3 tool {tool} failed")
        structured = result.get("structuredContent")
        if isinstance(structured, dict):
            return structured
        for part in result.get("content") or []:
            value = parse_json(part.get("text", "") if isinstance(part, dict) else "")
            if isinstance(value, dict):
                return value
        raise DigestError(f"T3 tool {tool} returned no data")

    def close(self):
        """End the MCP session; a server that no longer answers is not an error here."""
        if not self.session:
            return
        try:
            self._request(None, method="DELETE")
        except DigestError:
            self.session = None
        self.session = None


# ---- names and aliases --------------------------------------------------------------


def strip_parens(name):
    return re.sub(r"\s*[(\[].*?[)\]]", "", name or "").strip()


def norm_key(name):
    """A project's identity for alias matching: lowercase letters and digits only."""
    return re.sub(r"[^a-z0-9]", "", strip_parens(name).lower())


def name_words(name):
    spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", strip_parens(name))
    return [w for w in re.split(r"[^A-Za-z0-9]+", spaced.lower()) if w]


def spoken_forms(name):
    """The words of a name, spaced and run together (empty for a name with no words)."""
    words = name_words(name)
    return [" ".join(words), "".join(words)] if words else []


def default_names(title, folder):
    """How a speaker would say the name: the words of the title and of the folder, spaced
    and run together. Misheard spellings are not guessable; the manual table holds those."""
    return list(dict.fromkeys(spoken_forms(title) + spoken_forms(folder)))


def read_manual_file(path):
    """The JSON object in a manual alias file; {} when the file does not exist."""
    try:
        text = pathlib.Path(path).read_text()
    except OSError:
        return {}
    data = parse_json(text)
    if not isinstance(data, dict):
        raise DigestError(f"{path} is not a JSON object")
    return data


def merge_section(into, section, fold):
    """Add the {name: [phrases]} of one file section to `into`, keyed by norm_key."""
    for name, phrases in (section or {}).items():
        bucket = into.setdefault(norm_key(name), [])
        wanted = (fold(str(p).strip()) for p in phrases or [])
        bucket.extend(p for p in dict.fromkeys(wanted) if p and p not in bucket)


def load_manual(paths):
    """(aliases, hotwords) merged from the manual files that exist, each {norm_key: [phrase]}.
    `projects` holds the spellings a recogniser may produce (lowercased); `hotwords` the
    spoken forms worth boosting in the listener (kept as written)."""
    aliases, hotwords = {}, {}
    for path in paths:
        data = read_manual_file(path)
        merge_section(aliases, data.get("projects"), str.lower)
        merge_section(hotwords, data.get("hotwords"), str)
    return aliases, hotwords


def project_names(title, folder, manual):
    """Every phrase for one project: generated first, then the manual additions."""
    keys = dict.fromkeys((norm_key(title), norm_key(folder)))
    extra = [p for key in keys for p in manual.get(key, [])]
    return list(dict.fromkeys(default_names(title, folder) + extra))


def title_case(phrase):
    return " ".join(w[:1].upper() + w[1:] for w in phrase.split())


# ---- collection ---------------------------------------------------------------------


def paged(client, tool, args, key, max_pages=MAX_PAGES, stop=None):
    """All rows of a paged list tool; `stop(row)` true ends paging (newest-first lists)."""
    rows = []
    cursor = None
    for _ in range(max_pages):
        page_args = dict(args) if cursor is None else dict(args, cursor=cursor)
        data = client.call(tool, page_args)
        page = data.get(key) or []
        keep = list(itertools.takewhile(lambda r: not (stop and stop(r)), page))
        rows.extend(keep)
        cursor = data.get("nextCursor")
        if len(keep) < len(page) or cursor is None or not page:
            break
    return rows


def pull_requests(raw):
    out = []
    for p in raw.get("pullRequests") or []:
        out.append(
            {
                "number": p.get("number"),
                "repository": p.get("repository"),
                "url": p.get("url"),
                "state": p.get("state"),
                "checks": None,  # T3 serves PR checks only inside a thread, not to this client
            }
        )
    out.sort(key=lambda p: (p["state"] != "open", -(p["number"] or 0)))
    return out


def clean_text(text, limit=SUMMARY_CHARS):
    return re.sub(r"\s+", " ", text or "").strip()[:limit]


def latest_assistant(read):
    """(branch, summary) from a t3_thread_read result; summary is None with no assistant text."""
    branch = (read.get("thread") or {}).get("branch")
    said = [
        i
        for i in read.get("items") or []
        if i.get("type") == "assistant_message" and (i.get("text") or "").strip()
    ]
    said.sort(key=lambda i: i.get("position", 0))  # stable: the newest ends up last
    return branch, (clean_text(said[-1]["text"]) if said else None)


def thread_record(raw):
    status = raw.get("status") or "unknown"
    return {
        "id": raw.get("threadId"),
        "title": raw.get("title") or "",
        "status": status,
        "state": STATE.get(status, "unknown"),
        "updated_at": raw.get("updatedAt"),
        "branch": None,
        "pull_requests": pull_requests(raw),
        "settled": bool(raw.get("settled")),
        "pinned": bool(raw.get("pinned")),
        "item_count": raw.get("itemCount") or 0,
        "summary": None,
        "no_messages": (raw.get("itemCount") or 0) == 0,
        "read_error": False,
    }


def known_threads(previous):
    """The thread records of the previous digest by thread id, of every environment."""
    return {
        t.get("id"): t
        for env in (previous or {}).get("environments", [])
        for project in env.get("projects", [])
        for t in project.get("threads", [])
    }


def unchanged(t, before):
    """Whether the record `before` of the last digest still holds the branch and summary of
    the thread `t`: T3 lists it with the same update time, status and item count, and it was
    read then. A thread that is running is never taken as unchanged (its latest message may
    still be growing), nor is one without a summary (it may not have been read at all)."""
    return (
        before is not None
        and bool(before.get("summary"))
        and bool(t["updated_at"])
        and t["state"] != "running"
        and all(t[k] == before.get(k) for k in ("updated_at", "status", "item_count"))
    )


def read_threads(client, env_id, threads, opts, started):
    """Fill branch and summary for the newest threads of each project: from the last digest
    (`opts["known"]`) for a thread that did not change, else by reading it, within the budget.
    Returns the number of reads."""
    known = opts.get("known") or {}
    per_project = {}
    reads = 0
    for t in threads:  # newest first
        seen = per_project.get(t["project_id"], 0)
        if t["no_messages"] or seen >= opts["reads_per_project"]:
            continue
        before = known.get(t["id"])
        if unchanged(t, before):
            per_project[t["project_id"]] = seen + 1
            t["branch"], t["summary"] = before.get("branch"), before["summary"]
            continue
        if reads >= opts["max_reads"] or time.monotonic() - started > opts["deadline"]:
            continue
        per_project[t["project_id"]] = seen + 1
        args = {"threadId": t["id"], "limit": 8, "maxCharsPerItem": SUMMARY_CHARS}
        if env_id:
            args["environmentId"] = env_id
        reads += 1
        try:
            t["branch"], t["summary"] = latest_assistant(
                client.call("t3_thread_read", args)
            )
        except DigestError:
            t["read_error"] = True
    return reads


def collect_environment(client, env_id, label, work, manual, opts, now):
    """One environment's projects with their recent threads. `env_id` None is the local server."""
    scope = {"environmentId": env_id} if env_id else {}
    cutoff = now - dt.timedelta(days=opts["days"])
    list_args = dict(scope, allProjects=True, includeSubagents=False, limit=PAGE)
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        listed = pool.submit(
            paged,
            client,
            "t3_project_list",
            dict(scope, limit=PAGE),
            "projects",
            max_pages=5,
        )
        raw_threads = paged(
            client,
            "t3_thread_list",
            list_args,
            "threads",
            stop=lambda r: (
                bool(r.get("updatedAt")) and parse_time(r["updatedAt"]) < cutoff
            ),
        )
        projects = listed.result()
    threads = []
    for raw in raw_threads:
        if raw.get("relationshipToParent") == "subagent":
            continue
        rec = thread_record(raw)
        rec["project_id"] = raw.get("projectId")
        threads.append(rec)
    threads.sort(key=lambda t: t["updated_at"] or "", reverse=True)
    reads = read_threads(client, env_id, threads, opts, opts["started"])
    return build_environment(label, work, projects, threads, manual, now, reads)


def build_environment(label, work, projects, threads, manual, now, reads):
    by_project = {}
    for t in threads:
        by_project.setdefault(t.pop("project_id"), []).append(t)
    records = []
    for p in projects:
        if p.get("deletedAt") or p.get("archivedAt"):
            continue
        title = p.get("title") or ""
        folder = pathlib.PurePosixPath(p.get("workspaceRoot") or "").name
        mine = by_project.get(p.get("id"), [])
        records.append(
            {
                "id": p.get("id"),
                "title": title,
                "folder": folder,
                "names": project_names(title, folder, manual),
                "last_activity": mine[0]["updated_at"] if mine else None,
                "threads": mine,
            }
        )
    records.sort(key=lambda r: r["last_activity"] or "", reverse=True)
    return {
        "label": label,
        "work": work,
        "reachable": True,
        "error": None,
        "collected_at": iso(now),
        "reads": reads,
        "projects": records,
    }


def unreachable(label, work, error, previous):
    """The previous good record of this environment, dated and marked unreachable."""
    base = previous or {"label": label, "projects": [], "collected_at": None}
    out = dict(base)
    out.update(
        label=label,
        work=work,
        reachable=False,
        error=error,
        last_good_at=base.get("collected_at"),
    )
    return out


def previous_by_label(previous):
    return {e.get("label"): e for e in (previous or {}).get("environments", [])}


def all_unreachable(previous, local_label, work_labels, error):
    """Every environment of the previous digest (and the local one) kept, dated, unreachable."""
    prev = previous_by_label(previous)
    labels = [local_label] + [lb for lb in prev if lb != local_label]
    return [
        unreachable(lb, lb.lower() in work_labels, error, prev.get(lb)) for lb in labels
    ]


def collect_all(client, local_label, work_labels, manual, opts, previous, now):
    """The local environment, then every linked one, in that order in the result. Returns
    (environments, local_ok). The linked ones are collected side by side (MAX_LINKS at a
    time), so a slow or distant machine costs its own time only. An environment that is no
    longer linked drops out of the digest."""
    prev = previous_by_label(previous)
    opts = dict(opts, known=known_threads(previous))

    def is_work(label):
        return label.lower() in work_labels

    try:
        envs = [
            collect_environment(
                client, None, local_label, is_work(local_label), manual, opts, now
            )
        ]
        links = client.call("t3_environment_links").get("links") or []
    except DigestError as e:
        return all_unreachable(previous, local_label, work_labels, str(e)), False

    def collect(link):
        env = collect_link(client, link, work_labels, manual, opts, now, prev)
        return with_environment_id(env, link)

    with concurrent.futures.ThreadPoolExecutor(max_workers=MAX_LINKS) as pool:
        envs.extend(pool.map(collect, links))
    return envs, True


def collect_link(client, link, work_labels, manual, opts, now, prev):
    """One linked environment: collected, or listed unreachable with its last good data."""
    label = link.get("label") or link.get("environmentId") or "unknown"
    work = label.lower() in work_labels
    if link.get("status") != "reachable":
        err = link.get("lastError") or f"status {link.get('status')}"
        return unreachable(label, work, str(err)[:120], prev.get(label))
    try:
        return collect_environment(
            client, link["environmentId"], label, work, manual, opts, now
        )
    except DigestError as e:
        return unreachable(label, work, str(e), prev.get(label))


def with_environment_id(env, link):
    """`env` with the T3 environment id of its link, so readers (the work-mark plugin) can
    tell a work machine's tool calls by id. The local server has none."""
    env_id = link.get("environmentId")
    return {**env, "environment_id": env_id} if env_id else env


# ---- outputs ------------------------------------------------------------------------


def alias_table(envs, generated):
    """alias phrase -> [{env, project}] over every project of every environment."""
    projects = [
        {
            "env": env["label"],
            "work": bool(env.get("work")),
            "project": p["title"],
            "names": p["names"],
        }
        for env in envs
        for p in env.get("projects", [])
    ]
    aliases = {}
    for entry in projects:
        target = {
            "env": entry["env"],
            "work": entry["work"],
            "project": entry["project"],
        }
        for name in entry["names"]:
            targets = aliases.setdefault(name, [])
            targets.extend([] if target in targets else [target])
    return {
        "generated_at": generated,
        "aliases": dict(sorted(aliases.items())),
        "projects": projects,
    }


def norm_term(text):
    """A work term as the voice relay compares it: lower case, hyphens and underscores as
    spaces, runs of spaces collapsed."""
    return " ".join(re.sub(r"[-_]+", " ", strip_parens(text).lower()).split())


def environment_phrases(env, manual):
    """Every phrase that names an environment: its label (spaced and run together) and the
    manual aliases filed under the label."""
    label = env.get("label") or ""
    phrases = [label, *spoken_forms(label), *manual.get(norm_key(label), [])]
    return {norm_term(p) for p in phrases}


def project_phrases(p):
    """Every phrase that names a project: title, folder name and alias phrases."""
    if norm_key(p.get("title")) == "noproject":  # the catch-all bucket, not a name
        return set()
    return {
        norm_term(x) for x in (p.get("title"), p.get("folder"), *p.get("names", []))
    }


def always_work_terms(envs, manual, forced):
    """The terms that are work whatever else shares them: the names of each work environment
    (a personal folder may carry the same name) and the manual `work_terms` list."""
    always = {norm_term(t) for t in forced}
    for env in (e for e in envs if e.get("work")):
        always |= environment_phrases(env, manual)
    return always


def work_terms(envs, work_labels, manual, previous_terms=None, forced=()):
    """The terms the voice relay treats as work: the label of each work environment and the
    titles, folders and aliases of its projects. A phrase that also names a project of a
    non-work environment is dropped, and so is any term under MIN_TERM characters.

    While a work environment is not reachable the set must not shrink: the previous terms
    are kept (the digest's last good data is used only when there are none). The label of
    each work environment and the `forced` terms (the manual `work_terms` list) are always
    added, even when a non-work project shares the name: a false positive only routes a
    reply to the work room."""
    always = always_work_terms(envs, manual, forced)
    live = {e["label"].lower() for e in envs if e.get("reachable")}
    if previous_terms is not None and not set(work_labels) <= live:
        return sorted(t for t in set(previous_terms) | always if len(t) >= MIN_TERM)
    mine, others = set(), set()
    for env in envs:
        bucket = mine if env.get("work") else others
        bucket |= environment_phrases(env, manual)
        for p in env.get("projects", []):
            bucket |= project_phrases(p)
    return sorted(t for t in (mine - others) | always if len(t) >= MIN_TERM)


def load_forced_terms(paths):
    """The manual `work_terms` lists of the alias files that exist, in file order."""
    terms = []
    for path in paths:
        values = read_manual_file(path).get("work_terms") or []
        terms.extend(v for v in values if isinstance(v, str))
    return terms


def load_previous_terms(context_dir):
    """The terms of the last work-terms.json, or None when it is missing or malformed."""
    try:
        data = json.loads((pathlib.Path(context_dir) / "work-terms.json").read_text())
    except (OSError, ValueError):
        return None
    terms = data.get("terms") if isinstance(data, dict) else None
    ok = isinstance(terms, list) and all(isinstance(t, str) for t in terms)
    return terms if ok else None


def project_hotwords(p, manual_hotwords):
    """The hotword phrases of one project: its title in file casing, then the manual ones."""
    words = name_words(p["title"]) or name_words(p["folder"])
    phrases = [title_case(" ".join(words))]
    phrases += manual_hotwords.get(norm_key(p["title"]), [])
    phrases += manual_hotwords.get(norm_key(p["folder"]), [])
    return [ph for ph in phrases if ph]


def hotword_candidates(envs, manual_hotwords):
    """Spoken names of the projects with recent threads, in hotword-file casing: the title
    (the words spaced when it has several) and the manual `hotwords` entries. Misheard
    spellings are left out: boosting them would teach the recogniser the mistake."""
    active = [
        p
        for env in envs
        for p in env.get("projects", [])
        if p["threads"] and norm_key(p["title"]) != "noproject"
    ]
    phrases = [ph for p in active for ph in project_hotwords(p, manual_hotwords)]
    return list(dict.fromkeys(phrases))


def read_hotwords(path):
    try:
        lines = pathlib.Path(path).read_text().splitlines()
    except OSError:
        return set()
    return {ln.strip().lower() for ln in lines if ln.strip()}


def ago_label(env):
    if env.get("reachable"):
        return "ok"
    since = env.get("last_good_at") or "never"
    return f"UNREACHABLE (data from {since})"


def thread_line(kind, t, summary_len):
    parts = [f'- {kind}: "{t["title"][:70]}"']
    if t.get("branch"):
        parts.append(f"on {t['branch']}")
    parts.append(f"updated {(t['updated_at'] or '?')[:16].replace('T', ' ')}Z")
    line = " ".join(parts)
    if t.get("no_messages"):
        line += ". No messages yet"
    elif summary_len and t.get("summary"):
        line += ". Latest: " + t["summary"][:summary_len]
    return line


def open_prs(threads):
    """One '- open PRs' line for the distinct open pull requests of `threads` (or none)."""
    prs = {}
    for owner, pr in ((x, pr) for x in threads for pr in x["pull_requests"]):
        if pr["state"] == "open":
            prs.setdefault((pr["repository"], pr["number"]), owner["title"][:40])
    shown = [f"#{n} ({title})" for (_, n), title in list(prs.items())[:6]]
    return ["- open PRs: " + ", ".join(shown)] if shown else []


def project_lines(p, summary_len, max_lines):
    threads = p["threads"]
    active = [t for t in threads if t["state"] in ("running", "waiting")]
    failed = [t for t in threads if t["state"] == "error"]
    finished = [t for t in threads if t["state"] in ("done", "idle", "stopped")]
    lines = [thread_line(t["state"], t, summary_len) for t in active]
    lines += [thread_line("last finished", t, summary_len) for t in finished[:1]]
    lines += [thread_line("failed", t, summary_len) for t in failed[:2]]
    return (lines + open_prs(threads))[:max_lines]


def md_head(digest):
    envs = digest["environments"]
    state = "; ".join(
        f"{e['label']}{' (WORK)' if e.get('work') else ''} {ago_label(e)}" for e in envs
    )
    return [
        "# T3 projects digest",
        (
            f"generated {digest['generated_at']}, last {digest['window_days']} days. "
            "Older than 15 minutes: read the live thread instead."
        ),
        "environments: " + state,
        "WORK sections are for voice answers only, never post them to Matrix.",
        "",
    ]


def md_sections(envs):
    """[(last_activity, env, project)] of the projects with threads, newest first."""
    found = [
        (p["last_activity"] or "", env, p)
        for env in envs
        for p in env.get("projects", [])
        if p["threads"]
    ]
    return sorted(found, key=lambda s: s[0], reverse=True)


def render_md(digest, cap=MD_CAP):
    """Markdown for a model prompt: newest project first, shrunk until it fits `cap` bytes."""
    envs = digest["environments"]
    head = md_head(digest)
    sections = md_sections(envs)
    quiet = [
        p["title"] for e in envs for p in e.get("projects", []) if not p["threads"]
    ]
    tail = quiet_line(list(dict.fromkeys(quiet)))
    for summary_len, max_lines in ((220, 6), (140, 5), (80, 4), (0, 4), (0, 2)):
        body = render_sections(sections, summary_len, max_lines, len(sections))
        text = "\n".join(head + body + tail) + "\n"
        if len(text.encode()) <= cap:
            return text
    for keep in range(len(sections) - 1, -1, -1):
        body = render_sections(sections, 0, 2, keep)
        omitted = [
            f"(+{len(sections) - keep} older projects omitted, see t3-digest.json)"
        ]
        text = "\n".join(head + body + omitted) + "\n"
        if len(text.encode()) <= cap:
            return text
    return "\n".join(head)[:cap] + "\n"


def render_sections(sections, summary_len, max_lines, keep):
    out = []
    for _, env, p in sections[:keep]:
        mark = " WORK" if env.get("work") else ""
        stale = "" if env.get("reachable") else " (UNREACHABLE, old data)"
        out.append(f"## {p['title']} @{env['label']}{mark}{stale}")
        if p["names"]:
            out.append("heard as: " + ", ".join(p["names"][:6]))
        out += project_lines(p, summary_len, max_lines)
        out.append("")
    return out


def quiet_line(quiet):
    if not quiet:
        return []
    return ["no thread in the window: " + ", ".join(quiet[:30])]


def write_private(path, text):
    """Write `text` to `path` atomically with mode 0600 (temp file, fsync, rename)."""
    path = pathlib.Path(path)
    tmp = path.with_name(f".{path.name}.tmp{os.getpid()}")
    tmp.unlink(missing_ok=True)
    tmp.touch(mode=0o600)  # created private before any content is written
    try:
        with tmp.open("w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def write_outputs(context_dir, digest, aliases, hotwords, terms):
    context_dir = pathlib.Path(context_dir)
    context_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    context_dir.chmod(0o700)
    payload = {"generated_at": digest["generated_at"], "terms": terms}
    write_private(context_dir / "work-terms.json", json.dumps(payload, indent=1) + "\n")
    write_private(context_dir / "t3-aliases.json", json.dumps(aliases, indent=1) + "\n")
    write_private(
        context_dir / "t3-hotwords.txt",
        "\n".join(hotwords) + ("\n" if hotwords else ""),
    )
    write_private(context_dir / "t3-digest.md", render_md(digest))
    write_private(context_dir / "t3-digest.json", json.dumps(digest, indent=1) + "\n")


def load_previous(context_dir):
    try:
        return json.loads((pathlib.Path(context_dir) / "t3-digest.json").read_text())
    except (OSError, ValueError):
        return None


def counts(digest):
    envs = digest["environments"]
    projects = [p for e in envs for p in e.get("projects", [])]
    threads = [t for p in projects for t in p["threads"]]
    return (
        f"{len(envs)} environments ({sum(1 for e in envs if e.get('reachable'))} reachable), "
        f"{len(projects)} projects ({sum(1 for p in projects if p['threads'])} active), "
        f"{len(threads)} threads, {sum(1 for t in threads if t.get('summary'))} summaries"
    )


# ---- command line -------------------------------------------------------------------


def parse_args(argv):
    p = argparse.ArgumentParser(prog="t3-digest", description=__doc__.split("\n")[0])
    p.add_argument(
        "--dry-run", action="store_true", help="collect and print counts, write nothing"
    )
    p.add_argument(
        "--print-hotwords",
        action="store_true",
        help="print the hotword lines the live file lacks, from the last digest (no network)",
    )
    p.add_argument(
        "--hotwords-file", default=os.environ.get("HOTWORDS_FILE", str(LIVE_HOTWORDS))
    )
    p.add_argument(
        "--context-dir",
        default=os.environ.get("IRIS_CONTEXT_DIR", str(DEFAULT_CONTEXT)),
    )
    p.add_argument("--days", type=int, default=WINDOW_DAYS)
    p.add_argument(
        "--work-env",
        action="append",
        help="label of a work environment (repeatable); replaces the lines of the "
        "site work-terms file ($IRIS_SITE_WORK_TERMS, else ~/.config/iris/work-terms)",
    )
    p.add_argument("--aliases", default=os.environ.get("T3_DIGEST_ALIASES"))
    p.add_argument("--extra-aliases", default=str(EXTRA_ALIASES))
    p.add_argument(
        "--token-file", default=os.environ.get("T3_DIGEST_TOKEN", str(DEFAULT_TOKEN))
    )
    p.add_argument("--url", default=os.environ.get("T3_DIGEST_URL"))
    p.add_argument(
        "--local-label", default=os.environ.get("T3_DIGEST_LOCAL", socket.gethostname())
    )
    p.add_argument(
        "--max-reads", type=int, default=80, help="thread reads per environment"
    )
    p.add_argument("--reads-per-project", type=int, default=6)
    p.add_argument(
        "--deadline", type=int, default=120, help="seconds spent on thread reads"
    )
    p.add_argument(
        "--allow-remote", action="store_true", help="allow a non-private MCP host"
    )
    return p.parse_args(argv)


def alias_files(args):
    here = pathlib.Path(__file__).resolve().parent
    shipped = pathlib.Path(args.aliases) if args.aliases else None
    if shipped is None:
        shipped = DEFAULT_ALIASES if DEFAULT_ALIASES.exists() else here / "aliases.json"
    return [shipped, args.extra_aliases]


def print_hotwords(args):
    digest = load_previous(args.context_dir)
    if digest is None:
        print("t3-digest: no digest yet, run t3-digest first", file=sys.stderr)
        return 1
    _, manual_hotwords = load_manual(alias_files(args))
    have = read_hotwords(args.hotwords_file)
    wanted = hotword_candidates(digest["environments"], manual_hotwords)
    add = [h for h in wanted if h.lower() not in have]
    print(
        f"# would add to {args.hotwords_file} ({len(add)} lines; nothing was changed)"
    )
    for line in add:
        print(line)
    return 0


def run(args):
    work = {w.lower() for w in (args.work_env or site_work_envs())}
    url = args.url or default_url(args.token_file)
    check_endpoint(url, args.allow_remote)
    manual, manual_hotwords = load_manual(alias_files(args))
    previous = load_previous(args.context_dir)
    opts = {
        "days": args.days,
        "max_reads": args.max_reads,
        "reads_per_project": args.reads_per_project,
        "deadline": args.deadline,
        "started": time.monotonic(),
    }
    now = now_utc()
    client = None
    try:
        client = McpClient(url, load_token(args.token_file))
        client.start()
        envs, local_ok = collect_all(
            client, args.local_label, work, manual, opts, previous, now
        )
    except (
        DigestError
    ) as e:  # no token, or T3 not answering: keep the last good data, dated
        envs, local_ok = (
            all_unreachable(previous, args.local_label, work, str(e)),
            False,
        )
    finally:
        if client:
            client.close()
    digest = {"generated_at": iso(now), "window_days": args.days, "environments": envs}
    terms = work_terms(
        envs,
        work,
        manual,
        load_previous_terms(args.context_dir),
        load_forced_terms(alias_files(args)),
    )
    if not args.dry_run:
        write_outputs(
            args.context_dir,
            digest,
            alias_table(envs, iso(now)),
            hotword_candidates(envs, manual_hotwords),
            terms,
        )
    print(f"t3-digest: {counts(digest)}, {len(terms)} work terms")
    for e in envs:
        if not e.get("reachable"):
            print(
                f"t3-digest: environment {e['label']} unreachable: {e.get('error')}",
                file=sys.stderr,
            )
    return 0 if local_ok else 1


def main(argv=None):
    args = parse_args(sys.argv[1:] if argv is None else argv)
    try:
        if args.print_hotwords:
            return print_hotwords(args)
        return run(args)
    except DigestError as e:
        print(f"t3-digest: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
