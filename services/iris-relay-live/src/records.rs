//! What the relay writes for other programs: the outcome of each session `iris-judge` passed on,
//! the recent conversation for it, and the store of repaired requests the recogniser can later
//! learn from. All local, private files; a failure is logged and never reaches a request.

use std::collections::{HashSet, VecDeque};
use std::path::{Path, PathBuf};
use std::sync::mpsc::{channel, Sender};
use std::sync::{Arc, Mutex};

use iris_intents::transport_or_volume;
use serde_json::{json, Value};

use crate::clock::{lock, log, spawn, Clock};
use crate::config::Stores;
use crate::fault::io_kind;
use crate::files;
use crate::request::{Ended, Music, Req};
use crate::text::clip;

/// The benchmark's record of what became of what `iris-judge` passed on.
pub struct Outcomes {
    dir: PathBuf,
    clock: Arc<dyn Clock>,
}

impl Outcomes {
    pub fn new(dir: PathBuf, clock: Arc<dyn Clock>) -> Outcomes {
        Outcomes { dir, clock }
    }

    /// Append the outcome of `req` when it is a judged session.
    pub fn note(&self, req: &Req, outcome: &str) {
        if !req.judged {
            return;
        }
        let line = json!({
            "heard_ms": req.heard_ms,
            "mode": req.judge_mode,
            "outcome": outcome,
            "at": (self.clock.now() * 1000.0) as u64,
        });
        let written = files::private_dir(&self.dir)
            .and_then(|()| files::append(&self.dir.join("outcomes.jsonl"), &line.to_string()));
        if let Err(e) = written {
            log(&format!("judge outcome not written ({})", io_kind(&e)));
        }
    }
}

/// One finished exchange: when, his words, her reply.
#[derive(Clone, Debug, PartialEq)]
pub struct Exchange {
    pub at: f64,
    /// `""` for an announcement.
    pub said: String,
    pub reply: String,
}

/// The recent conversation, exported so `iris-judge` knows he is talking with her.
pub struct Dialog {
    file: PathBuf,
    clock: Arc<dyn Clock>,
    waiting: Mutex<(Option<Vec<Exchange>>, bool)>,
    failed: Mutex<HashSet<&'static str>>,
}

/// An exchange counts as recent this long.
pub const RECENT_S: f64 = 900.0;
/// Exchanges exported at most, and characters of each side.
const EXPORTED: usize = 12;
const EXPORT_CHARS: usize = 300;

impl Dialog {
    pub fn new(file: PathBuf, clock: Arc<dyn Clock>) -> Arc<Dialog> {
        Arc::new(Dialog {
            file,
            clock,
            waiting: Mutex::new((None, false)),
            failed: Mutex::new(HashSet::new()),
        })
    }

    /// Hand the exchanges to a writer thread. Only the newest snapshot waits.
    pub fn publish(self: &Arc<Self>, exchanges: Vec<Exchange>) {
        let mut waiting = lock(&self.waiting);
        waiting.0 = Some(exchanges);
        if !std::mem::replace(&mut waiting.1, true) {
            let mine = Arc::clone(self);
            spawn("dialog", move || mine.write_all());
        }
    }

    fn write_all(&self) {
        loop {
            let next = {
                let mut waiting = lock(&self.waiting);
                waiting.1 = waiting.0.is_some();
                waiting.0.take()
            };
            let Some(exchanges) = next else {
                return;
            };
            self.write(&exchanges);
        }
    }

    fn write(&self, exchanges: &[Exchange]) {
        let now = self.clock.now();
        let recent: Vec<&Exchange> = exchanges
            .iter()
            .filter(|e| e.at >= now - RECENT_S)
            .collect();
        let newest = &recent[recent.len().saturating_sub(EXPORTED)..];
        let shown: Vec<Value> = newest
            .iter()
            .map(|e| {
                json!({
                    "at": (e.at * 1000.0).round() / 1000.0,
                    "said": clip(&e.said, EXPORT_CHARS),
                    "reply": clip(&e.reply, EXPORT_CHARS),
                })
            })
            .collect();
        let body = json!({"updated": now as u64, "exchanges": shown}).to_string();
        let dir = self.file.parent().unwrap_or(Path::new("."));
        let written = files::private_dir(dir)
            .and_then(|()| iris_core::atomic::write_private(&self.file, body.as_bytes()));
        if let Err(e) = written {
            let kind = io_kind(&e);
            if lock(&self.failed).insert(kind) {
                log(&format!("dialog file not written ({kind})"));
            }
        }
    }
}

