//! What iris-notify touches outside itself (`iris_notify_deps.py`), behind one trait so a
//! dry run can wrap it and a test can replace it.

use crate::config::Config;
use crate::core::{log, ANNOUNCE_MAX_CHARS};
use iris_core::paths::Env;
use iris_core::text::{lines, trim};
use iris_host::command::{self, Done};
use iris_host::speaker::{self, Diagnosis};
use iris_host::{announce, work};
use regex::Regex;
use serde_json::Value;
use std::cell::RefCell;
use std::io::Write;
use std::path::Path;
use std::sync::LazyLock;
use std::time::Duration;

const MATRIX_TIMEOUT: Duration = Duration::from_secs(130);
const MAIL_TIMEOUT: Duration = Duration::from_secs(60);
const JOURNAL_TIMEOUT: Duration = Duration::from_secs(40);
const SPEAKER_TIMEOUT: Duration = Duration::from_secs(5);

static ROOM_ID: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"^![\w.=+/-]+(:[\w.-]+(:\d+)?)?$").expect("a constant pattern"));

/// Every method answers a failure with a value, never an error.
pub trait Deps {
    fn now(&self) -> f64;
    fn presence(&self) -> Value;
    fn speak(&self, text: &str) -> bool;
    /// True when the post was sent, or queued by the gateway for a retry.
    fn matrix(&self, target: &str, text: &str) -> bool;
    fn notes_room(&self) -> Option<String>;
    fn work_room(&self) -> Option<String>;
    /// (exit status, stdout, stderr) of iris-mail, (127, "", reason) when it cannot run.
    fn mail(&self, args: &[&str]) -> (i32, String, String);
    fn digest(&self) -> Option<Value>;
    fn work_terms(&self) -> work::Terms;
    fn speaker(&self) -> Diagnosis;
    /// The unit's journal since `since` with lines matching `grep`; `None` when it fails.
    fn journal(&self, unit: &str, since: &str, grep: &str) -> Option<String>;
}

fn read_object(path: &Path) -> Option<Value> {
    let text = std::fs::read_to_string(path).ok()?;
    serde_json::from_str::<Value>(&text)
        .ok()
        .filter(Value::is_object)
}

/// The room id on the first line of `path`, or `None` when it is missing or not an id.
fn room_from_file(path: &Path) -> Option<String> {
    let text = std::fs::read_to_string(path).ok()?;
    let line = trim(lines(trim(&text)).first()?);
    ROOM_ID.is_match(line).then(|| line.to_owned())
}

pub struct Real<'a> {
    pub cfg: &'a Config,
    pub env: &'a Env,
}

