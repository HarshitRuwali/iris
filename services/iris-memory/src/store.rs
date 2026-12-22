//! The SQLite layer (`store.py`): the same schema, pragmas, migration and file modes, so
//! either program can open the other's file.

use crate::scope;
use crate::{os_error, Error, Result};
use iris_core::text::is_space;
use iris_pyjson::py::{loads, Py};
use rusqlite::types::Value as Sql;
use rusqlite::{params_from_iter, Connection, ErrorCode, Row};
use std::fs::{DirBuilder, OpenOptions, Permissions};
use std::os::unix::fs::{DirBuilderExt, OpenOptionsExt, PermissionsExt};
use std::path::{Path, PathBuf};
use std::time::Duration;

pub const TYPES: [&str; 5] = ["user", "preference", "project", "device", "reference"];
pub const DEFAULT_DB: &str = "~/.local/share/iris/memory/memory.db";
pub const MAX_NAME: usize = 80;
pub const MAX_DESCRIPTION: usize = 200;
pub const MAX_BODY: usize = 4000;

const SCHEMA: &str = include_str!("schema.sql");

const STOPWORDS: [&str; 46] = [
    "the", "and", "for", "are", "but", "not", "you", "your", "was", "were", "this", "that", "with",
    "from", "have", "has", "had", "what", "when", "where", "which", "who", "how", "why", "can",
    "could", "would", "should", "will", "shall", "about", "into", "over", "then", "than", "there",
    "their", "them", "they", "its", "his", "her", "him", "she", "our", "out",
];
const MORE_STOPWORDS: [&str; 3] = ["any", "all", "one"];

/// What a fact to be written says.
#[derive(Debug, Clone, Copy)]
pub struct NewFact<'a> {
    pub kind: &'a str,
    pub name: &'a str,
    pub description: &'a str,
    pub body: &'a str,
    pub source: &'a str,
    pub scope: &'a str,
}

#[derive(Debug, Clone)]
pub struct Fact {
    pub id: i64,
    pub kind: String,
    pub name: String,
    pub description: String,
    pub body: String,
    pub source: String,
    pub updated: String,
    pub superseded_by: Option<i64>,
    pub active: bool,
    pub scope: String,
    pub score: f64,
}

#[derive(Debug, Clone)]
pub struct Episode {
    pub id: i64,
    pub ts: String,
    pub origin: String,
    pub said: String,
    pub reply: String,
    pub actions: Vec<Py>,
}

/// Now as `YYYY-MM-DDTHH:MM:SSZ`.
pub fn utc_now() -> String {
    utc(iris_host::clock::system_now())
}

pub fn utc(epoch: f64) -> String {
    let secs = epoch.floor() as i64;
    let (year, month, day) = iris_core::date::civil_from_days(secs.div_euclid(86400));
    let at = secs.rem_euclid(86400);
    format!(
        "{year:04}-{month:02}-{day:02}T{:02}:{:02}:{:02}Z",
        at / 3600,
        at / 60 % 60,
        at % 60
    )
}

/// Epoch seconds of an ISO time; one without a zone (or a bare date) is UTC.
pub fn parse_ts(text: &str) -> Result<f64> {
    let value = text.trim_matches(is_space).replace('Z', "+00:00");
    let zoned = value.get(10..).is_some_and(|t| t.contains(['+', '-']));
    let value = if zoned {
        value
    } else if value.len() <= 10 {
        format!("{value}T00:00+00:00")
    } else {
        format!("{value}+00:00")
    };
    iris_host::isodate::timestamp(&value)
        .ok_or_else(|| Error::Other(format!("Invalid isoformat string: '{text}'")))
}

/// Lower case words joined by dashes.
pub fn slug(name: &str) -> Result<String> {
    let lower = name.to_lowercase();
    let words: Vec<&str> = lower
        .split(|c: char| !(c.is_ascii_lowercase() || c.is_ascii_digit()))
        .filter(|w| !w.is_empty())
        .collect();
    let text = words.join("-");
    if text.is_empty() {
        return Err(Error::Invalid("name is empty".into()));
    }
    Ok(text[..text.len().min(MAX_NAME)]
        .trim_matches('-')
        .to_owned())
}