/// How a request was repaired and what it was taken for.
#[derive(Clone, Debug)]
pub struct Repair {
    /// `alias`, `repair`, `ask`, `acted` or `do`.
    pub how: &'static str,
    pub understood: String,
    pub intent: String,
    /// The words that may stand as the recording's transcript, `""` for none.
    pub label: String,
}

/// Whose voice a recording is, asked by the writer thread.
pub type Voice = Box<dyn FnOnce() -> (Option<bool>, Option<f64>) + Send>;

enum Entry {
    Record {
        line: Value,
        wav: Option<PathBuf>,
        voice: Voice,
    },
    Amend(Value),
}

struct Recent {
    heard_ms: u64,
    at: f64,
    intent: String,
}

/// The store of repaired requests: his own voice only, with the recording beside each record.
pub struct Repairs {
    clock: Arc<dyn Clock>,
    undo_s: f64,
    stores: Stores,
    writer: Mutex<Option<Sender<Entry>>>,
    recent: Mutex<VecDeque<Recent>>,
}

/// Whether `text` is a short "stop", "no", "undo" or "don't ...".
fn is_undo(text: &str) -> bool {
    let lowered = text.to_lowercase().replace('’', "'");
    let words: Vec<&str> = lowered
        .split(|c: char| !(c.is_ascii_lowercase() || c == '\''))
        .filter(|w| !w.is_empty())
        .collect();
    let undo = [
        "stop", "no", "undo", "dont", "don't", "wait", "cancel", "nope", "not",
    ];
    words.len() <= 4 && words.first().is_some_and(|w| undo.contains(w))
}

impl Repairs {
    pub fn new(stores: Stores, undo_s: f64, clock: Arc<dyn Clock>) -> Repairs {
        Repairs {
            clock,
            undo_s,
            stores,
            writer: Mutex::new(None),
            recent: Mutex::new(VecDeque::new()),
        }
    }

    /// Queue an entry; the writer thread starts with the first.
    fn submit(&self, entry: Entry) {
        let mut writer = lock(&self.writer);
        let tx = writer.get_or_insert_with(|| {
            let (tx, rx) = channel();
            let mut store = Store::new(self.stores.clone());
            spawn("repairs", move || {
                for entry in rx {
                    store.write(entry);
                }
            });
            tx
        });
        let _ = tx.send(entry);
    }

    /// Record one repair and how the request ended. Never waits.
    pub fn note(
        &self,
        req: &Req,
        repair: &Repair,
        ended: Ended,
        music: Music,
        score: Option<f64>,
        voice: Voice,
    ) {
        let arrived = if req.at > 0.0 {
            req.at
        } else {
            self.clock.now()
        };
        let heard_ms = if req.heard_ms > 0 {
            req.heard_ms
        } else {
            (arrived * 1000.0) as u64
        };
        let ran = matches!(ended, Ended::Ran | Ended::Confirmed);
        let outcome = match ended {
            Ended::Ran => "ran",
            Ended::Confirmed => "confirmed",
            Ended::Refused => "refused",
            Ended::NoAnswer => "no_answer",
            Ended::Failed => "failed",
        };
        let line = json!({
            "heard_ms": heard_ms,
            "wav": "",
            "heard": req.text,
            "understood": repair.understood,
            "label_text": repair.label,
            "intent": repair.intent,
            "how": repair.how,
            "outcome": outcome,
            "music": music.as_str(),
            "voice_score": score.map(thousandths),
            "origin": req.origin.as_str(),
            "label_ok": ran && !repair.label.is_empty(),
        });
        // queued before it can be corrected: the one writer takes the entries in order
        self.submit(Entry::Record {
            line,
            wav: req.wav.clone(),
            voice,
        });
        if ran {
            let mut recent = lock(&self.recent);
            recent.push_back(Recent {
                heard_ms,
                at: self.clock.now(),
                intent: repair.intent.clone(),
            });
            if recent.len() > 12 {
                recent.pop_front();
            }
        }
    }

