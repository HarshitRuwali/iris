//! `iris-judge run`: one thread sleeps on inotify and reads the room, one asks the model.

use std::panic::{catch_unwind, AssertUnwindSafe};
use std::sync::Arc;
use std::thread;
use std::time::{Duration, Instant};

use iris_core::paths::Env;

use crate::config::{Config, Paths};
use crate::judge::{live_days, Reader, Shared, Worker};
use crate::pyfmt::{say, warn};
use crate::rules::load_mode;
use crate::time::{local_date, now_ms};
use crate::watch::Watcher;

/// The directories are listed this often even with no event, in case a watch failed.
const RELIST: Duration = Duration::from_secs(30);
/// A file that does not parse yet, or a room that is not there to be watched, is looked at
/// again this soon: as often as the Python judge looks.
const SOON: Duration = Duration::from_millis(100);

fn work(shared: Arc<Shared>) {
    let mut worker = Worker::new(Arc::clone(&shared));
    loop {
        let job = shared.next_job();
        // one bad candidate must not stop the daemon
        if catch_unwind(AssertUnwindSafe(|| worker.settle(&job))).is_err() {
            warn("candidate failed");
        }
    }
}

/// Read the room for ever.
fn watch_room(shared: &Arc<Shared>) -> std::io::Result<()> {
    let mut reader = Reader::new(Arc::clone(shared), now_ms());
    let mut watcher = Watcher::new()?;
    let mut listed: Option<Instant> = None;
    let mut rescan = false;
    loop {
        let added = watcher.follow(&shared.paths.room, &live_days());
        let due = listed.is_none_or(|t| t.elapsed() >= RELIST);
        let blind = !watcher.complete();
        if added || rescan || due || blind {
            reader.scan();
            listed = Some(Instant::now());
        }
        reader.drain();
        let timeout = if reader.waiting() || !watcher.complete() {
            SOON
        } else {
            RELIST
        };
        let events = watcher.wait(timeout);
        rescan = events.rescan;
        for (dir, name) in events.files {
            reader.offer(&dir, &name);
        }
    }
}

/// The daemon; it returns only when it cannot start.
pub fn run(env: &Env) -> u8 {
    let shared = Shared::new(Config::from_env(env), Paths::from_env(env));
    if shared.config.url.is_empty() {
        say("iris-judge: IRIS_JUDGE_URL is empty: no model, nothing is judged");
    }
    let yday = local_date(now_ms() / 1000).yday;
    let mode = load_mode(&shared.paths.mode_file, &shared.config.env_mode, yday);
    say(&format!(
        "iris-judge up: room {}, spool {}, model {}, mode now {}",
        shared.paths.room.display(),
        shared.paths.spool.display(),
        shared.config.model,
        mode.as_str()
    ));
    let worker = Arc::clone(&shared);
    thread::spawn(move || work(worker));
    match watch_room(&shared) {
        Ok(()) => 0,
        Err(e) => {
            warn(&format!("cannot watch the room: {e}"));
            1
        }
    }
}
