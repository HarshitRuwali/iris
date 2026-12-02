//! Looking at the files the relay leaves, and nothing else: read-only.
//!
//! Every function here opens a file for reading or asks for its metadata. None creates, renames
//! or removes anything; a test reads this crate's sources and fails if a call that does appears
//! outside [`crate::state`].
//!
//! The session files are the ones the relay kept in `voice-notes/`. The relay moves a session
//! there with a rename, so the file is byte for byte what the listener spooled, and its change
//! time (the time of that rename) is when the relay took it. See the README for what this does
//! and does not show.

use crate::decide::Observation;
use crate::model::{CallFile, World};
use crate::settings::Settings;
use iris_spool::{parse, truthy, Call, Entry, Kind};
use serde_json::Value;
use std::fs::File;
use std::io::{self, Read};
use std::os::unix::fs::MetadataExt;
use std::path::Path;
use std::time::SystemTime;

/// The most bytes of a session file that are read. A session json is a few hundred bytes.
const MAX_BYTES: u64 = 1 << 20;

/// What came of looking at one file.
pub enum Looked {
    /// The file was read.
    Seen(Observation),
    /// The file was gone between the listing and the read: the relay deleted it.
    Gone,
    /// The file could not be read for another reason, or is too large to be a session.
    Unreadable(&'static str),
}

/// Unix seconds of `time`.
fn seconds(time: SystemTime) -> f64 {
    time.duration_since(SystemTime::UNIX_EPOCH)
        .map_or(0.0, |d| d.as_secs_f64())
}

/// Read the session file of `entry`.
pub fn look(entry: &Entry) -> Looked {
    let mut file = match File::open(&entry.path) {
        Ok(file) => file,
        Err(e) if e.kind() == io::ErrorKind::NotFound => return Looked::Gone,
        Err(_) => return Looked::Unreadable("io"),
    };
    let taken_at = file.metadata().map_or(0.0, |m| {
        m.ctime() as f64 + f64::from(u32::try_from(m.ctime_nsec()).unwrap_or(0)) / 1e9
    });
    let mut bytes = Vec::new();
    match (&mut file).take(MAX_BYTES + 1).read_to_end(&mut bytes) {
        Ok(_) if bytes.len() as u64 > MAX_BYTES => return Looked::Unreadable("too-large"),
        Ok(_) => {}
        Err(_) => return Looked::Unreadable("io"),
    }
    Looked::Seen(Observation {
        ms: entry.ms,
        taken_at,
        bad: entry.kind == Kind::Bad,
        kept: parse(&bytes),
    })
}

/// The modification time of `path` in unix seconds, when it can be read.
fn modified(path: &Path) -> Option<f64> {
    std::fs::metadata(path).ok()?.modified().ok().map(seconds)
}

/// Whether the lamp's state says it is in a party or music mode (the relay's `lamp_in_party`).
fn lamp_in_party(path: &Path) -> bool {
    let Ok(bytes) = std::fs::read(path) else {
        return false;
    };
    match serde_json::from_slice::<Value>(&bytes) {
        Ok(Value::Object(state)) => {
            state.get("mode").is_some_and(truthy) && state.get("power").is_some_and(truthy)
        }
        _ => false,
    }
}

/// What the files around the sessions say for a session the relay took at `t`.
///
/// The lamp state and `.call` are read as they are now, so they only count when they were written
/// before the session: a later write says nothing about that moment.
pub fn world(settings: &Settings, t: f64) -> World {
    let lamp_at = modified(&settings.lamp_state).filter(|at| *at <= t);
    let call_file = match iris_spool::read_call(&settings.spool_dir.join(".call"), t) {
        Call::On(until) => {
            modified(&settings.spool_dir.join(".call")).map(|written| CallFile { until, written })
        }
        Call::Absent | Call::Off(_) => None,
    };
    World {
        lamp_at,
        lamp_party: lamp_at.is_some() && lamp_in_party(&settings.lamp_state),
        call_file,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use iris_core::scratch::Scratch;
    use iris_spool::Kept;

    fn entry(dir: &Scratch, name: &str, content: &[u8]) -> Entry {
        let path = dir.join(name);
        std::fs::write(&path, content).expect("write");
        let (ms, kind) = iris_spool::parse_name(name).expect("a session name");
        Entry { ms, kind, path }
    }

    #[test]
    fn a_kept_file_is_read_with_the_time_the_relay_took_it() {
        let dir = Scratch::new("relay-look").expect("scratch");
        let e = entry(&dir, "100.json", br#"{"text":"lamp on","origin":"wake"}"#);
        let Looked::Seen(seen) = look(&e) else {
            panic!("not seen");
        };
        assert_eq!(seen.ms, 100);
        assert!(!seen.bad);
        assert!(matches!(seen.kept, Ok(Kept::Session(_))));
        let now = seconds(SystemTime::now());
        assert!(
            (now - seen.taken_at).abs() < 60.0,
            "{now} {}",
            seen.taken_at
        );
    }

    #[test]
    fn a_bad_file_and_a_malformed_one_are_seen_as_what_they_are() {
        let dir = Scratch::new("relay-look-bad").expect("scratch");
        let e = entry(&dir, "7.json.bad", b"{");
        let Looked::Seen(seen) = look(&e) else {
            panic!("not seen");
        };
        assert!(seen.bad && seen.kept.is_err());
    }

    #[test]
    fn a_file_that_is_gone_or_cannot_be_read_is_not_an_error() {
        let dir = Scratch::new("relay-look-gone").expect("scratch");
        let gone = Entry {
            ms: 1,
            kind: Kind::Json,
            path: dir.join("1.json"),
        };
        assert!(matches!(look(&gone), Looked::Gone));
        let e = entry(&dir, "2.json", b"x");
        std::fs::remove_file(&e.path).expect("remove");
        std::fs::create_dir(&e.path).expect("a directory with a session's name");
        assert!(matches!(look(&e), Looked::Unreadable("io")));
        let big = entry(&dir, "3.json", &vec![b' '; (MAX_BYTES + 10) as usize]);
        assert!(matches!(look(&big), Looked::Unreadable("too-large")));
    }

    #[test]
    fn the_world_counts_the_lamp_and_call_files_only_when_they_came_first() {
        let dir = Scratch::new("relay-world").expect("scratch");
        let spool = dir.join("voice-spool");
        std::fs::create_dir(&spool).expect("spool");
        let lamp = dir.join("lamp.json");
        let settings = Settings::from_env(&iris_core::paths::Env::from_pairs(
            [
                ("HOME", dir.path().to_string_lossy().into_owned()),
                ("IRIS_DATA_DIR", dir.path().to_string_lossy().into_owned()),
                ("IRIS_LAMP_STATE", lamp.to_string_lossy().into_owned()),
                ("XDG_STATE_HOME", "/nonexistent-state".to_string()),
            ],
            Some(1000),
        ))
        .expect("settings");
        let now = seconds(SystemTime::now());
        assert_eq!(world(&settings, now), World::default());
        std::fs::write(&lamp, r#"{"mode":"party","power":true}"#).expect("lamp");
        std::fs::write(spool.join(".call"), format!("{}\n", now as u64 + 3600)).expect("call");
        let w = world(&settings, now + 5.0);
        assert!(w.lamp_at.is_some() && w.lamp_party);
        assert!(w.call_file.is_some_and(|c| c.until > now));
        // a session taken before the files were written does not see them
        let early = world(&settings, now - 100.0);
        assert_eq!(early.lamp_at, None);
        assert!(!early.lamp_party);
        // the call file is still in the future of that session, but it was written after it, which
        // the model reads as "not yet there"
        assert!(early.call_file.is_some_and(|c| c.written > now - 100.0));
        std::fs::write(&lamp, r#"{"mode":"party","power":false}"#).expect("lamp");
        assert!(!world(&settings, now + 5.0).lamp_party);
        std::fs::write(&lamp, "not json").expect("lamp");
        assert!(!world(&settings, now + 5.0).lamp_party);
    }
}
