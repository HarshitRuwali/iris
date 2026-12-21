//! The voice driver: hand the relay a test session and read what it logged.
//!
//! A test session (`"test": true`) is never spoken and never posted: the relay logs the reply
//! it got from Hermes, or the local command it would have run, to its journal. The driver
//! writes the session into the spool and follows that journal. The relay ends each of those
//! lines with the id of the session file (the `<ms>` of its name), and the driver reads only
//! the lines that carry the id it wrote, so another session's lines are never its answer.

use crate::eval::{Message, Observation};
use crate::suite::Case;
use std::fs;
use std::io;
use std::path::{Path, PathBuf};
use std::process::Command;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

/// How long to wait for a real request to finish before the voice cases are skipped.
pub const BUSY_LIMIT: Duration = Duration::from_secs(600);
/// How the journal is followed.
#[derive(Clone, Copy, Debug)]
pub struct Timing {
    /// How often the journal is read.
    pub poll: Duration,
    /// The time kept after the first answer line, for the lines that follow it.
    pub grace: Duration,
}

impl Timing {
    /// The timing of a real run.
    pub const LIVE: Timing = Timing {
        poll: Duration::from_secs(1),
        grace: Duration::from_secs(2),
    };
}

/// What the journal says about one test session.
#[derive(Clone, Debug, Default, PartialEq)]
pub struct Parsed {
    /// The reply Hermes gave (the relay logs its first 200 characters).
    pub reply: Option<String>,
    /// The local intent that would have run.
    pub local: Option<String>,
}

impl Parsed {
    /// Whether the relay has said what became of the session.
    pub fn answered(&self) -> bool {
        self.reply.is_some() || self.local.is_some()
    }
}

/// The line without the relay's `HH:MM:SS ` stamp.
fn unstamped(line: &str) -> &str {
    let b = line.as_bytes();
    let stamped = b.len() > 9
        && b[2] == b':'
        && b[5] == b':'
        && b[8] == b' '
        && [0, 1, 3, 4, 6, 7].iter().all(|&i| b[i].is_ascii_digit());
    if stamped {
        &line[9..]
    } else {
        line
    }
}

/// What one journal line adds to `out`, when it carries `id`: `test reply: [<id>] <text>` and
/// `test: local <intent> would run <function>, not run [<id>]`. Any other line is not this
/// session's: the relay logs no id on its errors or tool events.
fn add_line(out: &mut Parsed, line: &str, id: u64) {
    if let Some(rest) = line.strip_prefix("test reply: ") {
        if let Some(reply) = rest.strip_prefix(&format!("[{id}] ")) {
            out.reply.get_or_insert_with(|| reply.to_owned());
        }
    } else if let Some(rest) = line.strip_prefix("test: local ") {
        if rest.ends_with(&format!(" [{id}]")) && rest.contains(" would run ") {
            let intent = rest.split_whitespace().next().unwrap_or_default();
            if !intent.is_empty() {
                out.local.get_or_insert_with(|| intent.to_owned());
            }
        }
    }
}

/// Read the relay's journal lines (`journalctl -o cat`) for the test session written as `id`.
pub fn parse_journal<S: AsRef<str>>(lines: &[S], id: u64) -> Parsed {
    let mut out = Parsed::default();
    for line in lines {
        add_line(&mut out, unstamped(line.as_ref().trim_end()), id);
    }
    out
}

/// The session file's text, exactly the keys the relay reads for a test session.
pub fn session_json(text: &str) -> String {
    let quoted = serde_json::Value::String(text.to_owned()).to_string();
    format!("{{\"text\": {quoted}, \"test\": true, \"origin\": \"wake\"}}")
}

/// Put a test session in `spool` as `<ms>.json`: written as `.<ms>.json.tmp` and renamed, so
/// the relay never sees half of it. Returns the milliseconds in the name.
pub fn write_session(spool: &Path, text: &str, ms: u64) -> io::Result<u64> {
    let mut ms = ms;
    loop {
        let dest = spool.join(format!("{ms}.json"));
        if !dest.exists() {
            let tmp = spool.join(format!(".{ms}.json.tmp"));
            fs::write(&tmp, session_json(text))?;
            return match fs::rename(&tmp, &dest) {
                Ok(()) => Ok(ms),
                Err(e) => {
                    let _ = fs::remove_file(&tmp);
                    Err(e)
                }
            };
        }
        ms += 1;
    }
}