pub fn one_line(text: &str) -> String {
    text.split(is_space)
        .filter(|w| !w.is_empty())
        .collect::<Vec<_>>()
        .join(" ")
}

pub fn chars(text: &str) -> usize {
    text.chars().count()
}

/// The first `n` characters of `text`.
pub fn head(text: &str, n: usize) -> &str {
    text.char_indices()
        .nth(n)
        .map_or(text, |(at, _)| &text[..at])
}

pub fn check_type(kind: &str) -> Result<()> {
    if TYPES.contains(&kind) {
        return Ok(());
    }
    Err(Error::Invalid(format!(
        "type must be one of {}",
        TYPES.join(", ")
    )))
}

/// Validated and normalised name, description and body.
pub fn clean_fact_fields(
    name: &str,
    description: &str,
    body: &str,
) -> Result<(String, String, String)> {
    let name = slug(name)?;
    let description = one_line(description);
    let body = body.trim_matches(is_space).to_owned();
    let fail = |m: String| Err(Error::Invalid(m));
    if description.is_empty() {
        return fail("description is empty".into());
    }
    if chars(&description) > MAX_DESCRIPTION {
        return fail(format!(
            "description is longer than {MAX_DESCRIPTION} characters"
        ));
    }
    if body.is_empty() {
        return fail("body is empty".into());
    }
    if chars(&body) > MAX_BODY {
        return fail(format!("body is longer than {MAX_BODY} characters"));
    }
    Ok((name, description, body))
}

/// The words of `text` of two or more letters or digits. Unlike Python's `[^\W_]{2,}`, a vowel
/// sign does not end a word: that would cut Hindi into fragments (see the README).
pub fn words(text: &str) -> impl Iterator<Item = &str> {
    text.split(|c: char| !(c.is_alphabetic() || c.is_numeric()))
        .filter(|w| chars(w) >= 2)
}

/// An OR query over the content words of `text`, or `None` when there are none.
pub fn fts_query(text: &str) -> Option<String> {
    let lower = text.to_lowercase();
    let mut found: Vec<&str> = Vec::new();
    for word in words(&lower) {
        let stop = STOPWORDS.contains(&word) || MORE_STOPWORDS.contains(&word);
        if !stop && !found.contains(&word) {
            found.push(word);
        }
        if found.len() >= 12 {
            break;
        }
    }
    let quoted: Vec<String> = found.iter().map(|w| format!("\"{w}\"")).collect();
    (!quoted.is_empty()).then(|| quoted.join(" OR "))
}

fn fact(row: &Row) -> rusqlite::Result<Fact> {
    Ok(Fact {
        id: row.get("id")?,
        kind: row.get("type")?,
        name: row.get("name")?,
        description: row.get("description")?,
        body: row.get("body")?,
        source: row.get("source")?,
        updated: row.get("updated")?,
        superseded_by: row.get("superseded_by")?,
        active: row.get::<_, i64>("active")? != 0,
        scope: row.get("scope")?,
        score: 0.0,
    })
}

fn episode(row: &Row) -> rusqlite::Result<Episode> {
    let actions: String = row.get("actions")?;
    Ok(Episode {
        id: row.get("id")?,
        ts: row.get("ts")?,
        origin: row.get("origin")?,
        said: row.get("said")?,
        reply: row.get("reply")?,
        actions: match loads(&actions) {
            Some(Py::List(a)) => a,
            _ => Vec::new(),
        },
    })
}

fn text(value: &str) -> Sql {
    Sql::Text(value.to_owned())
}

