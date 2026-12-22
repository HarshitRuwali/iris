//! Seeding (`importer.py`): the facts in seed.json and a one-time import of Hermes's notes.
//! Both build a plan first and only [`apply_plan`] writes.

use crate::memory::Memory;
use crate::scope::PERSONAL;
use crate::store::{chars, head, one_line, slug, NewFact, MAX_BODY, MAX_DESCRIPTION, TYPES};
use crate::{guard, os_error, Error, Result};
use iris_core::text::{is_space, trim};
use iris_pyjson::py::{loads, Py};
use regex::Regex;
use std::collections::HashSet;
use std::path::Path;
use std::sync::LazyLock;

/// The seed file of this build, the one installed beside the Python package.
pub const SEED: &str = include_str!("../iris_memory/seed.json");
pub const HERMES_DIR: &str = "~/.hermes/memories";

fn compile(pattern: &str) -> Regex {
    Regex::new(pattern).expect("a constant pattern")
}

static SEPARATOR: LazyLock<Regex> = LazyLock::new(|| compile(r"(?m)^§\s*$"));
static HEADING: LazyLock<Regex> = LazyLock::new(|| compile(r"(?m)^##+\s+(.*)$"));
static LABEL: LazyLock<Regex> = LazyLock::new(|| compile(r"^\*\*(.+?):?\*\*"));
static LEAD: LazyLock<Regex> = LazyLock::new(|| compile(r"^\*\*.+?\*\*:?"));

pub struct Planned {
    pub create: bool,
    pub kind: String,
    pub name: String,
    pub description: String,
    pub body: String,
    pub source: String,
    pub reason: String,
}

impl Planned {
    fn skip(kind: &str, name: &str, description: &str, source: &str, reason: &str) -> Planned {
        Planned {
            create: false,
            kind: kind.to_owned(),
            name: name.to_owned(),
            description: description.to_owned(),
            body: String::new(),
            source: source.to_owned(),
            reason: reason.to_owned(),
        }
    }

    pub fn line(&self) -> String {
        let status = if self.create { "create" } else { "skip" };
        let mut line = format!(
            "{status:6} [{}] {}: {}",
            self.kind, self.name, self.description
        );
        if !self.reason.is_empty() {
            line.push_str(&format!(" ({})", self.reason));
        }
        line
    }
}

fn plain(text: &str) -> String {
    one_line(&text.replace(['*', '`', '#', '>'], ""))
}

fn first_sentence(text: &str) -> String {
    let limit = MAX_DESCRIPTION - 40;
    let flat = plain(text);
    // The first space after a full stop, a `!` or a `?`.
    let cut = flat
        .match_indices(' ')
        .find(|(at, _)| flat[..*at].ends_with(['.', '!', '?']))
        .map_or(flat.as_str(), |(at, _)| &flat[..at]);
    if chars(cut) <= limit {
        return cut.to_owned();
    }
    let short = head(cut, limit);
    let short = short.rsplit_once(' ').map_or(short, |(a, _)| a);
    format!("{}...", short.trim_end_matches([',', ';', ':', '-']))
}

fn unique(name: String, taken: &mut HashSet<String>) -> String {
    let base = name.clone();
    let mut name = name;
    let mut number = 2;
    while taken.contains(&name) {
        name = head(&format!("{base}-{number}"), 80).to_owned();
        number += 1;
    }
    taken.insert(name.clone());
    name
}

#[allow(clippy::too_many_arguments)]
fn plan_entry(
    memory: &Memory,
    kind: &str,
    name: &str,
    description: &str,
    body: &str,
    source: &str,
    taken: &mut HashSet<String>,
) -> Result<Planned> {
    let skip = |name: &str, reason: &str| Planned::skip(kind, name, description, source, reason);
    let name = match slug(name) {
        Ok(n) => unique(n, taken),
        Err(e) => return Ok(skip("?", &e.to_string())),
    };
    let body = trim(body);
    if chars(body) > MAX_BODY {
        return Ok(skip(&name, &format!("longer than {MAX_BODY} characters")));
    }
    if let Some(category) = guard::check(&format!("{name} {description} {body}")) {
        return Ok(skip(&name, &format!("sensitive ({category})")));
    }
    if memory.store.active_by_name(&name, PERSONAL)?.is_some() {
        let mut item = skip(&name, "a fact with this name exists");
        item.body = body.to_owned();
        return Ok(item);
    }
    Ok(Planned {
        create: true,
        kind: kind.to_owned(),
        name,
        description: head(description, MAX_DESCRIPTION).to_owned(),
        body: body.to_owned(),
        source: source.to_owned(),
        reason: String::new(),
    })
}

/// The facts of the seed text; one that already exists by name is skipped.
pub fn plan_seed(memory: &Memory, text: &str) -> Result<Vec<Planned>> {
    let bad = || Error::Other("the seed file is not a list of facts".into());
    let Some(Py::List(entries)) = loads(text) else {
        return Err(bad());
    };
    let mut taken = HashSet::new();
    let mut plan = Vec::new();
    for entry in &entries {
        let get = |key: &str| entry.get(key).map(Py::to_str);
        let kind = get("type").unwrap_or_default();
        if !TYPES.contains(&kind.as_str()) {
            let name = get("name").unwrap_or_else(|| "?".into());
            plan.push(Planned::skip(&kind, &name, "", "seed", "bad type"));
            continue;
        }
        let (Some(name), Some(description), Some(body)) =
            (get("name"), get("description"), get("body"))
        else {
            return Err(bad());
        };
        let source = get("source").unwrap_or_else(|| "seed".into());
        plan.push(plan_entry(
            memory,
            &kind,
            &name,
            &description,
            &body,
            &source,
            &mut taken,
        )?);
    }
    Ok(plan)
}