/// Whether a real request is in flight.
pub fn busy(spool: &Path) -> bool {
    spool.join(".pending").exists() || spool.join(".speaking").exists()
}

/// Wait while a real request is in flight. False when `limit` passes first.
pub fn wait_idle(spool: &Path, limit: Duration, poll: Duration) -> bool {
    let start = Instant::now();
    while busy(spool) {
        if start.elapsed() >= limit {
            return false;
        }
        std::thread::sleep(poll);
    }
    true
}

/// The journal lines of the relay since `epoch_s`.
pub fn read_journal(epoch_s: u64) -> Result<Vec<String>, String> {
    let out = Command::new("journalctl")
        .args([
            "--user",
            "-u",
            "iris-voice-relay",
            "-o",
            "cat",
            "--no-pager",
        ])
        .arg(format!("--since=@{epoch_s}"))
        .output()
        .map_err(|e| format!("cannot run journalctl: {e}"))?;
    if !out.status.success() {
        return Err(format!(
            "journalctl failed: {}",
            String::from_utf8_lossy(&out.stderr).trim()
        ));
    }
    Ok(String::from_utf8_lossy(&out.stdout)
        .lines()
        .map(str::to_owned)
        .collect())
}

fn now() -> Duration {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
}

/// What asking one voice case came to.
#[derive(Debug)]
pub enum Asked {
    /// The relay said what became of the session.
    Done(Observation),
    /// A real request was in flight while the case ran, so the case says nothing about Iris.
    Overlapped,
}

/// Send `case.text` as a test session and follow the journal (read through `journal`, given
/// the epoch second to read from) until the relay says what became of it. The spool is
/// looked at on every poll: a real request that starts meanwhile (`.pending` or `.speaking`)
/// makes the case `Overlapped`, because the machine was busy for someone else.
pub fn ask(
    case: &Case,
    spool: &Path,
    journal: &mut dyn FnMut(u64) -> Result<Vec<String>, String>,
    timing: Timing,
) -> Result<Asked, String> {
    let wrote = now();
    let since = wrote.as_secs();
    let wanted = u64::try_from(wrote.as_millis()).unwrap_or(u64::MAX);
    let id = write_session(spool, &case.text, wanted)
        .map_err(|e| format!("cannot write the session: {e}"))?;
    let started = Instant::now();
    let mut answered_at: Option<f64> = None;
    let mut overlapped = false;
    loop {
        std::thread::sleep(timing.poll);
        overlapped |= busy(spool);
        let elapsed = started.elapsed();
        let parsed = parse_journal(&journal(since)?, id);
        if parsed.answered() && answered_at.is_none() {
            answered_at = Some(elapsed.as_secs_f64());
        }
        let settled = answered_at.is_some()
            && elapsed.as_secs_f64() - answered_at.unwrap_or_default()
                >= timing.grace.as_secs_f64();
        let timed_out = elapsed.as_secs_f64() >= case.deadline_s();
        if settled || timed_out {
            overlapped |= busy(spool);
            if overlapped {
                return Ok(Asked::Overlapped);
            }
            return Ok(Asked::Done(observation(
                &parsed,
                answered_at,
                timed_out && !parsed.answered(),
            )));
        }
    }
}

/// The observation for what the journal said.
pub fn observation(parsed: &Parsed, answered_at: Option<f64>, timed_out: bool) -> Observation {
    let first = answered_at.map(|t| (t * 10.0).round() / 10.0);
    Observation {
        first_s: first,
        messages: match (&parsed.reply, first) {
            (Some(text), Some(t)) => vec![Message {
                t,
                text: text.clone(),
            }],
            _ => Vec::new(),
        },
        local: parsed.local.clone(),
        timed_out,
        ..Observation::default()
    }
}

/// The spool directory under `data_dir`.
pub fn spool_dir(data_dir: &Path) -> PathBuf {
    data_dir.join("voice-spool")
}