/// The `IN` list and its values for the given scopes.
// `CROSS JOIN` makes the full-text match the outer table, the order the Python's SQLite picks.
// Left to choose, the bundled SQLite walks the other table and matches once for every row.
fn facts_search_sql(marks: &str) -> String {
    format!(
        "SELECT facts.* FROM facts_fts CROSS JOIN facts ON facts.id = facts_fts.rowid \
WHERE facts_fts MATCH ? AND facts.active = 1 AND facts.scope IN ({marks}) \
ORDER BY bm25(facts_fts, 4.0, 2.0, 1.0) LIMIT ?"
    )
}

fn episodes_search_sql(marks: &str) -> String {
    format!(
        "SELECT episodes.* FROM episodes_fts CROSS JOIN episodes ON episodes.id = episodes_fts.rowid \
WHERE episodes_fts MATCH ? AND episodes.ts >= ? AND episodes.scope IN ({marks}) \
ORDER BY bm25(episodes_fts) LIMIT ?"
    )
}

fn marks(scopes: &[&str]) -> (String, Vec<Sql>) {
    let marks = vec!["?"; scopes.len()].join(",");
    (marks, scopes.iter().map(|s| text(s)).collect())
}

fn mode(path: &Path, bits: u32) -> Result<()> {
    std::fs::set_permissions(path, Permissions::from_mode(bits)).map_err(|e| os_error(&e, path))
}

/// Create the directory 0700 and the file 0600 before SQLite sees them.
fn prepare_path(path: &Path, default_dir: Option<&Path>) -> Result<()> {
    let parent = match path.parent() {
        Some(p) if !p.as_os_str().is_empty() => p,
        _ => Path::new("."),
    };
    let existed = parent.exists();
    if !existed {
        if let Some(above) = parent.parent().filter(|p| !p.as_os_str().is_empty()) {
            std::fs::create_dir_all(above).map_err(|e| os_error(&e, above))?;
        }
        match DirBuilder::new().mode(0o700).create(parent) {
            Err(e) if !parent.is_dir() => return Err(os_error(&e, parent)),
            _ => {}
        }
    }
    if !existed || default_dir == Some(parent) {
        mode(parent, 0o700)?;
    }
    OpenOptions::new()
        .append(true)
        .create(true)
        .mode(0o600)
        .open(path)
        .map_err(|e| os_error(&e, path))?;
    mode(path, 0o600)
}

pub struct Store {
    pub path: PathBuf,
    db: Connection,
    /// The clock, fixed by a test.
    pub now: fn() -> String,
}

impl Store {
    pub fn open(path: &Path, default_dir: Option<&Path>) -> Result<Store> {
        prepare_path(path, default_dir)?;
        let db = Connection::open(path)?;
        db.busy_timeout(Duration::from_secs(5))?;
        db.execute_batch(
            "PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL; PRAGMA foreign_keys=ON;",
        )?;
        let store = Store {
            path: path.to_owned(),
            db,
            now: utc_now,
        };
        store.migrate_before()?;
        store.db.execute_batch(SCHEMA)?;
        store.migrate_after()?;
        store.tighten()?;
        Ok(store)
    }

    fn columns(&self, table: &str) -> Result<Vec<String>> {
        let mut statement = self.db.prepare(&format!("PRAGMA table_info({table})"))?;
        let names = statement.query_map([], |r| r.get::<_, String>("name"))?;
        Ok(names.collect::<rusqlite::Result<_>>()?)
    }

    /// The table exists (a database from before scopes) and has no scope column.
    fn lacks_scope(&self, table: &str) -> Result<bool> {
        let columns = self.columns(table)?;
        Ok(!columns.is_empty() && !columns.iter().any(|c| c == "scope"))
    }

    /// Run `work` in one immediate transaction, all or nothing.
    fn tx<T>(&self, work: impl FnOnce() -> Result<T>) -> Result<T> {
        self.db.execute_batch("BEGIN IMMEDIATE")?;
        let done = work();
        match done {
            Ok(value) => {
                self.db.execute_batch("COMMIT")?;
                self.tighten()?;
                Ok(value)
            }
            Err(e) => {
                self.db.execute_batch("ROLLBACK")?;
                Err(e)
            }
        }
    }

