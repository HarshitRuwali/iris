//! The control-file watcher: the listener's side of the spool directory.
//!
//! The relay and the listener talk through small files in the spool (see the data-flow doc).
//! There is no listener in a sandbox, so this thread plays the part of it that matters to the
//! relay and records the rest:
//!
//! - **consumed** files (`.arm`, `.follow`): the real listener deletes them as soon as it sees
//!   them, so each touch is one event. The watcher does the same and records `touched`;
//! - **observed** files (`.call`, and any a scenario adds with `watch`): recorded when they
//!   appear (`created`, with the content of the ones that carry one) and when they go
//!   (`removed`);
//! - **owed** files: the files a scenario step writes for the relay to read and delete
//!   (`.barge`, `.mic-silent`, `.call-wake`, `.duck`). The step records `created` itself, just
//!   before it writes, and the watcher records `removed` the first time it finds the file gone
//!   after that, so a relay that deletes it faster than the poll period still leaves one
//!   `removed`, and a step never writes a file again before the last write was seen gone.
//!
//! Each file is its own lane, `ctl:<name>`, so the order between two files, which depends on
//! thread timing, is not part of a transcript. The poll period is [`POLL`]; an observed file
//! that lives for less than that may be missed, which is why `.pending` and `.speaking` (which
//! come and go within a millisecond between the pieces of one reply) are not watched unless a
//! scenario asks for it: the audio lane says whether `.speaking` existed while each piece was
//! played.

use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex, PoisonError};
use std::thread::{self, JoinHandle};
use std::time::{Duration, Instant};

use serde_json::json;

use crate::normalise::Normaliser;
use crate::recorder::Recorder;

/// How often the spool is looked at.
pub const POLL: Duration = Duration::from_millis(4);

/// How long a step waits for the relay to delete a control file the step wrote before, when it
/// is about to write the same file again.
pub const OWE_WAIT: Duration = Duration::from_secs(5);

/// Files the listener deletes as soon as it sees them.
pub const CONSUMED: &[&str] = &[".arm", ".follow"];

/// Files the relay writes, recorded when they appear and when they go.
pub const OBSERVED: &[&str] = &[".call"];

/// The files written by a step that the watcher is waiting to see gone.
type Owed = Arc<Mutex<Vec<String>>>;

/// A running watcher. Dropping it stops it after one last look.
pub struct Watcher {
    stop: Arc<AtomicBool>,
    owed: Owed,
    join: Option<JoinHandle<()>>,
}

impl Watcher {
    /// Watch `spool`, recording on `recorder`; `extra` names more files to observe.
    pub fn start(
        spool: &Path,
        extra: &[String],
        recorder: Arc<Recorder>,
        norm: Normaliser,
    ) -> Watcher {
        let stop = Arc::new(AtomicBool::new(false));
        let flag = Arc::clone(&stop);
        let mut observed: Vec<String> = OBSERVED.iter().map(|s| (*s).to_string()).collect();
        observed.extend(extra.iter().cloned());
        let dir = spool.to_path_buf();
        let owed: Owed = Arc::new(Mutex::new(Vec::new()));
        let watching = Arc::clone(&owed);
        let join = thread::spawn(move || {
            let mut state = State::new(&dir, observed, watching);
            loop {
                let stopping = flag.load(Ordering::SeqCst);
                state.look(&recorder, &norm);
                if stopping {
                    break;
                }
                thread::sleep(POLL);
            }
        });
        Watcher {
            stop,
            owed,
            join: Some(join),
        }
    }

    /// Wait (at most [`OWE_WAIT`]) until the watcher has seen the file `name` gone, if an earlier
    /// write of it is still owed, so that two writes never share one `removed`.
    pub fn wait_drained(&self, name: &str) {
        let deadline = Instant::now() + OWE_WAIT;
        while self.is_owed(name) && Instant::now() < deadline {
            thread::sleep(POLL);
        }
    }

    fn is_owed(&self, name: &str) -> bool {
        self.owed
            .lock()
            .unwrap_or_else(PoisonError::into_inner)
            .iter()
            .any(|n| n == name)
    }

    /// A step has written `name` for the relay to delete: the watcher records `removed` the
    /// first time it finds the file gone, which may be at once. Call it after the file is
    /// written, so the watcher can only find gone a file that existed.
    pub fn owe(&self, name: &str) {
        self.owed
            .lock()
            .unwrap_or_else(PoisonError::into_inner)
            .push(name.to_string());
    }

    /// Take a last look and stop.
    pub fn stop(&mut self) {
        self.stop.store(true, Ordering::SeqCst);
        if let Some(handle) = self.join.take() {
            let _ = handle.join();
        }
    }
}

