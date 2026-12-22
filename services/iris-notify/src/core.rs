//! The shared parts (`iris_notify_core.py`): notices, the state file and where a notice goes.
//! [`route`] is the routing and nothing else decides.

use crate::config::Config;
use crate::deps::Deps;
use iris_core::atomic::{lock_file, private_dir};
use iris_core::text::{is_space, python_int};
use iris_pyjson::py::Py;
use iris_pyjson::truthy;
use serde_json::{Map, Value};
use std::fs::File;
use std::io;
use std::path::Path;

pub const SPEAK: &str = "speak";
pub const MATRIX: &str = "matrix";
pub const WORK: &str = "work";
pub const DROP: &str = "drop";
pub const ANNOUNCE_MAX_CHARS: usize = 300;
const PRESENCE_STALE_S: f64 = 6.0 * 3600.0;
const EXPIRE_S: f64 = 6.0 * 3600.0;
const MAX_TRIES: i64 = 40;

/// The journal line: `HH:MM:SS <message>` on stderr.
pub fn log(message: &str) {
    let t = crate::when::at(iris_host::clock::system_now());
    iris_core::log::write_line(
        &mut io::stderr(),
        &format!("{:02}:{:02}:{:02} {message}", t.hour, t.minute, t.second),
    )
    .ok();
}

/// One thing to tell him. `work` notices are never spoken and never reach the personal room.
#[derive(Debug, Clone, Default)]
pub struct Notice {
    pub kind: String,
    pub text: String,
    pub key: String,
    pub work: bool,
    pub created: f64,
    pub tries: i64,
}

impl Notice {
    pub fn new(kind: &str, text: String) -> Notice {
        Notice {
            kind: kind.to_owned(),
            text,
            ..Notice::default()
        }
    }

    pub fn keyed(kind: &str, text: String, key: &str) -> Notice {
        Notice {
            key: key.to_owned(),
            ..Notice::new(kind, text)
        }
    }

    fn speakable(&self) -> bool {
        self.kind == "meeting" || self.kind == "alert"
    }

    fn to_value(&self) -> Value {
        serde_json::json!({
            "kind": self.kind, "text": self.text, "key": self.key,
            "work": self.work, "created": self.created, "tries": self.tries,
        })
    }

    fn from_value(value: &Value) -> Option<Notice> {
        let text = |key: &str| value.get(key).and_then(Value::as_str).map(str::to_owned);
        Some(Notice {
            kind: text("kind")?,
            text: text("text")?,
            key: text("key").unwrap_or_default(),
            work: value.get("work").is_some_and(truthy),
            created: value.get("created").and_then(Value::as_f64).unwrap_or(0.0),
            tries: value.get("tries").and_then(Value::as_i64).unwrap_or(0),
        })
    }
}

/// The object under `key`, made (or remade) when it is not one.
pub fn object<'a>(map: &'a mut Map<String, Value>, key: &str) -> &'a mut Map<String, Value> {
    let slot = map.entry(key).or_insert(Value::Null);
    if !slot.is_object() {
        *slot = Value::Object(Map::new());
    }
    match slot {
        Value::Object(inner) => inner,
        _ => unreachable!("just made an object"),
    }
}

/// notify-state.json: one object, one section per source plus the outbox.
#[derive(Debug, Clone, Default)]
pub struct State {
    pub data: Map<String, Value>,
}

impl State {
    pub fn load(path: &Path) -> State {
        let data = std::fs::read_to_string(path)
            .ok()
            .and_then(|t| serde_json::from_str::<Value>(&t).ok());
        match data {
            Some(Value::Object(data)) => State { data },
            _ => State::default(),
        }
    }

    pub fn section(&mut self, name: &str) -> &mut Map<String, Value> {
        object(&mut self.data, name)
    }

    pub fn queue_len(&self) -> usize {
        self.data
            .get("queue")
            .and_then(Value::as_array)
            .map_or(0, Vec::len)
    }