    fn migrate_before(&self) -> Result<()> {
        let add = |table| {
            format!(
                "ALTER TABLE {table} ADD COLUMN scope TEXT NOT NULL DEFAULT 'personal' \
CHECK (scope IN ('personal','work'))"
            )
        };
        let mut steps = Vec::new();
        if self.lacks_scope("facts")? {
            steps.push(add("facts"));
            steps.push("DROP INDEX IF EXISTS facts_active_name".to_owned());
        }
        if self.lacks_scope("episodes")? {
            steps.push(add("episodes"));
        }
        if self.lacks_scope("daily_summaries")? {
            steps.push("ALTER TABLE daily_summaries RENAME TO daily_summaries_old".to_owned());
        }
        if steps.is_empty() {
            return Ok(());
        }
        self.tx(|| Ok(self.db.execute_batch(&steps.join(";"))?))
    }

    fn migrate_after(&self) -> Result<()> {
        if self.columns("daily_summaries_old")?.is_empty() {
            return Ok(());
        }
        self.tx(|| {
            Ok(self.db.execute_batch(
                "INSERT OR IGNORE INTO daily_summaries(date,summary,created,episodes,model) \
SELECT date,summary,created,episodes,model FROM daily_summaries_old; \
DROP TABLE daily_summaries_old",
            )?)
        })
    }

    /// The WAL and shared-memory files hold the same data: 0600 as well.
    fn tighten(&self) -> Result<()> {
        for suffix in ["-wal", "-shm"] {
            let mut side = self.path.clone().into_os_string();
            side.push(suffix);
            let side = PathBuf::from(side);
            if side.exists() {
                mode(&side, 0o600)?;
            }
        }
        Ok(())
    }

    fn query<T>(
        &self,
        sql: &str,
        args: &[Sql],
        read: fn(&Row) -> rusqlite::Result<T>,
    ) -> Result<Vec<T>> {
        let mut statement = self.db.prepare(sql)?;
        let rows = statement.query_map(params_from_iter(args), read)?;
        Ok(rows.collect::<rusqlite::Result<_>>()?)
    }

    fn run(&self, sql: &str, args: &[Sql]) -> rusqlite::Result<usize> {
        self.db.execute(sql, params_from_iter(args))
    }

    // facts

    pub fn add_fact(&self, new: NewFact<'_>) -> Result<Fact> {
        let NewFact {
            kind,
            name,
            description,
            body,
            source,
            scope,
        } = new;
        check_type(kind)?;
        let (name, description, body) = clean_fact_fields(name, description, body)?;
        let scope = scope::check(scope)?;
        let new = NewFact {
            kind,
            name: &name,
            description: &description,
            body: &body,
            source,
            scope,
        };
        self.tx(|| self.insert(new))
    }

    fn insert(&self, new: NewFact<'_>) -> Result<Fact> {
        let NewFact {
            kind,
            name,
            description,
            body,
            source,
            scope,
        } = new;
        let stamp = (self.now)();
        let source = one_line(source);
        let args = [
            kind,
            scope,
            name,
            description,
            body,
            head(&source, 240),
            &stamp,
            &stamp,
        ]
        .map(text);
        self.run(
            "INSERT INTO facts(type,scope,name,description,body,source,created,updated) \
VALUES (?,?,?,?,?,?,?,?)",
            &args,
        )
        .map_err(|e| taken(e, name, scope))?;
        let id = self.db.last_insert_rowid();
        self.get_fact(id)?
            .ok_or_else(|| Error::Database("the new fact is gone".into()))
    }

    pub fn get_fact(&self, id: i64) -> Result<Option<Fact>> {
        let rows = self.query("SELECT * FROM facts WHERE id=?", &[Sql::Integer(id)], fact)?;
        Ok(rows.into_iter().next())
    }