    /// A session of his arrived: soon after a repair that ran, a "no" or another command of the
    /// same family corrects it.
    pub fn observe(&self, text: &str, intent: Option<&str>) {
        let now = self.clock.now();
        let undo = is_undo(text);
        let other = |ran: &str| {
            intent.is_some_and(|i| {
                !ran.is_empty() && i != ran && transport_or_volume(ran) == transport_or_volume(i)
            })
        };
        let mut recent = lock(&self.recent);
        recent.retain(|r| now - r.at <= self.undo_s);
        let mut left = VecDeque::new();
        for entry in recent.drain(..) {
            if !(undo || other(&entry.intent)) {
                left.push_back(entry);
                continue;
            }
            self.submit(Entry::Amend(json!({
                "heard_ms": entry.heard_ms,
                "amend": true,
                "outcome": "corrected",
                "label_ok": false,
                "by": if undo { "undo" } else { "other command" },
            })));
        }
        *recent = left;
    }
}

fn thousandths(score: f64) -> f64 {
    (score * 1000.0).round() / 1000.0
}

/// The writer thread's side of the store.
struct Store {
    stores: Stores,
    written: VecDeque<u64>,
    failed: HashSet<&'static str>,
    /// Bytes of recordings, counted once.
    audio: Option<u64>,
}

impl Store {
    fn new(stores: Stores) -> Store {
        Store {
            stores,
            written: VecDeque::new(),
            failed: HashSet::new(),
            audio: None,
        }
    }

    fn fail(&mut self, what: &'static str, e: &std::io::Error) {
        if self.failed.insert(what) {
            log(&format!("repairs: {what} failed ({})", io_kind(e)));
        }
    }

    fn write(&mut self, entry: Entry) {
        if self.stores.corpus_pause.exists() {
            return;
        }
        let (mut line, wav) = match entry {
            Entry::Amend(line) => (line, None),
            Entry::Record {
                mut line,
                wav,
                voice,
            } => {
                let (his, score) = voice();
                if his != Some(true) {
                    return; // only his voice is kept, and only when that is known
                }
                if let Some(score) = score {
                    line["voice_score"] = json!(thousandths(score));
                }
                (line, wav)
            }
        };
        let id = line["heard_ms"].as_u64().unwrap_or(0);
        let amends = line.get("amend").is_some();
        if amends && !self.written.contains(&id) {
            return; // its record was never written
        }
        if let Err(e) = files::private_dir(&self.stores.repairs) {
            return self.fail("folder", &e);
        }
        if let Some(name) = wav.and_then(|w| self.copy(&w, id)) {
            line["wav"] = json!(name);
        }
        let file = self.stores.repairs.join("repairs.jsonl");
        match files::append(&file, &line.to_string()) {
            Err(e) => self.fail("write", &e),
            Ok(()) if !amends => {
                self.written.push_back(id);
                if self.written.len() > 256 {
                    self.written.pop_front();
                }
            }
            Ok(()) => {}
        }
    }

    /// Copy the recording into the store; its name there, `None` when it is gone, the store is
    /// full or the copy failed.
    fn copy(&mut self, wav: &Path, id: u64) -> Option<String> {
        let name = format!("{id}.wav");
        let dest = self.stores.repairs.join(&name);
        if dest.exists() {
            return Some(name);
        }
        let bytes = std::fs::read(wav).ok()?;
        let size = bytes.len() as u64;
        let used = *self
            .audio
            .get_or_insert_with(|| audio_in(&self.stores.repairs));
        if used + size > self.stores.repairs_max_bytes {
            if self.failed.insert("cap") {
                log("repairs: audio cap reached, no more recordings are copied");
            }
            return None;
        }
        if let Err(e) = iris_core::atomic::write_private(&dest, &bytes) {
            self.fail("copy", &e);
            return None;
        }
        self.audio = Some(used + size);
        Some(name)
    }
}

