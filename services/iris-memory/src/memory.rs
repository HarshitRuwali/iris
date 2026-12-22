//! The memory API (`memory.py`): what the command and the MCP server call.

use crate::models::Client;
use crate::scope::{self, WorkSignals, PERSONAL, SCOPES, WORK};
use crate::semantic::Semantic;
use crate::store::{
    chars, clean_fact_fields, head, parse_ts, utc, Edit, Episode, Fact, NewFact, Store,
};
use crate::{guard, Error, Result};
use iris_core::paths::Env;
use iris_core::text::{is_space, trim};
use iris_pyjson::py::Py;
use rusqlite::types::Value as Sql;
use std::collections::BTreeMap;

const PROFILE_CAP: usize = 1500;
pub const PROFILE_ORDER: [&str; 5] = ["preference", "user", "device", "project", "reference"];
const RRF_K: f64 = 60.0;
const RECENCY_HALF_LIFE_DAYS: f64 = 60.0;
const TRANSCRIPT_CHARS: usize = 12000;
const SUMMARY_SYSTEM: &str =
    "You write the daily log of a voice assistant. From the exchanges below write one short \
paragraph (at most 120 words) saying what the owner asked for and what was done. Facts \
only, nothing invented, no secrets, no mail or calendar contents. Plain text, no list.";

pub struct Memory {
    pub store: Store,
    pub semantic: Option<Semantic>,
    pub signals: WorkSignals,
    env: Env,
}

/// `skill`, `name` or `tool` of an action, for the writer's transcript.
fn action_name(action: &Py) -> String {
    match action {
        Py::Dict(_) => ["skill", "name", "tool"]
            .iter()
            .filter_map(|k| action.get(k))
            .find(|v| v.truthy())
            .map_or_else(|| "action".to_owned(), Py::to_str),
        other => other.to_str(),
    }
}

/// The names that say whether an episode comes from a mail or calendar skill.
pub fn is_private(e: &Episode) -> bool {
    let mut names = vec![e.origin.clone()];
    for action in &e.actions {
        match action {
            Py::Dict(_) => names.extend(
                ["skill", "name", "tool"]
                    .iter()
                    .map(|k| action.get(k).map_or_else(String::new, Py::to_str)),
            ),
            other => names.push(other.to_str()),
        }
    }
    guard::private_origin(&names)
}

/// One line per exchange, newest kept when the text is too long.
pub fn transcript(episodes: &[Episode]) -> String {
    let mut out: Vec<String> = Vec::new();
    let mut size = 0;
    for e in episodes.iter().rev() {
        let time: String = e.ts.chars().skip(11).take(5).collect();
        let mut line = format!(
            "[{time} {}] said: {} | reply: {}",
            e.origin,
            head(&e.said, 400),
            head(&e.reply, 400)
        );
        if !e.actions.is_empty() {
            let acts: Vec<String> = e.actions.iter().map(action_name).collect();
            line.push_str(" | did: ");
            line.push_str(&acts.join(", "));
        }
        size += chars(&line) + 1;
        if size > TRANSCRIPT_CHARS {
            break;
        }
        out.push(line);
    }
    out.reverse();
    out.join("\n")
}

/// Actions as JSON-able values with sensitive strings redacted.
fn clean_actions(actions: &[Py]) -> Vec<Py> {
    actions
        .iter()
        .map(|action| match action {
            Py::Dict(pairs) => Py::Dict(
                pairs
                    .iter()
                    .map(|(k, v)| (k.clone(), guard::redact(&v.to_str()).into()))
                    .collect(),
            ),
            other => guard::redact(&other.to_str()).into(),
        })
        .collect()
}

/// The scopes a reader may see: just `scope`.
fn only(scope: &str) -> Result<[&'static str; 1]> {
    Ok([scope::check(scope)?])
}

impl Memory {
    pub fn new(store: Store, semantic: Option<Semantic>, env: Env) -> Memory {
        Memory {
            store,
            semantic,
            signals: WorkSignals::new(env.clone()),
            env,
        }
    }

