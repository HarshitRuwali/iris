//! The recorder: every effect of the relay, from every source, in the order it arrived.
//!
//! The fakes, the shims, the control-file watcher and the journal reader all push into one
//! recorder, each event on a named lane and already normalised (see [`crate::normalise`]).
//! The runner waits on it ("until an event matches or fail after N s"), and the transcript
//! the scenario is compared with is built from it.

use std::sync::{Arc, Condvar, Mutex, MutexGuard, PoisonError};
use std::time::{Duration, Instant};

use serde_json::Value;

/// One recorded effect.
#[derive(Clone, Debug)]
pub struct Event {
    /// Arrival order across all lanes, from 1.
    pub seq: u64,
    /// The lane it belongs to (`matrix`, `audio`, `gateway:run-1`, `journal`, ...).
    pub lane: String,
    /// What happened, normalised.
    pub data: Value,
    /// When it arrived.
    pub at: Instant,
}

impl Event {
    /// The event as one compact line, the form conditions and diffs use.
    pub fn line(&self) -> String {
        self.data.to_string()
    }
}

struct Inner {
    events: Vec<Event>,
}

/// The shared, ordered record of everything the relay did.
pub struct Recorder {
    inner: Mutex<Inner>,
    changed: Condvar,
    started: Instant,
}

impl Recorder {
    /// A new, empty recorder.
    pub fn new() -> Arc<Recorder> {
        Arc::new(Recorder {
            inner: Mutex::new(Inner { events: Vec::new() }),
            changed: Condvar::new(),
            started: Instant::now(),
        })
    }

    fn lock(&self) -> MutexGuard<'_, Inner> {
        self.inner.lock().unwrap_or_else(PoisonError::into_inner)
    }

    /// Record `data` on `lane`.
    pub fn push(&self, lane: &str, data: Value) {
        let mut inner = self.lock();
        let seq = inner.events.len() as u64 + 1;
        inner.events.push(Event {
            seq,
            lane: lane.to_string(),
            data,
            at: Instant::now(),
        });
        self.changed.notify_all();
    }

    /// Everything recorded so far.
    pub fn events(&self) -> Vec<Event> {
        self.lock().events.clone()
    }

    /// How many events have been recorded.
    pub fn len(&self) -> usize {
        self.lock().events.len()
    }

    /// True while nothing has been recorded.
    pub fn is_empty(&self) -> bool {
        self.len() == 0
    }

    /// Wait until `done` holds for the events so far, or `timeout` passes. True when it held.
    pub fn wait_for(&self, timeout: Duration, done: impl Fn(&[Event]) -> bool) -> bool {
        let deadline = Instant::now() + timeout;
        let mut inner = self.lock();
        loop {
            if done(&inner.events) {
                return true;
            }
            let now = Instant::now();
            if now >= deadline {
                return false;
            }
            let (guard, _) = self
                .changed
                .wait_timeout(inner, deadline - now)
                .unwrap_or_else(PoisonError::into_inner);
            inner = guard;
        }
    }

    /// Wait until nothing has been recorded for `quiet`, or `timeout` passes. True when the
    /// recorder went quiet. The quiet period counts from the last event (from the start of
    /// the recorder when there is none).
    pub fn wait_quiet(&self, quiet: Duration, timeout: Duration) -> bool {
        let deadline = Instant::now() + timeout;
        let mut inner = self.lock();
        loop {
            let last = inner.events.last().map_or(self.started, |e| e.at);
            let now = Instant::now();
            if now.duration_since(last) >= quiet {
                return true;
            }
            if now >= deadline {
                return false;
            }
            let wake = (last + quiet).min(deadline);
            let (guard, _) = self
                .changed
                .wait_timeout(inner, wake.saturating_duration_since(now))
                .unwrap_or_else(PoisonError::into_inner);
            inner = guard;
        }
    }
}

/// How many of `events` on `lane` hold `needle` in their line (`needle` empty: all of them).
pub fn count_matching(events: &[Event], lane: &str, needle: &str) -> usize {
    events
        .iter()
        .filter(|e| e.lane == lane && e.line().contains(needle))
        .count()
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn events_keep_arrival_order_and_waits_see_later_pushes() {
        let rec = Recorder::new();
        rec.push("a", json!("one"));
        let other = Arc::clone(&rec);
        let t = std::thread::spawn(move || {
            std::thread::sleep(Duration::from_millis(30));
            other.push("b", json!("two"));
        });
        assert!(
            rec.wait_for(Duration::from_secs(5), |e| count_matching(e, "b", "two")
                == 1)
        );
        t.join().unwrap();
        let events = rec.events();
        assert_eq!(events[0].seq, 1);
        assert_eq!(events[1].lane, "b");
        assert!(!rec.wait_for(Duration::from_millis(20), |e| e.len() > 5));
    }

    #[test]
    fn quiet_means_no_event_for_the_whole_period() {
        let rec = Recorder::new();
        rec.push("a", json!(1));
        assert!(!rec.wait_quiet(Duration::from_millis(200), Duration::from_millis(50)));
        assert!(rec.wait_quiet(Duration::from_millis(40), Duration::from_secs(5)));
    }
}