    pub fn active_by_name(&self, name: &str, scope: &str) -> Result<Option<Fact>> {
        let args = [text(&slug(name)?), text(scope::check(scope)?)];
        let rows = self.query(
            "SELECT * FROM facts WHERE name=? AND scope=? AND active=1",
            &args,
            fact,
        )?;
        Ok(rows.into_iter().next())
    }

    pub fn list_facts(&self, include_inactive: bool, scopes: &[&str]) -> Result<Vec<Fact>> {
        let (marks, args) = marks(scopes);
        let active = if include_inactive {
            ""
        } else {
            " AND active=1"
        };
        self.query(
            &format!("SELECT * FROM facts WHERE scope IN ({marks}){active} ORDER BY id"),
            &args,
            fact,
        )
    }

    fn active_fact(&self, id: i64) -> Result<Fact> {
        self.get_fact(id)?
            .filter(|f| f.active)
            .ok_or_else(|| Error::Invalid(format!("no active fact with id {id}")))
    }

    /// Edit type, description, body, source or scope of an active fact in place.
    pub fn update_fact(&self, id: i64, edit: &Edit) -> Result<Fact> {
        let current = self.active_fact(id)?;
        let kind = edit.kind.unwrap_or(&current.kind);
        check_type(kind)?;
        let (_, description, body) = clean_fact_fields(
            &current.name,
            edit.description.unwrap_or(&current.description),
            edit.body.unwrap_or(&current.body),
        )?;
        let source = one_line(edit.source.unwrap_or(&current.source));
        let scope = scope::check(edit.scope.unwrap_or(&current.scope))?;
        self.tx(|| {
            let mut args: Vec<Sql> = [
                kind,
                scope,
                &description,
                &body,
                head(&source, 240),
                &(self.now)(),
            ]
            .map(text)
            .to_vec();
            args.push(Sql::Integer(current.id));
            self.run(
                "UPDATE facts SET type=?, scope=?, description=?, body=?, source=?, updated=? \
WHERE id=?",
                &args,
            )
            .map_err(|e| taken(e, &current.name, scope))?;
            Ok(())
        })?;
        self.active_fact(current.id)
    }

    /// Replace an active fact by a new one; the old one stays as history, inactive.
    pub fn supersede_fact(&self, old_id: i64, new: NewFact<'_>) -> Result<Fact> {
        let NewFact {
            kind,
            name,
            description,
            body,
            source,
            scope,
        } = new;
        let old = self.active_fact(old_id)?;
        check_type(kind)?;
        let (name, description, body) = clean_fact_fields(name, description, body)?;
        let scope = scope::check(scope)?;
        self.tx(|| {
            self.run(
                "UPDATE facts SET active=0, updated=? WHERE id=?",
                &[text(&(self.now)()), Sql::Integer(old.id)],
            )?;
            let new = self.insert(NewFact {
                kind,
                name: &name,
                description: &description,
                body: &body,
                source,
                scope,
            })?;
            self.run(
                "UPDATE facts SET superseded_by=? WHERE id=?",
                &[Sql::Integer(new.id), Sql::Integer(old.id)],
            )?;
            Ok(new)
        })
    }

    pub fn delete_fact(&self, id: i64) -> Result<bool> {
        self.tx(|| Ok(self.run("DELETE FROM facts WHERE id=?", &[Sql::Integer(id)])? > 0))
    }

    pub fn search_facts(&self, query: &str, limit: i64, scopes: &[&str]) -> Result<Vec<Fact>> {
        let Some(query) = fts_query(query) else {
            return Ok(Vec::new());
        };
        let (marks, wanted) = marks(scopes);
        let mut args = vec![text(&query)];
        args.extend(wanted);
        args.push(Sql::Integer(limit));
        self.query(&facts_search_sql(&marks), &args, fact)
    }

    // episodes