    pub fn client(&self) -> Result<Client> {
        Client::from_env(&self.env)
    }

    /// One line per active fact, preferences and standing facts first, at most 1500 bytes.
    pub fn profile(&self, scope: &str) -> Result<String> {
        let scopes = only(scope)?;
        let mut facts = self.store.list_facts(false, &scopes)?;
        let mut keyed = Vec::with_capacity(facts.len());
        for f in facts.drain(..) {
            let rank = PROFILE_ORDER
                .iter()
                .position(|k| *k == f.kind)
                .unwrap_or(PROFILE_ORDER.len());
            keyed.push((rank, -parse_ts(&f.updated)?, f.id, f));
        }
        keyed.sort_by(|a, b| a.0.cmp(&b.0).then(a.1.total_cmp(&b.1)).then(a.2.cmp(&b.2)));
        let label = if scope == WORK { "work " } else { "" };
        let header = format!(
            "Iris {label}memory profile ({} facts; recall(query) gives the detail)",
            keyed.len()
        );
        let lines: Vec<String> = keyed
            .iter()
            .map(|(_, _, _, f)| format!("- [{}] {}: {}", f.kind, f.name, f.description))
            .collect();
        let whole = std::iter::once(header.as_str())
            .chain(lines.iter().map(String::as_str))
            .collect::<Vec<_>>()
            .join("\n");
        if whole.len() <= PROFILE_CAP {
            return Ok(whole);
        }
        let mut kept = vec![header.clone()];
        let mut used = header.len();
        for (index, line) in lines.iter().enumerate() {
            let tail = format!("- ... {} more, use recall", lines.len() - index);
            if used + line.len() + tail.len() + 2 > PROFILE_CAP {
                kept.push(tail);
                break;
            }
            kept.push(line.clone());
            used += line.len() + 1;
        }
        Ok(kept.join("\n"))
    }

    /// The best `k` active facts: keyword and semantic ranks fused, newer first.
    pub fn recall(&self, query: &str, k: i64, scope: &str) -> Result<Vec<Fact>> {
        let k = k.max(1);
        let scopes = only(scope)?;
        let many = k.saturating_mul(3);
        let mut found: BTreeMap<i64, (f64, Fact)> = BTreeMap::new();
        let rank_value = |rank: usize| 1.0 / (RRF_K + rank as f64 + 1.0);
        for (rank, f) in self
            .store
            .search_facts(query, many, &scopes)?
            .into_iter()
            .enumerate()
        {
            found.insert(f.id, (rank_value(rank), f));
        }
        let hits = self
            .semantic
            .as_ref()
            .map_or_else(Vec::new, |s| s.search(query, many, scopes[0]));
        for (rank, id) in hits.into_iter().enumerate() {
            let fact = match found.get(&id) {
                Some((_, f)) => Some(f.clone()),
                None => self.store.get_fact(id)?,
            };
            let Some(fact) = fact.filter(|f| f.active && scopes.contains(&f.scope.as_str())) else {
                continue;
            };
            found.entry(id).or_insert((0.0, fact)).0 += rank_value(rank);
        }
        let now = parse_ts(&(self.store.now)())?;
        let mut ordered = Vec::with_capacity(found.len());
        for (value, mut fact) in found.into_values() {
            let age = ((now - parse_ts(&fact.updated)?) / 86400.0).max(0.0);
            fact.score = value * (0.7 + 0.3 * 0.5f64.powf(age / RECENCY_HALF_LIFE_DAYS));
            ordered.push(fact);
        }
        ordered.sort_by(|a, b| b.score.total_cmp(&a.score).then(b.id.cmp(&a.id)));
        ordered.truncate(usize::try_from(k).unwrap_or(usize::MAX));
        Ok(ordered)
    }