/// The bold label that opens an entry, else its first five words.
fn label_of(chunk: &str) -> String {
    match LABEL.captures(chunk) {
        Some(c) => c[1].to_owned(),
        None => plain(chunk)
            .split(is_space)
            .filter(|w| !w.is_empty())
            .take(5)
            .collect::<Vec<_>>()
            .join(" "),
    }
}

/// (label, text) pairs: `§` entries, or the `##` sections of a topic file.
fn entries_of(text: &str) -> Vec<(String, String)> {
    if SEPARATOR.is_match(text) {
        return SEPARATOR
            .split(text)
            .map(trim)
            .filter(|c| !c.is_empty())
            .map(|c| (label_of(c), c.to_owned()))
            .collect();
    }
    let headings: Vec<_> = HEADING.captures_iter(text).collect();
    let ends = headings
        .iter()
        .skip(1)
        .map(|c| c.get(0).map_or(text.len(), |m| m.start()))
        .chain([text.len()]);
    headings
        .iter()
        .zip(ends)
        .filter_map(|(c, end)| {
            let body = trim(&text[c.get(0)?.end()..end]);
            (!body.is_empty()).then(|| (trim(&c[1]).to_owned(), body.to_owned()))
        })
        .collect()
}

/// `label: first sentence of the text after the label`, one line.
fn describe(label: &str, chunk: &str) -> String {
    let rest = LEAD.replace(chunk, "");
    let rest = trim(&rest);
    let sentence = first_sentence(if rest.is_empty() { chunk } else { rest });
    let head = plain(label);
    if !head.is_empty() && !sentence.is_empty() && !sentence.contains(&head) {
        format!("{head}: {sentence}")
    } else if sentence.is_empty() {
        head
    } else {
        sentence
    }
}

fn plan_file(memory: &Memory, path: &Path, taken: &mut HashSet<String>) -> Result<Vec<Planned>> {
    let file = path
        .file_name()
        .map_or_else(String::new, |n| n.to_string_lossy().into_owned());
    let source = format!("import:hermes/{file}");
    let excluded = match file.as_str() {
        "MEMORY_STACK.md" => Some("how-to for a service, derivable from its repo"),
        "DASHBOARD.md" => Some("a weekly tracker, transient"),
        "IRIS_BLINDSPOTS.md" => Some("an audit report of one day, not a standing fact"),
        _ => None,
    };
    if let Some(reason) = excluded {
        return Ok(vec![Planned::skip("reference", &file, "", &source, reason)]);
    }
    let kind = match file.as_str() {
        "USER.md" => "user",
        "MEMORY_CAREER.md" | "MEMORY_PROJECTS.md" | "MEMORY_AUTOMATION.md" => "project",
        _ => "reference",
    };
    let stem = path
        .file_stem()
        .map_or_else(String::new, |n| n.to_string_lossy().into_owned())
        .to_lowercase()
        .replace('_', "-");
    let text = std::fs::read(path).map_err(|e| os_error(&e, path))?;
    let text = String::from_utf8(text)
        .map_err(|_| Error::Other(format!("{} is not UTF-8", path.display())))?
        .replace("\r\n", "\n")
        .replace('\r', "\n");
    let mut plan = Vec::new();
    for (label, chunk) in entries_of(&text) {
        if chunk.starts_with("Topics:") || chunk.starts_with("Index, kept short") {
            let reason = "an index pointer, derivable";
            plan.push(Planned::skip(kind, &label, "", &source, reason));
            continue;
        }
        let description = describe(&label, &chunk);
        let name = format!("{stem}-{label}");
        plan.push(plan_entry(
            memory,
            kind,
            &name,
            &description,
            &chunk,
            &source,
            taken,
        )?);
    }
    Ok(plan)
}

/// What importing Hermes's `*.md` notes would do. Reads the files, never writes them.
pub fn plan_hermes(memory: &Memory, directory: &Path) -> Result<Vec<Planned>> {
    let mut paths: Vec<_> = std::fs::read_dir(directory)
        .into_iter()
        .flatten()
        .filter_map(|e| Some(e.ok()?.path()))
        .filter(|p| p.to_string_lossy().ends_with(".md"))
        .collect();
    paths.sort();
    let mut taken = HashSet::new();
    let mut plan = Vec::new();
    for path in paths {
        plan.extend(plan_file(memory, &path, &mut taken)?);
    }
    Ok(plan)
}

/// Write the `create` entries; returns how many were written.
pub fn apply_plan(memory: &Memory, plan: &[Planned]) -> Result<usize> {
    let mut written = 0;
    for item in plan.iter().filter(|i| i.create) {
        memory.remember(NewFact {
            kind: &item.kind,
            name: &item.name,
            description: &item.description,
            body: &item.body,
            source: &item.source,
            scope: PERSONAL,
        })?;
        written += 1;
    }
    Ok(written)
}
