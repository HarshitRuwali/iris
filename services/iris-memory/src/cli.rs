//! The command line of `iris_memory_cli.py`: the same options, output and exit codes.

use crate::memory::Memory;
use crate::scope::{PERSONAL, WORK};
use crate::semantic::Semantic;
use crate::store::{Episode, Fact, NewFact, Store, DEFAULT_DB, TYPES};
use crate::{distill, importer, mcp, os_error, Error, Result};
use iris_core::argparse::{self, Arg, Matches, Parser};
use iris_core::paths::{self, Env};
use iris_core::text::trim;
use iris_pyjson::py::{loads, Py};
use rusqlite::types::Value as Sql;
use std::ffi::OsString;
use std::io::{self, BufRead, Write};
use std::path::{Path, PathBuf};

mod help;

const SCOPE: Arg = Arg::value("--scope").choices(&["personal", "work"]);

const TOP: Parser = Parser {
    name: "iris-memory",
    help: help::MAIN,
    args: &[Arg::value("--db"), Arg::flag("--no-semantic")],
};

const COMMANDS: [Parser; 13] = [
    Parser {
        name: "profile",
        help: help::PROFILE,
        args: &[SCOPE],
    },
    Parser {
        name: "recall",
        help: help::RECALL,
        args: &[
            SCOPE,
            Arg::positional("query"),
            Arg::value("--limit").short('k').int(),
        ],
    },
    Parser {
        name: "remember",
        help: help::REMEMBER,
        args: &[
            Arg::value("--type").choices(&TYPES).required(),
            Arg::value("--name").required(),
            Arg::value("--description").required(),
            Arg::value("--body").required(),
            Arg::value("--source"),
            SCOPE,
        ],
    },
    Parser {
        name: "forget",
        help: help::FORGET,
        args: &[Arg::positional("id").int()],
    },
    Parser {
        name: "episodes",
        help: help::EPISODES,
        args: &[
            Arg::value("--count").short('n').int(),
            Arg::value("--query"),
            Arg::value("--since"),
            SCOPE,
        ],
    },
    Parser {
        name: "log",
        help: help::LOG,
        args: &[
            Arg::value("--origin").required(),
            Arg::value("--said").required(),
            Arg::value("--reply"),
            Arg::value("--actions"),
            Arg::flag("--work"),
        ],
    },
    Parser {
        name: "summarise",
        help: help::SUMMARISE,
        args: &[
            Arg::value("--date"),
            Arg::flag("--force"),
            Arg::value("--scope").choices(&["personal", "work", "all"]),
        ],
    },
    Parser {
        name: "distill",
        help: help::DISTILL,
        args: &[Arg::value("--since"), Arg::flag("--dry-run"), SCOPE],
    },
    Parser {
        name: "export",
        help: help::EXPORT,
        args: &[Arg::value("--out"), Arg::flag("--all"), SCOPE],
    },
    Parser {
        name: "seed",
        help: help::SEED,
        args: &[Arg::flag("--apply"), Arg::value("--file")],
    },
    Parser {
        name: "import-hermes",
        help: help::IMPORT_HERMES,
        args: &[Arg::flag("--apply"), Arg::value("--dir")],
    },
    Parser {
        name: "sync",
        help: help::SYNC,
        args: &[],
    },
    Parser {
        name: "mcp",
        help: help::MCP,
        args: &[],
    },
];

/// The program: read the words, open the store, run the command. Returns the exit code.
pub fn run(args: &[OsString], env: &Env, out: &mut dyn Write) -> i32 {
    let found = match argparse::parse_or_exit(&TOP, "command", &COMMANDS, args, out) {
        Ok(found) => found,
        Err(code) => return code,
    };
    match command(&found, env, out) {
        Ok(code) => code,
        Err(e) => {
            eprintln!("iris-memory: {e}");
            1
        }
    }
}

