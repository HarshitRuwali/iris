//! The writer (`distill.py`): one model pass over recent exchanges that saves durable facts.

use crate::memory::{is_private, transcript, Memory};
use crate::scope::{self, PERSONAL};
use crate::store::{
    chars, clean_fact_fields, head, one_line, parse_ts, utc, words, Episode, NewFact, TYPES,
};
use crate::{guard, Error, Result};
use iris_core::text::trim;
use iris_pyjson::py::{loads, Py};
use std::collections::BTreeSet;

const OPS: [&str; 3] = ["create", "update", "supersede"];
const KEYS: [&str; 7] = [
    "op",
    "type",
    "name",
    "description",
    "body",
    "target",
    "reason",
];
const MAX_OPS: usize = 10;
const MAX_EPISODES: usize = 60;
const SYSTEM: &str = include_str!("distill_system.txt").trim_ascii_end();

struct Op {
    op: String,
    kind: String,
    name: String,
    description: String,
    body: String,
    target: String,
    reason: String,
}

pub struct Outcome {
    op: String,
    name: String,
    status: &'static str,
    detail: String,
}

impl Outcome {
    fn new(op: &str, name: &str, status: &'static str, detail: String) -> Outcome {
        Outcome {
            op: op.to_owned(),
            name: name.to_owned(),
            status,
            detail,
        }
    }

    pub fn line(&self) -> String {
        let mut line = format!("{}: {} {}", self.status, self.op, self.name);
        if !self.detail.is_empty() {
            line.push_str(&format!(" ({})", self.detail));
        }
        line
    }
}

pub struct Pass {
    pub episodes: usize,
    pub outcomes: Vec<Outcome>,
    pub model: String,
}

fn invalid<T>(message: String) -> Result<T> {
    Err(Error::Invalid(message))
}

fn field(raw: &Py, key: &str, limit: usize, required: bool) -> Result<String> {
    let value = match raw.get(key) {
        None => "",
        Some(Py::Str(s)) => trim(s),
        Some(_) => return invalid(format!("{key} must be a string")),
    };
    if required && value.is_empty() {
        return invalid(format!("{key} is empty"));
    }
    if chars(value) > limit {
        return invalid(format!("{key} is longer than {limit} characters"));
    }
    Ok(value.to_owned())
}

fn check_op(raw: &Py) -> Result<Op> {
    let Py::Dict(pairs) = raw else {
        return invalid("operation is not an object".into());
    };
    let extra: BTreeSet<&str> = pairs
        .iter()
        .map(|p| p.0.as_str())
        .filter(|k| !KEYS.contains(k))
        .collect();
    if !extra.is_empty() {
        let extra: Vec<&str> = extra.into_iter().collect();
        return invalid(format!("unknown keys: {}", extra.join(", ")));
    }
    let op = field(raw, "op", 20, true)?;
    if !OPS.contains(&op.as_str()) {
        return invalid(format!("op must be one of {}", OPS.join(", ")));
    }
    let kind = field(raw, "type", 20, true)?;
    if !TYPES.contains(&kind.as_str()) {
        return invalid(format!("type must be one of {}", TYPES.join(", ")));
    }
    let target = field(raw, "target", 80, op != "create")?;
    let description = field(raw, "description", 160, true)?;
    if description.contains('\n') {
        return invalid("description must be one line".into());
    }
    let (name, description, body) = clean_fact_fields(
        &field(raw, "name", 80, true)?,
        &description,
        &field(raw, "body", 4000, true)?,
    )?;
    let reason = field(raw, "reason", 200, true)?;
    if chars(&reason) < 3 {
        return invalid("reason is too short".into());
    }
    Ok(Op {
        op,
        kind,
        name,
        description,
        body,
        target,
        reason: one_line(&reason),
    })
}

/// Without one Markdown code fence around it.
fn strip_fence(text: &str) -> &str {
    let text = trim(text);
    text.strip_prefix("```")
        .and_then(|t| t.strip_suffix("```"))
        .map_or(text, |t| trim(t.strip_prefix("json").unwrap_or(t)))
}