    /// `json.dumps(data, indent=1, sort_keys=True)` and a newline.
    pub fn render(&self) -> String {
        // The map is sorted by key, which is `sort_keys`.
        let mut text = Py::from(&Value::Object(self.data.clone())).dumps(Some(1));
        text.push('\n');
        text
    }

    pub fn save(&self, path: &Path) -> io::Result<()> {
        if let Some(dir) = path.parent() {
            private_dir(dir)?;
        }
        iris_core::atomic::write_private(path, self.render().as_bytes())
    }
}

/// The exclusive lock of a tick (`flock`, the one the Python takes); `None` when it is held.
pub fn lock(path: &Path) -> io::Result<Option<File>> {
    if let Some(dir) = path.parent() {
        private_dir(dir)?;
    }
    lock_file(path, false)
}

/// True when the time of day `now` (hour, minute) is in [start, end), which may cross midnight.
pub fn in_quiet(now: (u32, u32), start: (u32, u32), end: (u32, u32)) -> bool {
    if start == end {
        false
    } else if start < end {
        start <= now && now < end
    } else {
        now >= start || now < end
    }
}

/// `float(value)`.
fn float(value: &Value) -> Option<f64> {
    match value {
        Value::Number(n) => n.as_f64(),
        Value::Bool(b) => Some(f64::from(u8::from(*b))),
        Value::String(s) => iris_core::text::trim(s)
            .parse()
            .ok()
            .or_else(|| python_int(s).map(|n| n as f64)),
        _ => None,
    }
}

/// (state, last voice) from presence.json: "home", "away" or "unknown".
pub fn presence_of(raw: &Value, now: f64) -> (&'static str, Option<f64>) {
    let (Some(state), Some(checked)) = (raw.get("state"), raw.get("checked").and_then(float))
    else {
        return ("unknown", None);
    };
    let voice = raw.get("last_voice").filter(|v| truthy(v)).and_then(float);
    let state = match state.as_str() {
        Some("home") if now - checked <= PRESENCE_STALE_S => "home",
        Some("away") if now - checked <= PRESENCE_STALE_S => "away",
        _ => "unknown",
    };
    (state, voice)
}

/// (target, reason) for one notice. Pure; `time` is the local (hour, minute).
pub fn route(
    notice: &Notice,
    cfg: &Config,
    presence: &str,
    voice: Option<f64>,
    now: f64,
    time: (u32, u32),
) -> (&'static str, &'static str) {
    if notice.work {
        return (WORK, "work content");
    }
    if !notice.speakable() {
        return (MATRIX, "Matrix-only kind");
    }
    if !cfg.speak {
        return (MATRIX, "speaking is off");
    }
    if in_quiet(time, cfg.quiet_from, cfg.quiet_to) {
        return (MATRIX, "quiet hours");
    }
    match presence {
        "home" => (SPEAK, "home"),
        "away" => (MATRIX, "away"),
        _ if voice.is_some_and(|v| now - v <= cfg.unknown_voice_s as f64) => {
            (SPEAK, "unknown, his voice was heard recently")
        }
        _ => (MATRIX, "unknown, no recent voice"),
    }
}

fn sentence(text: &str) -> String {
    let mut text = text
        .split(is_space)
        .filter(|w| !w.is_empty())
        .collect::<Vec<_>>()
        .join(" ");
    if !text.is_empty() && !text.ends_with(['.', '!', '?']) {
        text.push('.');
    }
    text
}