    pub fn add_episode(
        &self,
        origin: &str,
        said: &str,
        reply: &str,
        actions: Vec<Py>,
        scope: &str,
    ) -> Result<i64> {
        let actions = Py::List(actions).dumps(None);
        let scope = scope::check(scope)?;
        self.tx(|| {
            let args = [&(self.now)(), scope, origin, said, reply, &actions].map(text);
            self.run(
                "INSERT INTO episodes(ts,scope,origin,said,reply,actions) VALUES (?,?,?,?,?,?)",
                &args,
            )?;
            Ok(self.db.last_insert_rowid())
        })
    }

    pub fn recent_episodes(&self, n: i64, scopes: &[&str]) -> Result<Vec<Episode>> {
        let (marks, mut args) = marks(scopes);
        args.push(Sql::Integer(n));
        let mut rows = self.query(
            &format!("SELECT * FROM episodes WHERE scope IN ({marks}) ORDER BY id DESC LIMIT ?"),
            &args,
            episode,
        )?;
        rows.reverse();
        Ok(rows)
    }

    /// Episodes of the scopes with `start <= ts < end`, oldest first.
    pub fn episodes_between(
        &self,
        start: &str,
        end: &str,
        scopes: &[&str],
    ) -> Result<Vec<Episode>> {
        let (marks, wanted) = marks(scopes);
        let mut args = vec![text(start), text(end)];
        args.extend(wanted);
        self.query(
            &format!(
                "SELECT * FROM episodes WHERE ts>=? AND ts<? AND scope IN ({marks}) ORDER BY id"
            ),
            &args,
            episode,
        )
    }

    pub fn episodes_after(
        &self,
        last_id: i64,
        limit: i64,
        scopes: &[&str],
    ) -> Result<Vec<Episode>> {
        let (marks, wanted) = marks(scopes);
        let mut args = vec![Sql::Integer(last_id)];
        args.extend(wanted);
        args.push(Sql::Integer(limit));
        self.query(
            &format!(
                "SELECT * FROM episodes WHERE id>? AND scope IN ({marks}) ORDER BY id LIMIT ?"
            ),
            &args,
            episode,
        )
    }

    /// The id just before the first episode with `ts >= since`, else the newest id.
    pub fn episode_id_before(&self, since: &str, scopes: &[&str]) -> Result<i64> {
        let (marks, wanted) = marks(scopes);
        let number = |row: &Row| row.get::<_, Option<i64>>(0);
        let mut args = vec![text(since)];
        args.extend(wanted.clone());
        let first = self.query(
            &format!("SELECT MIN(id) FROM episodes WHERE ts>=? AND scope IN ({marks})"),
            &args,
            number,
        )?;
        if let Some(Some(first)) = first.first() {
            return Ok(first - 1);
        }
        let newest = self.query(
            &format!("SELECT MAX(id) FROM episodes WHERE scope IN ({marks})"),
            &wanted,
            number,
        )?;
        Ok(newest.first().copied().flatten().unwrap_or(0))
    }

    /// `since` is bound as given: a text, or whatever an MCP client sent.
    pub fn search_episodes(
        &self,
        query: &str,
        since: Sql,
        limit: i64,
        scopes: &[&str],
    ) -> Result<Vec<Episode>> {
        let Some(query) = fts_query(query) else {
            return Ok(Vec::new());
        };
        let (marks, wanted) = marks(scopes);
        let mut args = vec![text(&query), since];
        args.extend(wanted);
        args.push(Sql::Integer(limit));
        self.query(&episodes_search_sql(&marks), &args, episode)
    }

    // summaries and meta

    pub fn put_summary(
        &self,
        date: &str,
        summary: &str,
        episodes: usize,
        model: &str,
        scope: &str,
    ) -> Result<()> {
        let scope = scope::check(scope)?;
        self.tx(|| {
            let args = [
                text(date),
                text(scope),
                text(summary),
                text(&(self.now)()),
                Sql::Integer(episodes as i64),
                text(model),
            ];
            self.run(
                "INSERT OR REPLACE INTO daily_summaries(date,scope,summary,created,episodes,model) \
VALUES (?,?,?,?,?,?)",
                &args,
            )?;
            Ok(())
        })
    }