/// Whether files can be written to `spool` (a scratch file is made and removed).
pub fn writable(spool: &Path) -> io::Result<()> {
    let probe = spool.join(format!(".iris-probe-check-{}.tmp", std::process::id()));
    fs::write(&probe, b"")?;
    fs::remove_file(&probe)
}

#[cfg(test)]
mod tests {
    use super::*;
    use iris_core::scratch::Scratch;

    const FAST: Timing = Timing {
        poll: Duration::from_millis(2),
        grace: Duration::from_millis(2),
    };

    const ID: u64 = 1_700_000_000_123;

    #[test]
    fn the_journal_lines_of_a_hermes_reply_are_read() {
        let lines = [
            "09:15:01 test session",
            "09:15:02 event tool.started",
            "09:15:05 event run.completed",
            "09:15:05 test reply: [1700000000123] It is 9:15 in the morning.",
        ];
        let p = parse_journal(&lines, ID);
        assert_eq!(p.reply.as_deref(), Some("It is 9:15 in the morning."));
        assert_eq!(p.local, None);
        assert!(p.answered());
    }

    #[test]
    fn a_local_command_is_read() {
        let p = parse_journal(
            &["18:55:50 test: local time would run do_time, not run [1700000000123]"],
            ID,
        );
        assert_eq!(p.local.as_deref(), Some("time"));
        assert_eq!(p.reply, None);
        let bare = parse_journal(
            &["test: local lamp_on would run do_lamp, not run [1700000000123]"],
            ID,
        );
        assert_eq!(bare.local.as_deref(), Some("lamp_on"));
    }

    #[test]
    fn another_sessions_lines_are_not_this_ones_answer() {
        let lines = [
            "09:15:05 test reply: [1700000000001] a late answer to an earlier case",
            "09:15:06 test: local time would run do_time, not run [1700000000001]",
            "09:15:07 test reply: an answer from a relay with no ids",
            "09:15:08 test: local time would run do_time, not run",
            "09:15:09 error: URLError: <urlopen error refused>",
            "09:15:10 test reply: [17000000001234] a longer id that starts the same",
        ];
        let p = parse_journal(&lines, ID);
        assert_eq!(p, Parsed::default());
        assert!(!p.answered());
    }

    #[test]
    fn nothing_relevant_is_not_an_answer() {
        let p = parse_journal(&["10:00:00 test session", "10:00:00 event run.started"], ID);
        assert!(!p.answered());
    }

    #[test]
    fn the_session_file_has_exactly_the_test_keys() {
        let text = session_json("what's \"up\"?\nnow");
        let v: serde_json::Value = serde_json::from_str(&text).unwrap();
        let obj = v.as_object().unwrap();
        assert_eq!(obj.len(), 3);
        assert_eq!(obj["text"], "what's \"up\"?\nnow");
        assert_eq!(obj["test"], true);
        assert_eq!(obj["origin"], "wake");
    }

    #[test]
    fn a_session_is_written_atomically_under_its_name() {
        let dir = Scratch::new("probe-spool").unwrap();
        let ms = write_session(dir.path(), "hello", 1_700_000_000_123).unwrap();
        assert_eq!(ms, 1_700_000_000_123);
        let names = dir.names();
        assert_eq!(names, ["1700000000123.json"], "no temp file is left");
        let body = fs::read_to_string(dir.join("1700000000123.json")).unwrap();
        assert!(body.contains("\"test\": true"));
    }

    #[test]
    fn a_taken_name_moves_to_the_next_millisecond() {
        let dir = Scratch::new("probe-spool").unwrap();
        write_session(dir.path(), "a", 5).unwrap();
        assert_eq!(write_session(dir.path(), "b", 5).unwrap(), 6);
        assert_eq!(dir.names(), ["5.json", "6.json"]);
    }