impl Deps for Real<'_> {
    fn now(&self) -> f64 {
        iris_host::clock::system_now()
    }

    fn presence(&self) -> Value {
        read_object(&self.cfg.presence_file()).unwrap_or_else(|| Value::Object(Default::default()))
    }

    fn speak(&self, text: &str) -> bool {
        let length = text.chars().count();
        if trim(text).is_empty() || length > ANNOUNCE_MAX_CHARS {
            log("not spoken: empty or over the announcement limit");
            return false;
        }
        let ms = (self.now() * 1000.0) as u64;
        match announce::write(&self.cfg.spool(), text, ms) {
            Ok(path) => {
                let name = path.file_name().unwrap_or_default().to_string_lossy();
                log(&format!("announcement written: {name} ({length} chars)"));
                true
            }
            Err(e) => {
                log(&format!("spool write failed: {e}"));
                false
            }
        }
    }

    fn matrix(&self, target: &str, text: &str) -> bool {
        // The text goes on stdin, never in argv, and is posted as it is (--text-only).
        let argv = [
            self.cfg.matrix_bin.as_str(),
            "-q",
            "--to",
            target,
            "--text-only",
            "-",
        ];
        match command::run(&argv, Some(text), MATRIX_TIMEOUT) {
            Err(e) => {
                log(&format!("matrix post failed: {}", e.name()));
                false
            }
            Ok(Done {
                code: 0, stderr, ..
            }) => {
                if stderr.starts_with("queued:") {
                    log("matrix post queued by the gateway for a retry");
                }
                true
            }
            Ok(done) => {
                log(&format!(
                    "matrix post failed: iris-matrix-send exited {}",
                    done.code
                ));
                false
            }
        }
    }

    fn notes_room(&self) -> Option<String> {
        room_from_file(&self.cfg.data.join("voice-notes-room"))
    }

    /// The work room; `None` also when the file names the personal room.
    fn work_room(&self) -> Option<String> {
        let room = room_from_file(&self.cfg.data.join("work-room"))?;
        (Some(&room) != self.notes_room().as_ref()).then_some(room)
    }

    fn mail(&self, args: &[&str]) -> (i32, String, String) {
        let mut argv = vec![self.cfg.mail_bin.as_str()];
        argv.extend_from_slice(args);
        match command::run(&argv, None, MAIL_TIMEOUT) {
            Ok(done) => (done.code, done.stdout, done.stderr),
            Err(e) => (
                127,
                String::new(),
                format!("iris-mail could not run: {}", e.name()),
            ),
        }
    }

    fn digest(&self) -> Option<Value> {
        read_object(&self.cfg.digest_file())
    }

    fn work_terms(&self) -> work::Terms {
        work::load(&self.cfg.work_terms_file(), self.env, &mut |m| log(m))
    }

    fn speaker(&self) -> Diagnosis {
        speaker::diagnose(&self.cfg.sink, SPEAKER_TIMEOUT)
    }

    fn journal(&self, unit: &str, since: &str, grep: &str) -> Option<String> {
        let argv = [
            self.cfg.journalctl.as_str(),
            "--user",
            "-u",
            unit,
            "--since",
            since,
            "-o",
            "short-iso",
            "--no-pager",
            "-g",
            grep,
        ];
        let done = command::run(&argv, None, JOURNAL_TIMEOUT).ok()?;
        // journalctl --grep exits 1 when nothing matched: that is an empty answer.
        matches!(done.code, 0 | 1).then_some(done.stdout)
    }
}

/// A dry run: reads go through, the two outputs are printed.
pub struct Dry<'a> {
    pub real: &'a dyn Deps,
    pub out: RefCell<&'a mut dyn Write>,
}

impl Dry<'_> {
    pub fn say(&self, line: &str) {
        // A reader that went away is no reason to stop.
        let _ = writeln!(self.out.borrow_mut(), "{line}");
    }
}

impl Deps for Dry<'_> {
    fn now(&self) -> f64 {
        self.real.now()
    }

    fn presence(&self) -> Value {
        self.real.presence()
    }

    fn speak(&self, text: &str) -> bool {
        self.say(&format!("  would speak: {text}"));
        true
    }

    fn matrix(&self, target: &str, text: &str) -> bool {
        let work = self.real.work_room();
        let room = if work.is_some_and(|w| target == format!("matrix:{w}")) {
            "the work room"
        } else {
            "the personal room"
        };
        let found = lines(text);
        let mut found = found.iter();
        let first = found.next().copied().unwrap_or_default();
        self.say(&format!("  would post to {room}: {first}"));
        for line in found {
            self.say(&format!("      {line}"));
        }
        true
    }

    fn notes_room(&self) -> Option<String> {
        self.real.notes_room()
    }

    fn work_room(&self) -> Option<String> {
        self.real.work_room()
    }

    fn mail(&self, args: &[&str]) -> (i32, String, String) {
        self.real.mail(args)
    }

    fn digest(&self) -> Option<Value> {
        self.real.digest()
    }

    fn work_terms(&self) -> work::Terms {
        self.real.work_terms()
    }

    fn speaker(&self) -> Diagnosis {
        self.real.speaker()
    }

    fn journal(&self, unit: &str, since: &str, grep: &str) -> Option<String> {
        self.real.journal(unit, since, grep)
    }
}
