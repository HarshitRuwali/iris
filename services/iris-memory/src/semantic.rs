//! Optional semantic search through the open-memory service (`semantic.py`).

use crate::net::request_json;
use crate::scope::{self, WORK};
use crate::store::Fact;
use crate::{guard, warn};
use iris_pyjson::py::{dict, Py};
use std::cell::Cell;
use std::time::{Duration, Instant};

const AGENT_ID: &str = "iris";
const RETRY_AFTER: Duration = Duration::from_secs(300);
const TIMEOUT: Duration = Duration::from_secs(2);

fn project_of(scope: &str) -> &'static str {
    if scope == WORK {
        "iris-work"
    } else {
        "iris"
    }
}

fn fact_path(id: i64, scope: &str) -> String {
    format!("{}/facts/{id}.md", project_of(scope))
}

fn chunk_text(fact: &Fact) -> String {
    format!("{}: {}\n{}", fact.name, fact.description, fact.body)
}

/// A fact may leave the machine when its source is not mail or calendar and it is clean.
fn sendable(fact: &Fact) -> bool {
    let origin = fact.source.split(':').next().unwrap_or_default();
    !guard::private_origin(&[origin.to_owned()]) && guard::check(&chunk_text(fact)).is_none()
}

/// The fact id of a hit's path when it is in `project`.
fn hit_id(path: &str, project: &str) -> Option<i64> {
    path.strip_prefix(project)?
        .strip_prefix("/facts/")?
        .strip_suffix(".md")
        .filter(|n| !n.is_empty() && n.bytes().all(|b| b.is_ascii_digit()))?
        .parse()
        .ok()
}

/// Every failure degrades to "no result"; after one, no call for five minutes.
pub struct Semantic {
    url: String,
    down_until: Cell<Option<Instant>>,
    warned: Cell<bool>,
}

impl Semantic {
    /// `None` when the URL is empty: semantic search is off.
    pub fn new(url: &str) -> Option<Semantic> {
        let url = url.trim_end_matches('/').to_owned();
        (!url.is_empty()).then(|| Semantic {
            url,
            down_until: Cell::new(None),
            warned: Cell::new(false),
        })
    }

    fn call(&self, method: &str, path: &str, payload: &Py) -> Option<Py> {
        if self.down_until.get().is_some_and(|t| Instant::now() < t) {
            return None;
        }
        let url = format!("{}{path}", self.url);
        match request_json(method, &url, Some(payload), &[], TIMEOUT) {
            Ok(reply) => {
                self.warned.set(false);
                (reply != Py::Null).then_some(reply)
            }
            Err(e) => {
                self.down_until.set(Some(Instant::now() + RETRY_AFTER));
                if !self.warned.replace(true) {
                    warn(&format!(
                        "semantic search is down ({e}); using keyword search only"
                    ));
                }
                None
            }
        }
    }

    /// Fact ids, best first, for the facts of one scope this agent stored.
    pub fn search(&self, query: &str, k: i64, scope: &str) -> Vec<i64> {
        if guard::check(query).is_some() || scope::check(scope).is_err() {
            return Vec::new();
        }
        let project = project_of(scope);
        let body = dict([
            ("query", query.into()),
            ("top_k", k.clamp(1, 20).into()),
            ("agent_id", AGENT_ID.into()),
            ("project", project.into()),
        ]);
        let reply = self.call("POST", "/memory/search", &body);
        let Some(Py::List(chunks)) = reply.as_ref().and_then(|r| r.get("chunks")) else {
            return Vec::new();
        };
        chunks
            .iter()
            .filter_map(|c| hit_id(&c.get("file_path")?.to_str(), project))
            .collect()
    }

    /// Store the fact as one chunk (the same file path replaces it).
    pub fn upsert(&self, fact: &Fact) -> bool {
        if !sendable(fact) {
            return false;
        }
        let tags = Py::List(vec![fact.kind.as_str().into(), fact.scope.as_str().into()]);
        let body = dict([
            ("file_path", fact_path(fact.id, &fact.scope).into()),
            ("chunk_index", Py::Int(0)),
            ("chunk_text", chunk_text(fact).into()),
            ("type", fact.kind.as_str().into()),
            ("tags", tags),
            ("summary", fact.description.as_str().into()),
            ("agent_id", AGENT_ID.into()),
            ("project", project_of(&fact.scope).into()),
        ]);
        self.call("POST", "/memory/store", &body).is_some()
    }

    pub fn delete(&self, id: i64, scope: &str) -> bool {
        let body = dict([
            ("file_path", fact_path(id, scope).into()),
            ("agent_id", AGENT_ID.into()),
            ("project", project_of(scope).into()),
        ]);
        self.call("DELETE", "/memory/delete", &body).is_some()
    }
}