/// The raw operation list of a reply.
fn parse_reply(text: &str) -> Result<Vec<Py>> {
    let fail = |m: &str| Err(Error::Distill(m.to_owned()));
    let Some(data) = loads(strip_fence(text)) else {
        return fail("the model reply is not valid JSON");
    };
    let only = matches!(&data, Py::Dict(p) if p.len() == 1 && p[0].0 == "operations");
    if !only {
        return fail("the model reply must be an object with only an \"operations\" key");
    }
    let Some(Py::List(operations)) = data.get("operations") else {
        return fail("\"operations\" must be a list");
    };
    if operations.len() > MAX_OPS {
        return fail(&format!("more than {MAX_OPS} operations"));
    }
    Ok(operations.clone())
}

/// The same text, or nearly the same words.
fn similar(a: &str, b: &str) -> bool {
    let set = |t: &str| -> BTreeSet<String> {
        let lower = t.to_lowercase();
        words(&lower).map(str::to_owned).collect()
    };
    let (left, right) = (set(a), set(b));
    if left.is_empty() || right.is_empty() {
        return trim(a) == trim(b);
    }
    let shared = left.intersection(&right).count() as f64;
    shared / left.union(&right).count() as f64 >= 0.8
}

/// The oldest batch after `last_id`: what may be shown to a model, and the id of the last
/// episode looked at.
fn pick_episodes(memory: &Memory, mut last_id: i64, scope: &str) -> Result<(Vec<Episode>, i64)> {
    let mut keep = Vec::new();
    while keep.len() < MAX_EPISODES {
        let page = memory
            .store
            .episodes_after(last_id, (MAX_EPISODES * 3) as i64, &[scope])?;
        if page.is_empty() {
            break;
        }
        for e in page {
            last_id = e.id;
            if is_private(&e) {
                continue;
            }
            keep.push(e);
            if keep.len() == MAX_EPISODES {
                break;
            }
        }
    }
    Ok((keep, last_id))
}

/// A new fact; text with a work signal lands in the work scope, so it is checked there.
fn create(memory: &Memory, op: &Op, source: &str, scope: &str) -> Result<Outcome> {
    let scope = memory.scope_of(scope, &[&op.name, &op.description, &op.body])?;
    let same_name = memory.store.active_by_name(&op.name, scope)?;
    if same_name
        .as_ref()
        .is_some_and(|f| similar(&f.body, &op.body))
    {
        let why = "duplicate of the fact with this name".to_owned();
        return Ok(Outcome::new(&op.op, &op.name, "skipped", why));
    }
    let query = format!("{} {}", op.name, op.description);
    for hit in memory.recall(&query, 3, scope)? {
        if similar(&hit.body, &op.body) {
            let why = format!("duplicate of {}", hit.name);
            return Ok(Outcome::new(&op.op, &op.name, "skipped", why));
        }
    }
    memory.remember(NewFact {
        kind: &op.kind,
        name: &op.name,
        description: &op.description,
        body: &op.body,
        source,
        scope,
    })?;
    let why = if same_name.is_some() {
        "replaces the fact with this name"
    } else {
        ""
    };
    Ok(Outcome::new(&op.op, &op.name, "applied", why.to_owned()))
}

fn apply_one(memory: &Memory, op: &Op, source: &str, scope: &str) -> Result<Outcome> {
    if let Err(Error::Sensitive(category)) =
        guard::assert_clean(&[&op.name, &op.description, &op.body])
    {
        return Ok(Outcome::new(
            &op.op,
            &op.name,
            "refused",
            category.to_owned(),
        ));
    }
    let named = if op.target.is_empty() {
        &op.name
    } else {
        &op.target
    };
    let existing = memory.store.active_by_name(named, scope)?;
    if op.op == "create" {
        return create(memory, op, source, scope);
    }
    let Some(existing) = existing else {
        let why = format!(
            "no active fact named {}",
            iris_core::text::py_repr(&op.target)
        );
        return Ok(Outcome::new(&op.op, &op.name, "rejected", why));
    };
    if op.op == "update" {
        memory.update(existing.id, &op.kind, &op.description, &op.body, source)?;
        return Ok(Outcome::new(
            &op.op,
            &existing.name,
            "applied",
            String::new(),
        ));
    }
    memory.supersede(
        existing.id,
        NewFact {
            kind: &op.kind,
            name: &op.name,
            description: &op.description,
            body: &op.body,
            source,
            scope,
        },
    )?;
    let why = format!("replaces {}", existing.name);
    Ok(Outcome::new(&op.op, &op.name, "applied", why))
}