    pub fn get_summary(&self, date: &str, scope: &str) -> Result<Option<String>> {
        let args = [text(date), text(scope::check(scope)?)];
        let rows = self.query(
            "SELECT summary FROM daily_summaries WHERE date=? AND scope=?",
            &args,
            |r| r.get(0),
        )?;
        Ok(rows.into_iter().next())
    }

    pub fn list_summaries(&self, scopes: &[&str]) -> Result<Vec<(String, String)>> {
        let (marks, args) = marks(scopes);
        self.query(
            &format!(
                "SELECT date, summary FROM daily_summaries WHERE scope IN ({marks}) \
ORDER BY date, scope"
            ),
            &args,
            |r| Ok((r.get(0)?, r.get(1)?)),
        )
    }

    pub fn get_meta(&self, key: &str) -> Result<Option<String>> {
        let rows = self.query("SELECT value FROM meta WHERE key=?", &[text(key)], |r| {
            r.get(0)
        })?;
        Ok(rows.into_iter().next())
    }

    pub fn set_meta(&self, key: &str, value: &str) -> Result<()> {
        self.tx(|| {
            self.run(
                "INSERT OR REPLACE INTO meta(key,value) VALUES (?,?)",
                &[text(key), text(value)],
            )?;
            Ok(())
        })
    }
}

/// The unique index on active names, said as the Python store says it.
fn taken(e: rusqlite::Error, name: &str, scope: &str) -> Error {
    if e.sqlite_error_code() == Some(ErrorCode::ConstraintViolation) {
        return Error::Invalid(format!(
            "an active fact named '{name}' already exists in the {scope} scope"
        ));
    }
    e.into()
}

/// The fields `update_fact` may change.
#[derive(Default)]
pub struct Edit<'a> {
    pub kind: Option<&'a str>,
    pub description: Option<&'a str>,
    pub body: Option<&'a str>,
    pub source: Option<&'a str>,
    pub scope: Option<&'a str>,
}

#[cfg(test)]
mod tests {
    use super::{episodes_search_sql, facts_search_sql, fts_query, parse_ts, slug, utc};
    use rusqlite::Connection;

    #[test]
    fn a_search_starts_from_the_full_text_match() {
        let db = Connection::open_in_memory().unwrap();
        db.execute_batch(super::SCHEMA).unwrap();
        for (sql, first) in [
            (facts_search_sql("?"), "SCAN facts_fts"),
            (episodes_search_sql("?"), "SCAN episodes_fts"),
        ] {
            let mut plan = db.prepare(&format!("EXPLAIN QUERY PLAN {sql}")).unwrap();
            let unbound = vec![rusqlite::types::Null; plan.parameter_count()];
            let step: String = plan
                .query_row(rusqlite::params_from_iter(unbound), |row| row.get(3))
                .unwrap();
            assert!(step.starts_with(first), "{step}");
        }
    }

    #[test]
    fn names_queries_and_times_as_python_makes_them() {
        assert_eq!(slug("  Lamp  Look! ").unwrap(), "lamp-look");
        assert!(slug("!!").is_err());
        assert_eq!(slug(&"ab ".repeat(40)).unwrap().len(), 80);
        assert_eq!(
            fts_query("What is the lamp_colour, the lamp?").as_deref(),
            Some("\"is\" OR \"lamp\" OR \"colour\"")
        );
        assert_eq!(fts_query("a the"), None);
        assert_eq!(utc(0.0), "1970-01-01T00:00:00Z");
        assert_eq!(parse_ts("1970-01-02").unwrap(), 86400.0);
        assert_eq!(parse_ts("1970-01-01T00:01:00Z").unwrap(), 60.0);
        assert_eq!(parse_ts("1970-01-01T05:30:00+05:30").unwrap(), 0.0);
    }
}
