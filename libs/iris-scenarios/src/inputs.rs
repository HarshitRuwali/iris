//! Inputs over time: what a scenario puts into the spool, the way the listener does.
//!
//! A session is published as the listener publishes one (see `iris_core::atomic`): the
//! recording first, then the json, each written under a temp name and hard-linked to its final
//! name, so the relay never sees a half-written file and never a json without its recording.
//! Session names are fixed numbers (`1700000001000`, `1700000002000`, ...) so that they sort
//! in the order they were dropped and appear in the transcript the same way every run. The
//! json's `heard_ms` and `spooled_ms` take the value `"auto"`, filled with the time now.

use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::{SystemTime, UNIX_EPOCH};

use iris_core::atomic::publish_new;
use serde_json::Value;

use crate::error::{with_context, Error, Result};
use crate::sockets::silent_wav;

/// The first session name; each next one is 1000 later.
const FIRST_NAME: u64 = 1_700_000_001_000;

/// How long before "now" an `"auto"` `heard_ms` is placed: the silence, decode and dispatch.
const HEARD_AGO_MS: u64 = 700;

/// The spool directory and the names handed out so far.
pub struct Inputs {
    spool: PathBuf,
    data: PathBuf,
    next: AtomicU64,
}

/// The unix time now in milliseconds.
pub fn now_ms() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map_or(0, |d| d.as_millis() as u64)
}

impl Inputs {
    /// Inputs for the sandbox whose spool is `spool` and data directory `data`.
    pub fn new(spool: &Path, data: &Path) -> Inputs {
        Inputs {
            spool: spool.to_path_buf(),
            data: data.to_path_buf(),
            next: AtomicU64::new(FIRST_NAME),
        }
    }

    /// The next session name.
    pub fn next_name(&self) -> String {
        self.next.fetch_add(1000, Ordering::SeqCst).to_string()
    }

    /// Publish a session: its recording (unless `wav` is false) and then its json. `session`
    /// is the json; its `audio` key defaults to the recording's name. Returns the name used.
    pub fn drop_session(&self, session: &Value, name: Option<&str>, wav: bool) -> Result<String> {
        let name = name.map_or_else(|| self.next_name(), str::to_string);
        let mut json = session.clone();
        if let Some(map) = json.as_object_mut() {
            for key in ["heard_ms", "spooled_ms"] {
                if map.get(key).and_then(Value::as_str) == Some("auto") {
                    let ago = if key == "heard_ms" { HEARD_AGO_MS } else { 0 };
                    map.insert(key.to_string(), Value::from(now_ms().saturating_sub(ago)));
                }
            }
            if wav && !map.contains_key("audio") {
                map.insert("audio".to_string(), Value::String(format!("{name}.wav")));
            }
        }
        if wav {
            self.publish(&format!("{name}.wav"), &silent_wav())?;
        }
        self.publish(&format!("{name}.json"), json.to_string().as_bytes())?;
        Ok(name)
    }

    /// Publish a file of any content under `name`, as the listener would.
    pub fn drop_raw(&self, name: &str, content: &[u8]) -> Result<()> {
        self.publish(name, content)
    }

    fn publish(&self, name: &str, content: &[u8]) -> Result<()> {
        let dest = self.spool.join(name);
        let linked = with_context(publish_new(&dest, content), format!("publishing {name}"))?;
        if linked {
            Ok(())
        } else {
            Err(Error::new(format!("{name} is already in the spool")))
        }
    }

    /// Write a control file in the spool (or in the data directory with `in_data`), replacing it.
    pub fn write_file(&self, name: &str, content: &str, in_data: bool) -> Result<()> {
        let path = self.place(name, in_data);
        with_context(
            std::fs::write(&path, content),
            format!("writing {}", path.display()),
        )
    }