/// (announcement, used): the first `used` texts as sentences in at most 300 characters.
pub fn merge_spoken(texts: &[&str]) -> (String, usize) {
    let mut parts: Vec<String> = Vec::new();
    let mut length = 0;
    for text in texts {
        let part = sentence(text);
        let longer = length + usize::from(!parts.is_empty()) + part.chars().count();
        if longer > ANNOUNCE_MAX_CHARS {
            break;
        }
        length = longer;
        parts.push(part);
    }
    match (parts.is_empty(), texts.first()) {
        (true, Some(first)) => {
            let cut: String = sentence(first)
                .chars()
                .take(ANNOUNCE_MAX_CHARS - 1)
                .collect();
            let cut = cut.rsplit_once(' ').map_or(cut.as_str(), |(a, _)| a);
            (
                format!("{}.", cut.trim_end_matches(['.', ',', ';', ':'])),
                1,
            )
        }
        _ => (parts.join(" "), parts.len()),
    }
}

/// What happened to one notice.
pub type Action = (&'static str, String, &'static str);

fn post(notice: &Notice, target: &str, deps: &dyn Deps) -> bool {
    if target == WORK {
        let Some(room) = deps.work_room() else {
            log(&format!(
                "work notice ({}) dropped: no work room",
                notice.kind
            ));
            return true;
        };
        return deps.matrix(&format!("matrix:{room}"), &notice.text);
    }
    match deps.notes_room() {
        Some(room) => deps.matrix(&format!("matrix:{room}"), &notice.text),
        None => deps.matrix("matrix", &notice.text),
    }
}

struct Delivery<'a> {
    now: f64,
    cfg: &'a Config,
    deps: &'a dyn Deps,
    out: Vec<Action>,
}

impl Delivery<'_> {
    /// Post one notice. True when it is finished (sent, or given up on).
    fn deliver(&mut self, notice: &mut Notice, target: &'static str, why: &'static str) -> bool {
        if post(notice, target, self.deps) {
            self.out.push((target, notice.kind.clone(), why));
            return true;
        }
        notice.tries += 1;
        if self.now - notice.created > EXPIRE_S || notice.tries >= MAX_TRIES {
            log(&format!(
                "giving up on a {} notice after {} failed posts",
                notice.kind, notice.tries
            ));
            self.out
                .push((DROP, notice.kind.clone(), "the Matrix post kept failing"));
            return true;
        }
        self.out
            .push(("retry", notice.kind.clone(), "the Matrix post failed"));
        false
    }

    /// True when a notice held past HOLD_S was posted instead of spoken.
    fn post_if_held(&mut self, notice: &mut Notice) -> bool {
        let held = self.now - notice.created > self.cfg.hold_s as f64;
        if held && self.deliver(notice, MATRIX, "held too long") {
            return true;
        }
        self.out
            .push(("hold", notice.kind.clone(), "one announcement per gap"));
        false
    }

    /// Say the notices to be spoken as one announcement once the gap is over; returns the
    /// ones that must wait.
    fn speak_batch(&mut self, mut spoken: Vec<Notice>, state: &mut State) -> Vec<Notice> {
        if spoken.is_empty() {
            return spoken;
        }
        let last = state.data.get("last_spoken").and_then(Value::as_f64);
        if self.now - last.unwrap_or(0.0) < self.cfg.speak_gap_s as f64 {
            spoken.retain_mut(|n| !self.post_if_held(n));
            return spoken;
        }
        let texts: Vec<&str> = spoken.iter().map(|n| n.text.as_str()).collect();
        let (text, used) = merge_spoken(&texts);
        if !self.deps.speak(&text) {
            self.out
                .push(("retry", spoken[0].kind.clone(), "the spool write failed"));
            return spoken;
        }
        state.data.insert("last_spoken".into(), self.now.into());
        for notice in spoken.drain(..used.min(spoken.len())) {
            self.out.push((SPEAK, notice.kind, "spoken"));
        }
        spoken
    }
}