    pub fn scope_of(&self, requested: &str, texts: &[&str]) -> Result<&'static str> {
        self.signals.resolve(requested, texts)
    }

    fn send(&self, fact: &Fact) {
        if let Some(s) = &self.semantic {
            s.upsert(fact);
        }
    }

    fn unsend(&self, fact: &Fact) {
        if let Some(s) = &self.semantic {
            s.delete(fact.id, &fact.scope);
        }
    }

    /// Save a fact; an active fact of the same name is superseded unless nothing changed.
    pub fn remember(&self, new: NewFact<'_>) -> Result<Fact> {
        let NewFact {
            kind,
            name,
            description,
            body,
            source,
            scope,
        } = new;
        guard::assert_clean(&[name, description, body])?;
        let scope = self.scope_of(scope, &[name, description, body])?;
        let (name, description, body) = clean_fact_fields(name, description, body)?;
        let new = NewFact {
            kind,
            name: &name,
            description: &description,
            body: &body,
            source,
            scope,
        };
        let fact = match self.store.active_by_name(&name, scope)? {
            None => self.store.add_fact(new)?,
            Some(current)
                if current.description == description
                    && current.body == body
                    && current.kind == kind =>
            {
                return Ok(current)
            }
            Some(current) => {
                let fact = self.store.supersede_fact(current.id, new)?;
                self.unsend(&current);
                fact
            }
        };
        self.send(&fact);
        Ok(fact)
    }

    /// A correction: the new fact replaces `old_id`, which stays as inactive history.
    pub fn supersede(&self, old_id: i64, new: NewFact<'_>) -> Result<Fact> {
        let NewFact {
            name,
            description,
            body,
            ..
        } = new;
        guard::assert_clean(&[name, description, body])?;
        let old = self
            .store
            .get_fact(old_id)?
            .ok_or_else(|| Error::Invalid(format!("no active fact with id {old_id}")))?;
        let scope = self.scope_of(&old.scope, &[name, description, body])?;
        let fact = self
            .store
            .supersede_fact(old_id, NewFact { scope, ..new })?;
        self.unsend(&old);
        self.send(&fact);
        Ok(fact)
    }

    /// Refine a fact in place; wording with a work signal moves it into `work`.
    pub fn update(
        &self,
        id: i64,
        kind: &str,
        description: &str,
        body: &str,
        source: &str,
    ) -> Result<Fact> {
        let values = [kind, description, body, source];
        guard::assert_clean(&values)?;
        let old = self.store.get_fact(id)?;
        let scope = match &old {
            Some(o) if o.scope == PERSONAL => Some(self.scope_of(PERSONAL, &values)?),
            _ => None,
        };
        let fact = self.store.update_fact(
            id,
            &Edit {
                kind: Some(kind),
                description: Some(description),
                body: Some(body),
                source: Some(source),
                scope,
            },
        )?;
        if let Some(old) = old.filter(|o| o.scope != fact.scope) {
            self.unsend(&old);
        }
        self.send(&fact);
        Ok(fact)
    }

    pub fn forget(&self, id: i64) -> Result<bool> {
        let old = self.store.get_fact(id)?;
        let deleted = self.store.delete_fact(id)?;
        if let Some(old) = old.filter(|_| deleted) {
            self.unsend(&old);
        }
        Ok(deleted)
    }

    /// Push every active fact to the semantic service.
    pub fn sync(&self) -> Result<(usize, usize)> {
        let (mut pushed, mut skipped) = (0, 0);
        for fact in self.store.list_facts(false, &SCOPES)? {
            if self.semantic.as_ref().is_some_and(|s| s.upsert(&fact)) {
                pushed += 1;
            } else {
                skipped += 1;
            }
        }
        Ok((pushed, skipped))
    }

    /// Record one exchange; sensitive text becomes a marker.
    pub fn log_episode(
        &self,
        origin: &str,
        said: &str,
        reply: &str,
        actions: &[Py],
        work: bool,
    ) -> Result<i64> {
        if trim(origin).is_empty() {
            return Err(Error::Invalid("origin is empty".into()));
        }
        let actions = clean_actions(actions);
        let listed = Py::List(actions.clone()).dumps(None);
        let requested = if work { WORK } else { PERSONAL };
        let scope = self.scope_of(requested, &[origin, said, reply, &listed])?;
        self.store.add_episode(
            origin.trim_matches(is_space),
            &guard::redact(said),
            &guard::redact(reply),
            actions,
            scope,
        )
    }

    pub fn recent(&self, n: i64, scope: &str) -> Result<Vec<Episode>> {
        self.store.recent_episodes(n, &only(scope)?)
    }

    pub fn search_episodes(
        &self,
        query: &str,
        since: Sql,
        k: i64,
        scope: &str,
    ) -> Result<Vec<Episode>> {
        self.store.search_episodes(query, since, k, &only(scope)?)
    }

    /// Summarise one local calendar day of one scope and keep it; `None` when it had nothing.
    pub fn summarise(
        &self,
        (year, month, day): (i32, u32, u32),
        force: bool,
        scope: &str,
    ) -> Result<Option<String>> {
        let key = format!("{year:04}-{month:02}-{day:02}");
        let scope = scope::check(scope)?;
        if !force {
            if let Some(done) = self
                .store
                .get_summary(&key, scope)?
                .filter(|s| !s.is_empty())
            {
                return Ok(Some(done));
            }
        }
        let midnight = |y, m, d| utc(iris_host::clock::mktime(y, m, d, 0, 0, 0));
        let next = iris_host::clock::civil_from_days(
            iris_host::clock::days_from_civil(year, month, day) + 1,
        );
        let start = midnight(year, month, day);
        let end = midnight(next.0, next.1, next.2);
        let mut episodes = self.store.episodes_between(&start, &end, &[scope])?;
        episodes.retain(|e| !is_private(e));
        if episodes.is_empty() {
            return Ok(None);
        }
        let label = if scope == WORK { "work " } else { "" };
        let system = SUMMARY_SYSTEM.replace("daily log", &format!("daily {label}log"));
        let client = self.client()?;
        let text = guard::redact(&client.complete(&system, &transcript(&episodes), 400)?);
        self.store
            .put_summary(&key, &text, episodes.len(), &client.name(), scope)?;
        Ok(Some(text))
    }
}