    /// Remove a file of the spool (or the data directory); a missing file is fine.
    pub fn remove_file(&self, name: &str, in_data: bool) -> Result<()> {
        let path = self.place(name, in_data);
        match std::fs::remove_file(&path) {
            Ok(()) => Ok(()),
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(()),
            Err(e) => Err(Error::new(format!("removing {}: {e}", path.display()))),
        }
    }

    /// Does the file exist?
    pub fn exists(&self, name: &str, in_data: bool) -> bool {
        std::fs::symlink_metadata(self.place(name, in_data)).is_ok()
    }

    fn place(&self, name: &str, in_data: bool) -> PathBuf {
        if in_data {
            self.data.join(name)
        } else {
            self.spool.join(name)
        }
    }
}

/// Expand `{now+N}` (and `{now}`) in `text` to the unix time in seconds, plus N.
pub fn expand_time(text: &str, now_s: u64) -> String {
    let mut out = String::with_capacity(text.len());
    let mut rest = text;
    while let Some(i) = rest.find("{now") {
        out.push_str(&rest[..i]);
        let tail = &rest[i + 4..];
        let (plus, after) = match tail.strip_prefix('+') {
            Some(t) => {
                let digits = t.bytes().take_while(u8::is_ascii_digit).count();
                (t[..digits].parse::<u64>().unwrap_or(0), &t[digits..])
            }
            None => (0, tail),
        };
        match after.strip_prefix('}') {
            Some(after) => {
                out.push_str(&(now_s + plus).to_string());
                rest = after;
            }
            None => {
                out.push_str("{now");
                rest = tail;
            }
        }
    }
    out.push_str(rest);
    out
}

#[cfg(test)]
mod tests {
    use super::*;
    use iris_core::scratch::Scratch;
    use serde_json::json;

    #[test]
    fn a_session_is_published_with_its_recording_and_auto_times() {
        let dir = Scratch::new("inputs-test").unwrap();
        let inputs = Inputs::new(dir.path(), dir.path());
        let name = inputs
            .drop_session(
                &json!({"text": "skip", "origin": "wake", "heard_ms": "auto"}),
                None,
                true,
            )
            .unwrap();
        assert_eq!(name, "1700000001000");
        assert!(dir.join("1700000001000.wav").is_file());
        let json: Value =
            serde_json::from_str(&std::fs::read_to_string(dir.join("1700000001000.json")).unwrap())
                .unwrap();
        assert_eq!(json["audio"], "1700000001000.wav");
        assert!(json["heard_ms"].as_u64().unwrap() > 1_700_000_000_000);
        let second = inputs
            .drop_session(&json!({"text": "x"}), None, false)
            .unwrap();
        assert_eq!(second, "1700000002000");
        assert!(!dir.join("1700000002000.wav").exists());
        assert!(dir.read_dir_names().iter().all(|n| !n.ends_with(".tmp")));
    }

    #[test]
    fn a_taken_name_is_an_error_not_an_overwrite() {
        let dir = Scratch::new("inputs-test2").unwrap();
        let inputs = Inputs::new(dir.path(), dir.path());
        inputs.drop_raw("a.json", b"1").unwrap();
        assert!(inputs.drop_raw("a.json", b"2").is_err());
        assert_eq!(std::fs::read(dir.join("a.json")).unwrap(), b"1");
    }

    #[test]
    fn time_templates_expand_to_the_clock_plus_the_offset() {
        assert_eq!(expand_time("{now+90}\n", 1000), "1090\n");
        assert_eq!(expand_time("{now}", 1000), "1000");
        assert_eq!(expand_time("{nowhere}", 1000), "{nowhere}");
        assert_eq!(expand_time("plain", 1000), "plain");
    }

    trait Names {
        fn read_dir_names(&self) -> Vec<String>;
    }

    impl Names for Scratch {
        fn read_dir_names(&self) -> Vec<String> {
            std::fs::read_dir(self.path())
                .unwrap()
                .map(|e| e.unwrap().file_name().to_string_lossy().into_owned())
                .collect()
        }
    }
}