fn run(
    memory: &Memory,
    raw_ops: &[Py],
    source: &str,
    dry_run: bool,
    scope: &str,
) -> Result<Vec<Outcome>> {
    let mut outcomes = Vec::new();
    for raw in raw_ops {
        let op = match check_op(raw) {
            Ok(op) => op,
            Err(e) => {
                let name = raw.get("name").map_or_else(|| "?".to_owned(), Py::to_str);
                outcomes.push(Outcome::new("?", &name, "rejected", e.to_string()));
                continue;
            }
        };
        if dry_run {
            outcomes.push(Outcome::new(&op.op, &op.name, "would apply", op.reason));
            continue;
        }
        let full = format!("{source}: {}", op.reason);
        match apply_one(memory, &op, head(&full, 240), scope) {
            Ok(done) => outcomes.push(done),
            Err(e @ Error::Invalid(_)) => {
                outcomes.push(Outcome::new(&op.op, &op.name, "rejected", e.to_string()));
            }
            Err(e) => return Err(e),
        }
    }
    Ok(outcomes)
}

/// The meta key of a watermark: `name` for personal, `name:work` for work.
fn key(name: &str, scope: &str) -> String {
    if scope == PERSONAL {
        name.to_owned()
    } else {
        format!("{name}:{scope}")
    }
}

/// The episode id a pass starts after: `since`, else the saved id, else the old time
/// watermark, else the last 24 hours.
fn start_id(memory: &Memory, since: Option<&str>, scope: &str) -> Result<i64> {
    if let Some(since) = since.filter(|s| !s.is_empty()) {
        return memory.store.episode_id_before(since, &[scope]);
    }
    let saved = memory.store.get_meta(&key("distill_last_id", scope))?;
    if let Some(id) = saved
        .filter(|s| !s.is_empty() && s.bytes().all(|b| b.is_ascii_digit()))
        .and_then(|s| s.parse().ok())
    {
        return Ok(id);
    }
    let old = match memory
        .store
        .get_meta(&key("distill_since", scope))?
        .filter(|s| !s.is_empty())
    {
        Some(old) => old,
        None => utc(parse_ts(&(memory.store.now)())? - 86400.0),
    };
    memory.store.episode_id_before(&old, &[scope])
}

/// One pass over one scope.
pub fn distill(memory: &Memory, since: Option<&str>, dry_run: bool, scope: &str) -> Result<Pass> {
    let scope = scope::check(scope)?;
    let begin = start_id(memory, since, scope)?;
    let (episodes, last_id) = pick_episodes(memory, begin, scope)?;
    let watermark = key("distill_last_id", scope);
    let Some(first) = episodes.first() else {
        if !dry_run && last_id != begin {
            memory.store.set_meta(&watermark, &last_id.to_string())?;
        }
        return Ok(Pass {
            episodes: 0,
            outcomes: Vec::new(),
            model: String::new(),
        });
    };
    let client = memory.client()?;
    let prompt = format!(
        "Current profile:\n{}\n\nRecent exchanges:\n{}",
        memory.profile(scope)?,
        transcript(&episodes)
    );
    let reply = client.complete(SYSTEM, &prompt, 1200)?;
    let source = format!("distill:{}", first.ts);
    let outcomes = run(memory, &parse_reply(&reply)?, &source, dry_run, scope)?;
    if !dry_run {
        memory.store.set_meta(&watermark, &last_id.to_string())?;
    }
    Ok(Pass {
        episodes: episodes.len(),
        outcomes,
        model: client.name(),
    })
}

#[cfg(test)]
mod tests {
    use super::{parse_reply, similar, strip_fence};

    #[test]
    fn a_fence_is_tolerated_and_only_operations_is_accepted() {
        assert_eq!(strip_fence("```json\n{}\n```"), "{}");
        assert!(parse_reply("```\n{\"operations\": []}\n```")
            .unwrap()
            .is_empty());
        for bad in [
            "x",
            "{}",
            r#"{"operations":[],"a":1}"#,
            r#"{"operations":{}}"#,
        ] {
            assert!(parse_reply(bad).is_err(), "{bad}");
        }
        assert!(similar("a flat white please", "please a flat white"));
        assert!(!similar("tea", "coffee"));
    }
}