fn open(found: &Matches, env: &Env) -> Result<Memory> {
    let home = |raw: &std::ffi::OsStr| {
        paths::expand_home(raw, env).map_err(|e| Error::Other(e.to_string()))
    };
    let path = match found.get("--db").filter(|p| !p.is_empty()) {
        Some(path) => home(path.as_ref())?,
        None => home(env.get("IRIS_MEMORY_DB").unwrap_or(DEFAULT_DB.as_ref()))?,
    };
    let default_dir = home(DEFAULT_DB.as_ref())
        .ok()
        .and_then(|p| p.parent().map(Path::to_path_buf));
    let store = Store::open(&path, default_dir.as_deref())?;
    let url = env
        .get("IRIS_MEMORY_SEMANTIC_URL")
        .map(|v| v.to_string_lossy().into_owned())
        .unwrap_or_default();
    let semantic = (!found.has("--no-semantic"))
        .then(|| Semantic::new(&url))
        .flatten();
    Ok(Memory::new(store, semantic, env.clone()))
}

fn say(out: &mut dyn Write, line: &str) -> Result<()> {
    writeln!(out, "{line}").map_err(|e| Error::Other(e.to_string()))
}

fn scope_of<'a>(found: &'a Matches, default: &'a str) -> &'a str {
    found.get("--scope").unwrap_or(default)
}

fn print_facts(facts: &[Fact], out: &mut dyn Write) -> Result<i32> {
    for f in facts {
        say(
            out,
            &format!(
                "[{}] ({}) {}: {}\n    {}",
                f.id, f.kind, f.name, f.description, f.body
            ),
        )?;
    }
    Ok(i32::from(facts.is_empty()))
}

fn show_plan(
    memory: &Memory,
    plan: &[importer::Planned],
    apply: bool,
    out: &mut dyn Write,
) -> Result<i32> {
    for item in plan {
        say(out, &item.line())?;
    }
    let creates = plan.iter().filter(|i| i.create).count();
    let skipped = plan.len() - creates;
    if apply {
        let written = importer::apply_plan(memory, plan)?;
        say(out, &format!("wrote {written} facts, skipped {skipped}"))?;
    } else {
        say(
            out,
            &format!("dry run: {creates} would be written, {skipped} skipped; add --apply"),
        )?;
    }
    Ok(0)
}

/// `date.fromisoformat`, with its sentences for the two mistakes that are likely.
fn date_of(text: &str) -> Result<(i32, u32, u32)> {
    let fail = |m: String| Error::Other(m);
    let bad = || {
        fail(format!(
            "Invalid isoformat string: {}",
            iris_core::text::py_repr(text)
        ))
    };
    let digits: String = text.chars().filter(|c| *c != '-').collect();
    let calendar = matches!(text.len(), 8 | 10)
        && digits.len() == 8
        && digits.bytes().all(|b| b.is_ascii_digit());
    if calendar {
        let number = |a: usize, b: usize| digits[a..b].parse::<u32>().unwrap_or_default();
        let (year, month, day) = (number(0, 4) as i32, number(4, 6), number(6, 8));
        if !(1..=12).contains(&month) {
            return Err(fail(format!("month must be in 1..12, not {month}")));
        }
        if !iris_host::clock::valid_date(year, month, day) {
            let last = (28..=31)
                .rev()
                .find(|d| iris_host::clock::valid_date(year, month, *d))
                .unwrap_or(31);
            return Err(fail(format!(
                "day {day} must be in range 1..{last} for month {month} in year {year}"
            )));
        }
        return Ok((year, month, day));
    }
    if text.len() > 10 || !text.contains('W') {
        return Err(bad());
    }
    // An ISO week date: take it through its midnight.
    let at = iris_host::isodate::timestamp(text).ok_or_else(bad)?;
    let t = iris_host::clock::local(at);
    Ok((t.year, t.month, t.day))
}

/// Both scopes, showing the personal summary and only naming the work one.
fn summarise_both(
    memory: &Memory,
    day: (i32, u32, u32),
    shown: &str,
    force: bool,
    out: &mut dyn Write,
) -> Result<i32> {
    let personal = memory.summarise(day, force, PERSONAL)?;
    memory.summarise(day, force, WORK)?;
    let work = memory.store.get_summary(shown, WORK)?;
    match personal.filter(|p| !p.is_empty()) {
        Some(text) => say(out, &text)?,
        None => say(out, &format!("no exchanges to summarise on {shown}"))?,
    }
    if work.is_some_and(|w| !w.is_empty()) {
        say(
            out,
            &format!("work summary written for {shown} (show it with --scope work)"),
        )?;
    }
    Ok(0)
}