/// Add `new` to the outbox and deliver what can be delivered now.
pub fn flush(state: &mut State, new: Vec<Notice>, cfg: &Config, deps: &dyn Deps) -> Vec<Action> {
    let now = deps.now();
    let t = crate::when::at(now);
    let mut queue: Vec<Notice> = state
        .data
        .get("queue")
        .and_then(Value::as_array)
        .map(|q| q.iter().filter_map(Notice::from_value).collect())
        .unwrap_or_default();
    queue.extend(new.into_iter().map(|mut n| {
        if n.created == 0.0 {
            n.created = now;
        }
        n
    }));
    let (presence, voice) = presence_of(&deps.presence(), now);
    let mut delivery = Delivery {
        now,
        cfg,
        deps,
        out: Vec::new(),
    };
    let (mut keep, mut spoken) = (Vec::new(), Vec::new());
    for mut notice in queue {
        let (target, why) = route(&notice, cfg, presence, voice, now, (t.hour, t.minute));
        if target == SPEAK {
            spoken.push(notice);
        } else if !delivery.deliver(&mut notice, target, why) {
            keep.push(notice);
        }
    }
    keep.extend(delivery.speak_batch(spoken, state));
    let queue: Vec<Value> = keep.iter().map(Notice::to_value).collect();
    state.data.insert("queue".into(), queue.into());
    delivery.out
}

#[cfg(test)]
mod tests {
    use super::{in_quiet, merge_spoken, presence_of, route, Notice, State};
    use crate::config::Config;

    #[test]
    fn quiet_hours_cross_midnight() {
        let (from, to) = ((23, 30), (8, 0));
        assert!(in_quiet((23, 30), from, to) && in_quiet((0, 0), from, to));
        assert!(!in_quiet((8, 0), from, to) && !in_quiet((23, 29), from, to));
        assert!(!in_quiet((1, 0), (1, 0), (1, 0)));
    }

    #[test]
    fn each_routing_rule_in_order() {
        let cfg = Config::new(&Default::default(), "/h".as_ref());
        let alert = Notice::new("alert", "a".into());
        let noon = (12, 0);
        let mut work = alert.clone();
        work.work = true;
        assert_eq!(route(&work, &cfg, "home", None, 0.0, noon).0, "work");
        let wrap = Notice::new("wrap", "w".into());
        assert_eq!(route(&wrap, &cfg, "home", None, 0.0, noon).0, "matrix");
        assert_eq!(
            route(&alert, &cfg, "home", None, 0.0, (2, 0)).1,
            "quiet hours"
        );
        assert_eq!(route(&alert, &cfg, "home", None, 0.0, noon).0, "speak");
        assert_eq!(
            route(&alert, &cfg, "away", Some(0.0), 0.0, noon).0,
            "matrix"
        );
        let heard = route(&alert, &cfg, "unknown", Some(100.0), 7300.0, noon);
        assert_eq!(heard.0, "speak");
        let old = route(&alert, &cfg, "unknown", Some(100.0), 7301.0, noon);
        assert_eq!(old.0, "matrix");
    }

    #[test]
    fn a_stale_presence_is_unknown_and_keeps_the_voice() {
        let raw = serde_json::json!({"state": "home", "checked": 100.0, "last_voice": 90});
        assert_eq!(presence_of(&raw, 200.0), ("home", Some(90.0)));
        assert_eq!(presence_of(&raw, 100_000.0), ("unknown", Some(90.0)));
        assert_eq!(presence_of(&serde_json::json!({}), 0.0), ("unknown", None));
    }

    #[test]
    fn sentences_are_merged_up_to_the_limit() {
        assert_eq!(merge_spoken(&[" a  b", "c!"]), ("a b. c!".into(), 2));
        let long = "word ".repeat(100);
        let (text, used) = merge_spoken(&[&long, "x"]);
        assert_eq!(used, 1);
        assert!(text.ends_with("word.") && text.len() <= 300);
    }

    #[test]
    fn the_state_is_written_as_json_dumps_writes_it() {
        let mut state = State::default();
        state.section("b").insert("é".into(), 1.5.into());
        state.data.insert("a".into(), serde_json::json!([]));
        assert_eq!(
            state.render(),
            "{\n \"a\": [],\n \"b\": {\n  \"\\u00e9\": 1.5\n }\n}\n"
        );
    }
}