/// The facts and summaries of one scope as Markdown (`exporter.py`).
pub fn export_markdown(memory: &Memory, include_inactive: bool, scope: &str) -> Result<String> {
    let scopes = only(scope)?;
    let facts = memory.store.list_facts(include_inactive, &scopes)?;
    let title = if scope == WORK {
        "# Iris work memory"
    } else {
        "# Iris memory"
    };
    let mut out = vec![title.to_owned(), String::new()];
    for kind in PROFILE_ORDER {
        let group: Vec<&Fact> = facts.iter().filter(|f| f.kind == kind).collect();
        if group.is_empty() {
            continue;
        }
        out.extend([format!("## {kind}"), String::new()]);
        for f in group {
            let state = match f.superseded_by {
                _ if f.active => String::new(),
                Some(by) => format!(" (superseded by {by})"),
                None => " (superseded by None)".to_owned(),
            };
            let source = if f.source.is_empty() {
                "unknown"
            } else {
                &f.source
            };
            out.extend([
                format!("### {}{state}", f.name),
                String::new(),
                format!("_{}_", f.description),
                String::new(),
                f.body.clone(),
                String::new(),
                format!("id {}, source {source}, updated {}", f.id, f.updated),
                String::new(),
            ]);
        }
    }
    let summaries = memory.store.list_summaries(&scopes)?;
    if !summaries.is_empty() {
        out.extend(["## Daily summaries".to_owned(), String::new()]);
        for (date, text) in summaries {
            out.extend([format!("### {date}"), String::new(), text, String::new()]);
        }
    }
    let joined = out.join("\n");
    Ok(format!("{}\n", joined.trim_end_matches(is_space)))
}