fn summarise(found: &Matches, memory: &Memory, out: &mut dyn Write) -> Result<i32> {
    let day = match found.get("--date").filter(|d| !d.is_empty()) {
        Some(text) => date_of(text)?,
        None => {
            let today = iris_host::clock::local(iris_host::clock::system_now());
            iris_host::clock::civil_from_days(today.days() - 1)
        }
    };
    let shown = format!("{:04}-{:02}-{:02}", day.0, day.1, day.2);
    let force = found.has("--force");
    let scope = scope_of(found, "all");
    if scope == "all" {
        return summarise_both(memory, day, &shown, force, out);
    }
    match memory.summarise(day, force, scope)? {
        Some(text) if !text.is_empty() => say(out, &text)?,
        _ => say(
            out,
            &format!("no {scope} exchanges to summarise on {shown}"),
        )?,
    }
    Ok(0)
}

fn log(found: &Matches, memory: &Memory, out: &mut dyn Write) -> Result<i32> {
    let Some(Py::List(actions)) = loads(found.get("--actions").unwrap_or("[]")) else {
        return Err(Error::Invalid("--actions must be a JSON list".into()));
    };
    let id = memory.log_episode(
        found.get("--origin").unwrap_or_default(),
        found.get("--said").unwrap_or_default(),
        found.get("--reply").unwrap_or_default(),
        &actions,
        found.has("--work"),
    )?;
    say(out, &format!("logged episode {id}"))?;
    Ok(0)
}

fn episodes(found: &Matches, memory: &Memory, out: &mut dyn Write) -> Result<i32> {
    let count = found.int("--count").unwrap_or(10);
    let scope = scope_of(found, PERSONAL);
    let listed: Vec<Episode> = match found.get("--query").filter(|q| !trim(q).is_empty()) {
        Some(query) => {
            let since = Sql::Text(found.get("--since").unwrap_or_default().to_owned());
            memory.search_episodes(query, since, count, scope)?
        }
        None if found.get("--query").is_some_and(|q| !q.is_empty()) => Vec::new(),
        None => memory.recent(count, scope)?,
    };
    for e in listed {
        say(
            out,
            &format!("{} {}: {} => {}", e.ts, e.origin, e.said, e.reply),
        )?;
    }
    Ok(0)
}

fn recall(found: &Matches, memory: &Memory, out: &mut dyn Write) -> Result<i32> {
    let limit = found.int("--limit").unwrap_or(5);
    let query = found.get("query").unwrap_or_default();
    let facts = memory.recall(query, limit, scope_of(found, PERSONAL))?;
    print_facts(&facts, out)
}

fn remember(found: &Matches, memory: &Memory, out: &mut dyn Write) -> Result<i32> {
    let text = |name: &str| found.get(name).unwrap_or_default();
    let fact = memory.remember(NewFact {
        kind: text("--type"),
        name: text("--name"),
        description: text("--description"),
        body: text("--body"),
        source: found.get("--source").unwrap_or("cli"),
        scope: scope_of(found, PERSONAL),
    })?;
    let work = if fact.scope == WORK {
        " (work scope)"
    } else {
        ""
    };
    say(out, &format!("saved [{}] {}{work}", fact.id, fact.name))?;
    Ok(0)
}

fn forget(found: &Matches, memory: &Memory, out: &mut dyn Write) -> Result<i32> {
    let id = found.int("id").unwrap_or_default();
    let done = memory.forget(id)?;
    let line = if done {
        format!("forgot [{id}]")
    } else {
        format!("no fact with id {id}")
    };
    say(out, &line)?;
    Ok(i32::from(!done))
}