impl Drop for Watcher {
    fn drop(&mut self) {
        self.stop();
    }
}

struct State {
    dir: PathBuf,
    observed: Vec<(String, bool)>,
    owed: Owed,
}

impl State {
    fn new(dir: &Path, observed: Vec<String>, owed: Owed) -> State {
        State {
            dir: dir.to_path_buf(),
            observed: observed.into_iter().map(|n| (n, false)).collect(),
            owed,
        }
    }

    fn look(&mut self, recorder: &Recorder, norm: &Normaliser) {
        for name in CONSUMED {
            let path = self.dir.join(name);
            if std::fs::symlink_metadata(&path).is_ok() && std::fs::remove_file(&path).is_ok() {
                recorder.push(&format!("ctl:{name}"), json!("touched"));
            }
        }
        for (name, was) in &mut self.observed {
            let path = self.dir.join(&*name);
            let now = std::fs::symlink_metadata(&path).is_ok();
            if now && !*was {
                let content = std::fs::read_to_string(&path).unwrap_or_default();
                recorder.push(&format!("ctl:{name}"), created_event(name, &content, norm));
            } else if !now && *was {
                recorder.push(&format!("ctl:{name}"), json!("removed"));
            }
            *was = now;
        }
        let mut owed = self.owed.lock().unwrap_or_else(PoisonError::into_inner);
        owed.retain(|name| {
            let gone = std::fs::symlink_metadata(self.dir.join(name)).is_err();
            if gone {
                recorder.push(&format!("ctl:{name}"), json!("removed"));
            }
            !gone
        });
    }
}

/// The event for a file that appeared: its content when it carries one.
pub fn created_event(name: &str, content: &str, norm: &Normaliser) -> serde_json::Value {
    let shown = match name {
        ".call" => norm.call_file(content),
        ".duck" | ".mic-silent" => content.trim().to_string(),
        _ => String::new(),
    };
    if shown.is_empty() {
        json!("created")
    } else {
        json!({"created": shown})
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use iris_core::scratch::Scratch;

    /// A watcher of `dir` and the recorder it writes to.
    fn watching(dir: &Scratch, extra: &[String]) -> (Watcher, Arc<Recorder>) {
        let rec = Recorder::new();
        let watcher = Watcher::start(
            dir.path(),
            extra,
            Arc::clone(&rec),
            Normaliser::new(dir.path()),
        );
        (watcher, rec)
    }

    #[test]
    fn a_consumed_file_is_one_event_per_touch_and_is_deleted() {
        let dir = Scratch::new("watch-test").unwrap();
        let (mut w, rec) = watching(&dir, &[]);
        for _ in 0..2 {
            std::fs::write(dir.join(".follow"), "").unwrap();
            assert!(rec.wait_for(Duration::from_secs(5), |e| !e.is_empty()));
            while dir.join(".follow").exists() {
                thread::sleep(Duration::from_millis(2));
            }
        }
        w.stop();
        let events = rec.events();
        assert_eq!(events.len(), 2);
        assert!(events
            .iter()
            .all(|e| e.lane == "ctl:.follow" && e.data == json!("touched")));
    }

    #[test]
    fn an_observed_file_is_recorded_when_it_appears_and_when_it_goes() {
        let dir = Scratch::new("watch-test2").unwrap();
        let (mut w, rec) = watching(&dir, &[".extra".to_string()]);
        std::fs::write(dir.join(".extra"), "40\n").unwrap();
        assert!(rec.wait_for(Duration::from_secs(5), |e| e.len() == 1));
        std::fs::remove_file(dir.join(".extra")).unwrap();
        assert!(rec.wait_for(Duration::from_secs(5), |e| e.len() == 2));
        w.stop();
        let events = rec.events();
        assert_eq!(events[0].data, json!("created"));
        assert_eq!(events[1].data, json!("removed"));
    }

    #[test]
    fn an_owed_file_removed_before_the_first_poll_still_records_its_removal() {
        let dir = Scratch::new("watch-test3").unwrap();
        let (mut w, rec) = watching(&dir, &[]);
        std::fs::write(dir.join(".barge"), "").unwrap();
        std::fs::remove_file(dir.join(".barge")).unwrap();
        w.owe(".barge");
        assert!(rec.wait_for(Duration::from_secs(5), |e| !e.is_empty()));
        w.stop();
        let events = rec.events();
        assert_eq!(
            events.len(),
            1,
            "one removal, and the step's own created is not the watcher's"
        );
        assert_eq!(events[0].lane, "ctl:.barge");
        assert_eq!(events[0].data, json!("removed"));
    }
}
