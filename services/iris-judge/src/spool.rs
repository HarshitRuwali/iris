//! Publishing a judged session into the spool: the recording, then the json, each written under
//! a temp name and linked to its final one, so nothing is ever replaced.

use std::fs::{self, DirBuilder, OpenOptions};
use std::io::{self, Read, Write};
use std::os::unix::fs::OpenOptionsExt;
use std::path::Path;

use iris_core::atomic::{link_new, write_temp};

use crate::pyfmt::{ascii_string, os_error};
use crate::time::now_ms;

/// Most milliseconds tried for a free pair of names.
const MAX_TRIES: i64 = 1000;

/// A judged session.
pub struct Session<'a> {
    pub text: &'a str,
    pub heard_ms: i64,
    pub mode: &'a str,
    pub reason: Option<&'a str>,
}

impl Session<'_> {
    fn body(&self, ms: i64, spooled_ms: i64) -> String {
        let reason = self
            .reason
            .map(|r| format!("\"judge_reason\": {}, ", ascii_string(r)))
            .unwrap_or_default();
        format!(
            "{{\"text\": {}, \"audio\": \"{ms}.wav\", \"origin\": \"wake\", \"judged\": true, \
             \"judge_mode\": {}, {reason}\"heard_ms\": {}, \"spooled_ms\": {spooled_ms}}}\n",
            ascii_string(self.text),
            ascii_string(self.mode),
            self.heard_ms,
        )
    }
}

/// A new private file, flushed to disk.
fn write_synced(path: &Path, bytes: &[u8]) -> io::Result<()> {
    let mut file = OpenOptions::new()
        .write(true)
        .create_new(true)
        .mode(0o600)
        .open(path)?;
    let written = file.write_all(bytes).and_then(|()| file.sync_all());
    if written.is_err() {
        let _ = fs::remove_file(path);
    }
    written
}

/// Link the pair of names of `ms`; `false` when either is taken.
fn link_pair(
    spool: &Path,
    wav_tmp: &Path,
    session: &Session,
    ms: i64,
    spooled: i64,
) -> io::Result<bool> {
    let wav = spool.join(format!("{ms}.wav"));
    let json = spool.join(format!("{ms}.json"));
    if json.exists() || !link_new(wav_tmp, &wav)? {
        return Ok(false);
    }
    let body = session.body(ms, spooled);
    let tmp = write_temp(spool, "json", body.as_bytes(), write_synced)?;
    let linked = link_new(&tmp, &json);
    let _ = fs::remove_file(&tmp);
    if matches!(linked, Ok(false)) {
        // the json name was taken: give the wav back and move on
        fs::remove_file(&wav)?;
    }
    linked
}

fn read_wav(path: &Path) -> Result<Vec<u8>, String> {
    let mut bytes = Vec::new();
    fs::File::open(path)
        .and_then(|mut f| f.read_to_end(&mut bytes))
        .map_err(|e| os_error(&e, path))?;
    Ok(bytes)
}

/// Put `session` with the recording `wav` into `spool` at `spooled` or the next free
/// millisecond, which is returned. The error is the text of the journal line.
pub fn publish(
    spool: &Path,
    wav: &Path,
    session: &Session,
    spooled: Option<i64>,
) -> Result<i64, String> {
    DirBuilder::new()
        .recursive(true)
        .create(spool)
        .map_err(|e| os_error(&e, spool))?;
    let bytes = read_wav(wav)?;
    let fail = |e: io::Error| os_error(&e, spool);
    let wav_tmp = write_temp(spool, "wav", &bytes, write_synced).map_err(fail)?;
    let spooled = spooled.unwrap_or_else(now_ms);
    let mut outcome = Err("no free name in the spool after 1000 tries".to_string());
    for ms in spooled..spooled.saturating_add(MAX_TRIES) {
        match link_pair(spool, &wav_tmp, session, ms, spooled) {
            Ok(false) => continue,
            Ok(true) => outcome = Ok(ms),
            Err(e) => outcome = Err(fail(e)),
        }
        break;
    }
    let _ = fs::remove_file(&wav_tmp);
    outcome
}

#[cfg(test)]
mod tests {
    use super::*;
    use iris_core::scratch::Scratch;

    const SESSION: Session = Session {
        text: "hi",
        heard_ms: 5,
        mode: "all",
        reason: None,
    };

    #[test]
    fn a_taken_name_moves_on_and_nothing_is_replaced() {
        let dir = Scratch::new("judge-spool").expect("scratch");
        let wav = dir.join("src");
        fs::write(&wav, b"RIFFdata").expect("wav");
        let spool = dir.join("spool");
        fs::create_dir(&spool).expect("spool");
        fs::write(spool.join("1000.wav"), b"mine").expect("taken wav");
        fs::write(spool.join("1001.json"), b"{}").expect("taken json");
        assert_eq!(publish(&spool, &wav, &SESSION, Some(1000)), Ok(1002));
        assert_eq!(fs::read(spool.join("1000.wav")).expect("wav"), b"mine");
        assert_eq!(fs::read(spool.join("1001.json")).expect("json"), b"{}");
        assert_eq!(
            iris_core::scratch::names_in(&spool),
            ["1000.wav", "1001.json", "1002.json", "1002.wav"]
        );
        let body = fs::read_to_string(spool.join("1002.json")).expect("body");
        assert!(
            body.ends_with("\"heard_ms\": 5, \"spooled_ms\": 1000}\n"),
            "{body}"
        );
    }

    #[test]
    fn a_missing_recording_leaves_nothing() {
        let dir = Scratch::new("judge-nowav").expect("scratch");
        let spool = dir.join("spool");
        assert!(publish(&spool, &dir.join("nope.wav"), &SESSION, None).is_err());
        assert!(iris_core::scratch::names_in(&spool).is_empty());
    }
}
