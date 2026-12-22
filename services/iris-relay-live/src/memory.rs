//! The search for what the memory service holds on his words, off unless `IRIS_MEMORY_URL` is
//! set. It runs while the fast tier looks at the request and nothing ever waits long for it.

use std::sync::{Arc, Condvar, Mutex, PoisonError};
use std::time::Duration;

use serde_json::{json, Value};

use crate::clock::{lock, spawn, Clock};
use crate::config::Agent;
use crate::fault::Outcome;
use crate::text::cut;

/// A request waits at most this long, from its arrival.
const WAIT_S: f64 = 0.4;
/// One search gets this long.
const TIMEOUT: Duration = Duration::from_millis(1500);

/// One search and what it found.
pub struct Search {
    started: f64,
    found: Mutex<Option<Vec<String>>>,
    done: Condvar,
}

/// Told why a search failed or was late, never the words.
pub type OnDown = Arc<dyn Fn(&str) + Send + Sync>;

/// One hit as a line, `None` when it scores too low or holds no text.
fn line(hit: &Value, least: f64) -> Option<String> {
    let score = hit.get("score")?.as_f64()?;
    let text = cut(hit.get("chunk_text")?.as_str()?, 240);
    (score >= least && !text.is_empty()).then_some(text)
}

fn ask(agent: &Agent, query: &str) -> Outcome<Vec<String>> {
    let scope = match agent.memory_agents.as_slice() {
        [one] => json!(one),
        several => json!(several),
    };
    let body = json!({"query": query, "top_k": 6, "agent_id": scope});
    let url = format!("{}/memory/search", agent.memory_url.trim_end_matches('/'));
    let data = crate::http::request("POST", &url, &[], Some(&body), TIMEOUT)?.json()?;
    let chunks = data.get("chunks").and_then(Value::as_array);
    let lines = chunks.into_iter().flatten();
    Ok(lines
        .filter_map(|hit| line(hit, agent.memory_min_score))
        .take(3)
        .collect())
}

impl Search {
    /// Start the search for `query`.
    pub fn start(agent: Agent, query: String, clock: &dyn Clock, on_down: OnDown) -> Arc<Search> {
        let search = Arc::new(Search {
            started: clock.mono(),
            found: Mutex::new(None),
            done: Condvar::new(),
        });
        let mine = Arc::clone(&search);
        spawn("memory", move || {
            let found = ask(&agent, &query).unwrap_or_else(|e| {
                on_down(&format!("search failed ({})", e.kind));
                Vec::new()
            });
            *lock(&mine.found) = Some(found);
            mine.done.notify_all();
        });
        search
    }

    fn left(&self, clock: &dyn Clock) -> f64 {
        self.started + WAIT_S - clock.mono()
    }

    /// Whether it is out and may still come in time.
    pub fn pending(&self, clock: &dyn Clock) -> bool {
        lock(&self.found).is_none() && self.left(clock) > 0.0
    }

    /// Wait for it as long as a request may. Never with the relay's lock held.
    pub fn wait(&self, clock: &dyn Clock, on_down: &OnDown) {
        let held = lock(&self.found);
        let late = crate::clock::span(self.left(clock));
        let waited = self.done.wait_timeout_while(held, late, |f| f.is_none());
        let found = waited.unwrap_or_else(PoisonError::into_inner).0;
        if found.is_none() {
            on_down("search not back in time");
        }
    }

    /// The block for the input, `""` when nothing was found by now.
    pub fn block(&self) -> String {
        let found = lock(&self.found);
        let lines = found.iter().flatten().map(|l| format!("\n- {l}"));
        let list: String = lines.collect();
        if list.is_empty() {
            return list;
        }
        format!("What you remember:{list}")
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_hit_needs_a_score_and_a_text() {
        assert_eq!(
            line(&json!({"score": 0.8, "chunk_text": " a  b "}), 0.75).as_deref(),
            Some("a b")
        );
        for no in [
            json!({"score": 0.7, "chunk_text": "a"}),
            json!({"score": true, "chunk_text": "a"}),
            json!({"score": 0.9}),
            json!(4),
        ] {
            assert_eq!(line(&no, 0.75), None, "{no}");
        }
    }
}