    #[test]
    fn a_busy_spool_is_waited_for_and_given_up_on() {
        let dir = Scratch::new("probe-spool").unwrap();
        assert!(!busy(dir.path()));
        assert!(wait_idle(
            dir.path(),
            Duration::from_millis(50),
            Duration::from_millis(5)
        ));
        fs::write(dir.join(".pending"), "1").unwrap();
        assert!(busy(dir.path()));
        assert!(!wait_idle(
            dir.path(),
            Duration::from_millis(30),
            Duration::from_millis(5)
        ));
        fs::remove_file(dir.join(".pending")).unwrap();
        fs::write(dir.join(".speaking"), "").unwrap();
        assert!(busy(dir.path()));
    }

    fn voice_case() -> Case {
        crate::suite::parse("[[case]]\nid='t'\ndriver='voice'\ntext='the time'\n")
            .unwrap()
            .remove(0)
    }

    /// The id of the one session file in `dir`.
    fn session_id(dir: &Scratch) -> u64 {
        let names: Vec<String> = dir
            .names()
            .into_iter()
            .filter(|n| !n.starts_with('.'))
            .collect();
        assert_eq!(names.len(), 1, "{names:?}");
        names[0].trim_end_matches(".json").parse().unwrap()
    }

    /// A journal that answers each read with `lines(call number, id of the session file)`.
    fn scripted<'a>(
        dir: &'a Scratch,
        mut lines: impl FnMut(usize, u64) -> Vec<String> + 'a,
    ) -> impl FnMut(u64) -> Result<Vec<String>, String> + 'a {
        let mut calls = 0;
        move |_since| {
            calls += 1;
            Ok(lines(calls, session_id(dir)))
        }
    }

    #[test]
    fn a_case_writes_the_session_and_follows_the_journal() {
        let dir = Scratch::new("probe-spool").unwrap();
        let mut journal = scripted(&dir, |call, id| {
            if call < 2 {
                vec!["09:00:00 test session".to_owned()]
            } else {
                vec![
                    "09:00:01 event tool.started".to_owned(),
                    format!("09:00:01 test reply: [{}] a late answer", id - 1),
                    format!("09:00:02 test reply: [{id}] Nine o'clock"),
                ]
            }
        });
        let Asked::Done(obs) = ask(&voice_case(), dir.path(), &mut journal, FAST).unwrap() else {
            panic!("the case overlapped a real request");
        };
        assert_eq!(obs.messages.len(), 1);
        assert_eq!(obs.messages[0].text, "Nine o'clock");
        let names = dir.names();
        assert_eq!(names.len(), 1);
        assert!(names[0].ends_with(".json") && !names[0].starts_with('.'));
        let sent: serde_json::Value =
            serde_json::from_str(&fs::read_to_string(dir.join(&names[0])).unwrap()).unwrap();
        assert_eq!(sent["text"], "the time");
    }

    #[test]
    fn a_reply_to_an_earlier_session_is_not_the_cases_answer() {
        let dir = Scratch::new("probe-spool").unwrap();
        let mut case = voice_case();
        case.timeout_s = 0.05;
        let mut journal = scripted(&dir, |_, id| {
            vec![format!("09:00:02 test reply: [{}] too late", id - 1)]
        });
        let Asked::Done(obs) = ask(&case, dir.path(), &mut journal, FAST).unwrap() else {
            panic!("overlap");
        };
        assert!(obs.timed_out && obs.messages.is_empty() && obs.first_s.is_none());
    }

    #[test]
    fn a_real_request_during_the_case_skips_it() {
        let dir = Scratch::new("probe-spool").unwrap();
        let mut journal = scripted(&dir, |call, id| {
            // a real request starts, and is over again before the case ends
            if call == 1 {
                fs::write(dir.join(".pending"), "1").unwrap();
            } else {
                let _ = fs::remove_file(dir.join(".pending"));
            }
            vec![format!("09:00:02 test reply: [{id}] ok")]
        });
        let asked = ask(&voice_case(), dir.path(), &mut journal, FAST).unwrap();
        assert!(matches!(asked, Asked::Overlapped), "{asked:?}");
    }

    #[test]
    fn a_journal_failure_is_reported() {
        let dir = Scratch::new("probe-spool").unwrap();
        let mut journal = |_since: u64| Err("cannot run journalctl: nope".to_owned());
        let err = ask(&voice_case(), dir.path(), &mut journal, FAST).unwrap_err();
        assert!(err.contains("journalctl"));
    }
}