fn distill_pass(found: &Matches, memory: &Memory, out: &mut dyn Write) -> Result<i32> {
    let pass = distill::distill(
        memory,
        found.get("--since"),
        found.has("--dry-run"),
        scope_of(found, PERSONAL),
    )?;
    let mut line = format!("{} exchanges read", pass.episodes);
    if !pass.model.is_empty() {
        line.push_str(&format!(" with {}", pass.model));
    }
    say(out, &line)?;
    for outcome in pass.outcomes {
        say(out, &outcome.line())?;
    }
    Ok(0)
}

fn seed(found: &Matches, memory: &Memory, out: &mut dyn Write) -> Result<i32> {
    let seed = match found.get("--file") {
        Some(file) => std::fs::read_to_string(file).map_err(|e| os_error(&e, Path::new(file)))?,
        None => importer::SEED.to_owned(),
    };
    let plan = importer::plan_seed(memory, &seed)?;
    show_plan(memory, &plan, found.has("--apply"), out)
}

fn import_hermes(found: &Matches, memory: &Memory, env: &Env, out: &mut dyn Write) -> Result<i32> {
    let dir = found.get("--dir").unwrap_or(importer::HERMES_DIR);
    let dir = paths::expand_home(dir.as_ref(), env).unwrap_or_else(|_| PathBuf::from(dir));
    let plan = importer::plan_hermes(memory, &dir)?;
    show_plan(memory, &plan, found.has("--apply"), out)
}

fn sync(memory: &Memory, out: &mut dyn Write) -> Result<i32> {
    let (pushed, skipped) = memory.sync()?;
    say(
        out,
        &format!(
            "pushed {pushed}, skipped {skipped} (semantic service down, off, or text not sendable)"
        ),
    )?;
    Ok(0)
}

fn profile(found: &Matches, memory: &Memory, out: &mut dyn Write) -> Result<i32> {
    let profile = memory.profile(scope_of(found, PERSONAL))?;
    say(out, &profile)?;
    Ok(0)
}

fn command(found: &Matches, env: &Env, out: &mut dyn Write) -> Result<i32> {
    let memory = open(found, env)?;
    match found.command {
        "profile" => profile(found, &memory, out),
        "recall" => recall(found, &memory, out),
        "remember" => remember(found, &memory, out),
        "forget" => forget(found, &memory, out),
        "episodes" => episodes(found, &memory, out),
        "log" => log(found, &memory, out),
        "summarise" => summarise(found, &memory, out),
        "distill" => distill_pass(found, &memory, out),
        _ => upkeep(found, &memory, env, out),
    }
}

/// The commands that move facts in or out, and the server.
fn upkeep(found: &Matches, memory: &Memory, env: &Env, out: &mut dyn Write) -> Result<i32> {
    match found.command {
        "export" => export(found, memory, out),
        "seed" => seed(found, memory, out),
        "import-hermes" => import_hermes(found, memory, env, out),
        "sync" => sync(memory, out),
        _ => serve(memory, env, io::stdin().lock(), out).map(|()| 0),
    }
}

fn serve(memory: &Memory, env: &Env, source: impl BufRead, out: &mut dyn Write) -> Result<()> {
    let writes = env.get("IRIS_MEMORY_MCP_WRITE").is_some_and(|v| v == "1");
    mcp::Server::new(memory, writes)
        .serve(source, out)
        .map_err(|e| Error::Other(e.to_string()))
}

fn export(found: &Matches, memory: &Memory, out: &mut dyn Write) -> Result<i32> {
    let text =
        crate::memory::export_markdown(memory, found.has("--all"), scope_of(found, PERSONAL))?;
    let Some(file) = found.get("--out").filter(|f| !f.is_empty()) else {
        out.write_all(text.as_bytes())
            .map_err(|e| Error::Other(e.to_string()))?;
        return Ok(0);
    };
    // A bare name is in the working directory.
    let path = if file.contains('/') {
        PathBuf::from(file)
    } else {
        Path::new(".").join(file)
    };
    iris_core::atomic::write_private(&path, text.as_bytes()).map_err(|e| os_error(&e, &path))?;
    say(out, &format!("wrote {file}"))?;
    Ok(0)
}