/// The bytes of the recordings in `dir`.
fn audio_in(dir: &Path) -> u64 {
    let files = std::fs::read_dir(dir).into_iter().flatten().flatten();
    files
        .filter(|f| f.path().extension().is_some_and(|e| e == "wav"))
        .filter_map(|f| f.metadata().ok())
        .map(|m| m.len())
        .sum()
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::clock::fake::FakeClock;
    use iris_core::scratch::Scratch;
    use iris_intents::Origin;

    fn lines_of(dir: &Scratch) -> Vec<Value> {
        let text = std::fs::read_to_string(dir.join("repairs/repairs.jsonl")).unwrap_or_default();
        text.lines()
            .map(|l| serde_json::from_str(l).expect("json"))
            .collect()
    }

    #[test]
    fn a_store_keeps_only_his_voice_and_amends_only_what_it_wrote() {
        let dir = Scratch::new("repairs").expect("scratch");
        let root = dir.join("repairs").to_string_lossy().into_owned();
        let pause = dir.join("paused").to_string_lossy().into_owned();
        let pairs = [
            ("IRIS_REPAIR_LOG_DIR", root.as_str()),
            ("CORPUS_PAUSE_FILE", &pause),
        ];
        let mut store = Store::new(crate::config::tests::config(&dir, &pairs).stores);
        let wav = dir.join("a.wav");
        std::fs::write(&wav, b"RIFF").expect("write");
        let record = |id: u64, his: Option<bool>| Entry::Record {
            line: json!({"heard_ms": id, "wav": ""}),
            wav: Some(wav.clone()),
            voice: Box::new(move || (his, Some(0.51234))),
        };
        store.write(record(1, Some(true)));
        store.write(record(2, Some(false)));
        store.write(record(3, None));
        store.write(Entry::Amend(json!({"heard_ms": 1, "amend": true})));
        store.write(Entry::Amend(json!({"heard_ms": 2, "amend": true})));
        std::fs::write(&pause, "").expect("write");
        store.write(record(4, Some(true)));
        let lines = lines_of(&dir);
        assert_eq!(lines.len(), 2, "{lines:?}");
        assert_eq!(
            lines[0],
            json!({"heard_ms": 1, "wav": "1.wav", "voice_score": 0.512})
        );
        assert!(dir.join("repairs/1.wav").exists() && !dir.join("repairs/2.wav").exists());
    }

    #[test]
    fn a_no_soon_after_a_repair_corrects_it() {
        let dir = Scratch::new("undo").expect("scratch");
        let root = dir.join("repairs").to_string_lossy().into_owned();
        let config = crate::config::tests::config(&dir, &[("IRIS_REPAIR_LOG_DIR", &root)]);
        let clock = FakeClock::at(50.0);
        let repairs = Repairs::new(config.stores, 8.0, clock.clone());
        let repair = Repair {
            how: "do",
            understood: "next song".into(),
            intent: "next".into(),
            label: String::new(),
        };
        for heard_ms in [1, 2, 3] {
            let req = Req {
                heard_ms,
                ..Req::new("necks song", Origin::Wake, 50.0)
            };
            let voice: Voice = Box::new(|| (Some(true), None));
            repairs.note(&req, &repair, Ended::Ran, Music::Playing, None, voice);
            match heard_ms {
                1 => repairs.observe("no, not that", None),
                2 => repairs.observe("volume up", Some("volume_up")),
                _ => repairs.observe("previous", Some("previous")),
            }
        }
        clock.forward(9.0);
        repairs.observe("stop", None);
        drop(lock(&repairs.writer).take());
        let done = |l: &[Value]| l.iter().filter(|l| l.get("amend").is_some()).count();
        for _ in 0..200 {
            if done(&lines_of(&dir)) >= 3 {
                break;
            }
            std::thread::sleep(std::time::Duration::from_millis(10));
        }
        let lines = lines_of(&dir);
        let by: Vec<&str> = lines.iter().filter_map(|l| l["by"].as_str()).collect();
        assert_eq!(by, ["undo", "other command", "other command"], "{lines:?}");
    }

    #[test]
    fn the_conversation_is_exported_private_and_recent_only() {
        use std::os::unix::fs::PermissionsExt;
        let dir = Scratch::new("dialog").expect("scratch");
        let clock = FakeClock::at(5000.0);
        let dialog = Dialog::new(dir.join("j/dialog.json"), clock);
        let say = |at: f64, said: &str| Exchange {
            at,
            said: said.to_string(),
            reply: "x".repeat(400),
        };
        dialog.write(&[say(4000.0, "old"), say(4990.123456, "new")]);
        let file = dir.join("j/dialog.json");
        let data: Value = serde_json::from_slice(&std::fs::read(&file).unwrap()).unwrap();
        assert_eq!(data["exchanges"].as_array().map(Vec::len), Some(1));
        assert_eq!(data["exchanges"][0]["at"], json!(4990.123));
        assert_eq!(
            data["exchanges"][0]["reply"].as_str().map(str::len),
            Some(300)
        );
        assert_eq!(file.metadata().unwrap().permissions().mode() & 0o777, 0o600);
    }
}
