//! The Matrix driver: ask Iris a question as a person in a room and watch what comes back.
//!
//! The account is a dedicated non-admin one, read from a credentials file that is never
//! printed. Every request carries a `User-Agent`, because the homeserver sits behind a proxy
//! that refuses clients without one.

use crate::eval::{later_hit, Message, Observation};
use crate::suite::Case;
use serde::Deserialize;
use serde_json::{json, Value};
use std::collections::HashMap;
use std::fmt;
use std::os::unix::fs::PermissionsExt;
use std::path::Path;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

/// Seconds of a long poll.
const POLL_MS: u64 = 5000;
/// The longest wait, after a case timed out, for Iris to go quiet.
const SETTLE_CAP: Duration = Duration::from_secs(300);
/// The pause after a failed poll.
const RETRY_PAUSE: Duration = Duration::from_secs(2);
/// How far the homeserver's clock may run behind this machine's before an answer looks older
/// than its question.
const CLOCK_SLACK_MS: u64 = 5000;

/// The credentials file.
#[derive(Clone, Deserialize)]
pub struct Config {
    /// The homeserver base URL.
    pub homeserver: String,
    /// The probe account.
    pub user_id: String,
    /// Its access token. Never printed.
    pub access_token: String,
    /// Its device.
    #[serde(default)]
    pub device_id: String,
    /// The account Iris answers as.
    pub iris_user_id: String,
    /// The probe room.
    pub room_id: String,
}

impl fmt::Debug for Config {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("Config")
            .field("homeserver", &self.homeserver)
            .field("user_id", &self.user_id)
            .field("device_id", &self.device_id)
            .field("access_token", &"<redacted>")
            .field("room_id", &self.room_id)
            .finish_non_exhaustive()
    }
}

/// What went wrong talking to the homeserver. Never holds the token.
#[derive(Debug)]
pub struct MatrixError(pub String);

impl fmt::Display for MatrixError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.0)
    }
}

impl std::error::Error for MatrixError {}

/// The file's problems: `Err` when it cannot be read or parsed, and whether its mode is private.
pub fn read_config(path: &Path) -> Result<(Config, bool), MatrixError> {
    let text = std::fs::read_to_string(path)
        .map_err(|e| MatrixError(format!("cannot read {}: {e}", path.display())))?;
    let config: Config = serde_json::from_str(&text).map_err(|e| {
        MatrixError(format!(
            "{} is not the credentials file (homeserver, user_id, access_token, iris_user_id, room_id): {e}",
            path.display()
        ))
    })?;
    for (name, value) in [
        ("homeserver", &config.homeserver),
        ("user_id", &config.user_id),
        ("access_token", &config.access_token),
        ("iris_user_id", &config.iris_user_id),
        ("room_id", &config.room_id),
    ] {
        if value.trim().is_empty() {
            return Err(MatrixError(format!("{}: {name} is empty", path.display())));
        }
    }
    let mode = std::fs::metadata(path)
        .map(|m| m.permissions().mode())
        .map_err(|e| MatrixError(format!("cannot stat {}: {e}", path.display())))?;
    Ok((config, mode & 0o077 == 0))
}

/// The credentials, refusing a file other users can read.
pub fn load_config(path: &Path) -> Result<Config, MatrixError> {
    let (config, private) = read_config(path)?;
    if !private {
        return Err(MatrixError(format!(
            "{} holds an access token and must be mode 0600 (chmod 600)",
            path.display()
        )));
    }
    Ok(config)
}

fn encode(part: &str) -> String {
    let mut out = String::new();
    for b in part.bytes() {
        if b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_' | b'.' | b'~') {
            out.push(char::from(b));
        } else {
            out.push_str(&format!("%{b:02X}"));
        }
    }
    out
}

/// The homeserver, over HTTP.
pub struct Homeserver {
    agent: ureq::Agent,
    base: String,
    token: String,
    agent_name: String,
}

impl Homeserver {
    /// A client for the account in `config`.
    pub fn new(config: &Config) -> Homeserver {
        let agent: ureq::Agent = ureq::Agent::config_builder()
            .http_status_as_error(false)
            .timeout_global(Some(Duration::from_secs(60)))
            .build()
            .into();
        Homeserver {
            agent,
            base: config.homeserver.trim_end_matches('/').to_owned(),
            token: config.access_token.clone(),
            agent_name: format!("iris-probe/{}", env!("CARGO_PKG_VERSION")),
        }
    }

    fn finish(
        &self,
        what: &str,
        result: Result<ureq::http::Response<ureq::Body>, ureq::Error>,
    ) -> Result<Value, MatrixError> {
        let mut reply = result.map_err(|e| MatrixError(format!("{what}: {e}")))?;
        let status = reply.status().as_u16();
        let text = reply
            .body_mut()
            .read_to_string()
            .map_err(|e| MatrixError(format!("{what}: reading the reply: {e}")))?;
        if !(200..300).contains(&status) {
            let detail: String = text.chars().take(160).collect();
            return Err(MatrixError(format!("{what}: HTTP {status} {detail}")));
        }
        serde_json::from_str(&text).map_err(|e| MatrixError(format!("{what}: not JSON: {e}")))
    }

    fn get(&self, what: &str, path: &str) -> Result<Value, MatrixError> {
        let result = self
            .agent
            .get(&format!("{}{path}", self.base))
            .header("User-Agent", &self.agent_name)
            .header("Authorization", &format!("Bearer {}", self.token))
            .call();
        self.finish(what, result)
    }

    fn put(&self, what: &str, path: &str, body: &Value) -> Result<Value, MatrixError> {
        let result = self
            .agent
            .put(&format!("{}{path}", self.base))
            .header("User-Agent", &self.agent_name)
            .header("Authorization", &format!("Bearer {}", self.token))
            .header("Content-Type", "application/json")
            .send(body.to_string().as_bytes());
        self.finish(what, result)
    }

    /// `/sync`, with a filter that keeps the timeline of the rooms short.
    pub fn sync(&self, since: Option<&str>, timeout_ms: u64) -> Result<Value, MatrixError> {
        let filter = json!({"room": {"timeline": {"limit": 50}}, "presence": {"types": []}});
        let mut path = format!(
            "/_matrix/client/v3/sync?timeout={timeout_ms}&filter={}",
            encode(&filter.to_string())
        );
        if let Some(since) = since {
            path.push_str("&since=");
            path.push_str(&encode(since));
        }
        self.get("sync", &path)
    }

    /// Send a plain text message to `room`.
    pub fn send_text(&self, room: &str, txn: &str, text: &str) -> Result<(), MatrixError> {
        let path = format!(
            "/_matrix/client/v3/rooms/{}/send/m.room.message/{}",
            encode(room),
            encode(txn)
        );
        self.put("send", &path, &json!({"msgtype": "m.text", "body": text}))
            .map(|_| ())
    }

    /// Who has joined `room`.
    pub fn joined(&self, room: &str) -> Result<Vec<String>, MatrixError> {
        let path = format!("/_matrix/client/v3/rooms/{}/joined_members", encode(room));
        let reply = self.get("joined_members", &path)?;
        Ok(reply
            .get("joined")
            .and_then(Value::as_object)
            .map(|m| m.keys().cloned().collect())
            .unwrap_or_default())
    }

    /// The account the token belongs to.
    pub fn whoami(&self) -> Result<String, MatrixError> {
        let reply = self.get("whoami", "/_matrix/client/v3/account/whoami")?;
        Ok(reply
            .get("user_id")
            .and_then(Value::as_str)
            .unwrap_or_default()
            .to_owned())
    }
}

/// One message event from Iris.
#[derive(Clone, Debug, PartialEq)]
pub struct Seen {
    /// The event id (the first of a message; the edit's own for an edit).
    pub event_id: String,
    /// When the server stamped it.
    pub ts_ms: u64,
    /// The event this one replaces, for an edit.
    pub replaces: Option<String>,
    /// The text; for an edit, the new text.
    pub body: String,
}

/// What one `/sync` response says about Iris in the room.
#[derive(Clone, Debug, Default, PartialEq)]
pub struct Delta {
    /// The token for the next call.
    pub next_batch: String,
    /// Messages and edits from Iris, in order, without replays.
    pub events: Vec<Seen>,
    /// Iris was shown typing.
    pub typing: bool,
    /// Encrypted events from Iris.
    pub encrypted: usize,
}

/// Read a `/sync` response. Nothing is filtered by time here: the `since` token should leave
/// out everything before the question, and the collector drops what a stale token lets
/// through (a homeserver can answer a repeated initial sync from a cache).
pub fn parse_sync(reply: &Value, room: &str, iris: &str) -> Delta {
    let mut delta = Delta {
        next_batch: reply
            .get("next_batch")
            .and_then(Value::as_str)
            .unwrap_or_default()
            .to_owned(),
        ..Delta::default()
    };
    let Some(joined) = reply.pointer("/rooms/join").and_then(|j| j.get(room)) else {
        return delta;
    };
    let empty = Vec::new();
    let ephemeral = joined
        .pointer("/ephemeral/events")
        .and_then(Value::as_array)
        .unwrap_or(&empty);
    for ev in ephemeral {
        let ids = ev
            .pointer("/content/user_ids")
            .and_then(Value::as_array)
            .unwrap_or(&empty);
        if ev.get("type").and_then(Value::as_str) == Some("m.typing")
            && ids.iter().any(|id| id.as_str() == Some(iris))
        {
            delta.typing = true;
        }
    }
    let timeline = joined
        .pointer("/timeline/events")
        .and_then(Value::as_array)
        .unwrap_or(&empty);
    for ev in timeline {
        if ev.get("sender").and_then(Value::as_str) != Some(iris) {
            continue;
        }
        let ts = ev
            .get("origin_server_ts")
            .and_then(Value::as_u64)
            .unwrap_or(0);
        match ev.get("type").and_then(Value::as_str) {
            Some("m.room.encrypted") => delta.encrypted += 1,
            Some("m.room.message") => {
                let content = ev.get("content").cloned().unwrap_or(Value::Null);
                let new_content = content.get("m.new_content");
                let body = new_content
                    .unwrap_or(&content)
                    .get("body")
                    .and_then(Value::as_str)
                    .unwrap_or_default()
                    .to_owned();
                let replaces = content
                    .get("m.relates_to")
                    .filter(|r| r.get("rel_type").and_then(Value::as_str) == Some("m.replace"))
                    .and_then(|r| r.get("event_id"))
                    .and_then(Value::as_str)
                    .map(str::to_owned);
                delta.events.push(Seen {
                    event_id: ev
                        .get("event_id")
                        .and_then(Value::as_str)
                        .unwrap_or_default()
                        .to_owned(),
                    ts_ms: ts,
                    replaces,
                    body,
                });
            }
            _ => {}
        }
    }
    delta
}

/// Gathers a case's answer from the deltas of successive syncs, and says when it is over.
pub struct Collector {
    quiet_s: f64,
    deadline_s: f64,
    case: Case,
    order: Vec<String>,
    texts: HashMap<String, (f64, String)>,
    edits: usize,
    typing: bool,
    encrypted: usize,
    last_activity: Option<f64>,
    seen_ids: std::collections::HashSet<String>,
    asked_ms: u64,
}

impl Collector {
    /// A collector for `case`.
    pub fn new(case: &Case) -> Collector {
        Collector {
            quiet_s: case.quiet_s,
            deadline_s: case.deadline_s(),
            case: case.clone(),
            order: Vec::new(),
            texts: HashMap::new(),
            edits: 0,
            typing: false,
            encrypted: 0,
            last_activity: None,
            seen_ids: std::collections::HashSet::new(),
            asked_ms: 0,
        }
    }

    /// The question was sent at `ms` (milliseconds since the epoch, this machine's clock). A
    /// message from more than `CLOCK_SLACK_MS` before that is an earlier case's answer, which a
    /// stale sync token delivered again, and is not this case's.
    pub fn asked_at(mut self, ms: u64) -> Collector {
        self.asked_ms = ms;
        self
    }

    /// Take a delta that was received `now` seconds after the question.
    pub fn add(&mut self, delta: &Delta, now: f64) {
        if delta.typing {
            self.typing = true;
            self.last_activity = Some(now);
        }
        if delta.encrypted > 0 {
            self.encrypted += delta.encrypted;
            self.last_activity = Some(now);
        }
        for ev in &delta.events {
            if ev.ts_ms.saturating_add(CLOCK_SLACK_MS) < self.asked_ms {
                continue;
            }
            if !self.seen_ids.insert(ev.event_id.clone()) {
                continue;
            }
            self.last_activity = Some(now);
            match &ev.replaces {
                Some(target) => {
                    // An edit of a message from before the case (a late reply to an earlier
                    // question) is not this case's: it is neither counted nor shown.
                    if let Some(entry) = self.texts.get_mut(target) {
                        self.edits += 1;
                        entry.1.clone_from(&ev.body);
                    }
                }
                None => {
                    self.order.push(ev.event_id.clone());
                    self.texts
                        .insert(ev.event_id.clone(), (now, ev.body.clone()));
                }
            }
        }
    }

    fn messages(&self) -> Vec<Message> {
        self.order
            .iter()
            .filter_map(|id| self.texts.get(id))
            .map(|(t, text)| Message {
                t: (*t * 10.0).round() / 10.0,
                text: text.clone(),
            })
            .collect()
    }

    /// Whether the case is over at `now` seconds.
    pub fn done(&self, now: f64) -> bool {
        if now >= self.deadline_s {
            return true;
        }
        let Some(last) = self.last_activity else {
            return false;
        };
        if self.order.is_empty() {
            return false;
        }
        if let Some(later) = &self.case.later {
            if later_hit(&self.messages(), later).is_none() && now < later.within_s + 5.0 {
                return false;
            }
        }
        now - last > self.quiet_s
    }

    /// What was seen, as of `now`.
    pub fn observation(&self, now: f64) -> Observation {
        let messages = self.messages();
        Observation {
            first_s: messages.first().map(|m| m.t),
            messages,
            edits: self.edits,
            typing: self.typing,
            encrypted: self.encrypted,
            timed_out: now >= self.deadline_s,
            ..Observation::default()
        }
    }
}

fn now_ms() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| u64::try_from(d.as_millis()).unwrap_or(u64::MAX))
        .unwrap_or(0)
}

/// One long poll of the room from `since`, which moves on to the response's `next_batch`.
fn poll(server: &Homeserver, config: &Config, since: &mut String) -> Result<Delta, MatrixError> {
    let reply = server.sync(Some(since), POLL_MS)?;
    let delta = parse_sync(&reply, &config.room_id, &config.iris_user_id);
    if !delta.next_batch.is_empty() {
        since.clone_from(&delta.next_batch);
    }
    Ok(delta)
}

/// Poll until Iris has shown no activity (a message, an edit, typing) for `quiet`, or until
/// `cap` has passed. A case that timed out may still have a reply on the way; the next
/// question must not be asked before it has come, or it would be read as the answer to that
/// one.
fn settle(
    next: &mut dyn FnMut() -> Result<Delta, MatrixError>,
    quiet: Duration,
    cap: Duration,
    pause: Duration,
) {
    let started = Instant::now();
    let mut last = Instant::now();
    while last.elapsed() < quiet && started.elapsed() < cap {
        match next() {
            Ok(delta) => {
                if delta.typing || delta.encrypted > 0 || !delta.events.is_empty() {
                    last = Instant::now();
                }
            }
            Err(_) => std::thread::sleep(pause),
        }
    }
}

/// Ask `case.text` in the probe room and collect Iris's answer. A case that timed out is
/// followed by a wait for Iris to go quiet, so a late reply is not the next case's answer.
pub fn ask(server: &Homeserver, config: &Config, case: &Case) -> Result<Observation, MatrixError> {
    let first = server.sync(None, 0)?;
    let mut since = first
        .get("next_batch")
        .and_then(Value::as_str)
        .ok_or_else(|| MatrixError("sync: no next_batch".to_owned()))?
        .to_owned();
    let started = Instant::now();
    let asked_ms = now_ms();
    server.send_text(
        &config.room_id,
        &format!("iris-probe-{}", now_ms()),
        &case.text,
    )?;
    let mut collector = Collector::new(case).asked_at(asked_ms);
    let observed = loop {
        let now = started.elapsed().as_secs_f64();
        if collector.done(now) {
            break collector.observation(now);
        }
        match poll(server, config, &mut since) {
            Ok(delta) => collector.add(&delta, started.elapsed().as_secs_f64()),
            Err(_) if started.elapsed().as_secs_f64() < case.deadline_s() => {
                // A failed poll is retried until the case's time is up.
                std::thread::sleep(RETRY_PAUSE);
            }
            // The time is up: what was collected is the answer.
            Err(_) => break collector.observation(started.elapsed().as_secs_f64()),
        }
    };
    if observed.timed_out {
        let quiet = Duration::from_secs_f64(case.quiet_s);
        settle(
            &mut || poll(server, config, &mut since),
            quiet,
            SETTLE_CAP,
            RETRY_PAUSE,
        );
    }
    Ok(observed)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::suite::parse;

    const ROOM: &str = "!probe:example.org";
    const IRIS: &str = "@iris:example.org";

    fn event(kind: &str, sender: &str, id: &str, ts: u64, content: Value) -> Value {
        json!({"type": kind, "sender": sender, "event_id": id, "origin_server_ts": ts, "content": content})
    }

    fn response(timeline: Vec<Value>, typing: &[&str]) -> Value {
        json!({
            "next_batch": "s2",
            "rooms": {"join": {ROOM: {
                "timeline": {"events": timeline},
                "ephemeral": {"events": [{"type": "m.typing", "content": {"user_ids": typing}}]}
            }}}
        })
    }

    fn text(body: &str) -> Value {
        json!({"msgtype": "m.text", "body": body})
    }

    fn edit(target: &str, body: &str) -> Value {
        json!({
            "msgtype": "m.text",
            "body": format!("* {body}"),
            "m.new_content": {"msgtype": "m.text", "body": body},
            "m.relates_to": {"rel_type": "m.replace", "event_id": target}
        })
    }

    fn case(extra: &str) -> Case {
        parse(&format!(
            "[[case]]\nid='c'\ndriver='matrix'\ntext='x'\n{extra}\n"
        ))
        .unwrap()
        .remove(0)
    }

    #[test]
    fn a_reply_an_edit_and_typing_are_read() {
        let reply = response(
            vec![
                event("m.room.message", IRIS, "$a", 10_000, text("Thinking")),
                event(
                    "m.room.message",
                    IRIS,
                    "$b",
                    10_500,
                    edit("$a", "It is noon"),
                ),
                event(
                    "m.room.message",
                    "@someone:example.org",
                    "$c",
                    10_600,
                    text("hi"),
                ),
            ],
            &[IRIS],
        );
        let d = parse_sync(&reply, ROOM, IRIS);
        assert_eq!(d.next_batch, "s2");
        assert!(d.typing);
        assert_eq!(d.events.len(), 2);
        assert_eq!(d.events[0].replaces, None);
        assert_eq!(d.events[1].replaces.as_deref(), Some("$a"));
        assert_eq!(d.events[1].body, "It is noon");
    }

    #[test]
    fn events_are_not_filtered_by_the_local_clock() {
        // a probe box whose clock runs far ahead of the homeserver's still sees every answer
        let reply = response(
            vec![event("m.room.message", IRIS, "$a", 5_000, text("answer"))],
            &[],
        );
        let d = parse_sync(&reply, ROOM, IRIS);
        assert_eq!(d.events.len(), 1);
    }

    #[test]
    fn encrypted_events_are_counted_and_other_rooms_ignored() {
        let mut reply = response(
            vec![event("m.room.encrypted", IRIS, "$e", 10_000, json!({}))],
            &[],
        );
        reply["rooms"]["join"]["!other:example.org"] = json!({"timeline": {"events": [
            event("m.room.message", IRIS, "$z", 10_000, text("elsewhere"))
        ]}});
        let d = parse_sync(&reply, ROOM, IRIS);
        assert_eq!(d.encrypted, 1);
        assert!(d.events.is_empty());
        let none = parse_sync(&json!({"next_batch": "s9"}), ROOM, IRIS);
        assert_eq!(none.next_batch, "s9");
    }

    fn delta(events: Vec<Seen>) -> Delta {
        Delta {
            next_batch: "n".to_owned(),
            events,
            ..Delta::default()
        }
    }

    fn msg(id: &str, replaces: Option<&str>, body: &str) -> Seen {
        Seen {
            event_id: id.to_owned(),
            ts_ms: 1,
            replaces: replaces.map(str::to_owned),
            body: body.to_owned(),
        }
    }

    #[test]
    fn messages_and_edits_are_counted_apart_and_the_last_edit_wins() {
        let c = case("");
        let mut col = Collector::new(&c);
        col.add(&delta(vec![msg("$a", None, "Thin")]), 3.0);
        col.add(&delta(vec![msg("$e1", Some("$a"), "Thinking")]), 4.0);
        col.add(&delta(vec![msg("$e2", Some("$a"), "Final answer")]), 5.0);
        let o = col.observation(6.0);
        assert_eq!(o.messages.len(), 1);
        assert_eq!(o.edits, 2);
        assert_eq!(o.messages[0].text, "Final answer");
        assert_eq!(o.first_s, Some(3.0));
    }

    #[test]
    fn the_same_event_twice_counts_once() {
        let c = case("");
        let mut col = Collector::new(&c);
        col.add(&delta(vec![msg("$a", None, "x")]), 3.0);
        col.add(&delta(vec![msg("$a", None, "x")]), 8.0);
        assert_eq!(col.observation(9.0).messages.len(), 1);
    }

    #[test]
    fn the_case_ends_after_the_quiet_time_and_typing_extends_it() {
        let c = case("quiet_s=10");
        let mut col = Collector::new(&c);
        assert!(!col.done(5.0), "no answer yet");
        col.add(&delta(vec![msg("$a", None, "x")]), 5.0);
        assert!(!col.done(14.0));
        col.add(
            &Delta {
                typing: true,
                ..Delta::default()
            },
            14.0,
        );
        assert!(!col.done(23.0), "typing at 14 s resets the quiet time");
        assert!(col.done(24.5));
    }

    #[test]
    fn a_silent_case_ends_at_its_deadline() {
        let c = case("timeout_s=30");
        let col = Collector::new(&c);
        assert!(!col.done(29.0));
        assert!(col.done(30.0));
        assert!(col.observation(30.0).timed_out);
    }

    #[test]
    fn a_pending_later_message_holds_the_case_open() {
        let c = case("quiet_s=10\nexpect_later={regex='time.s up', within_s=120}");
        let mut col = Collector::new(&c);
        col.add(&delta(vec![msg("$a", None, "Set")]), 3.0);
        assert!(!col.done(60.0), "quiet but the reminder is still due");
        col.add(&delta(vec![msg("$b", None, "Time's up")]), 125.0);
        assert!(!col.done(130.0));
        assert!(col.done(136.0));
        let mut late = Collector::new(&c);
        late.add(&delta(vec![msg("$a", None, "Set")]), 3.0);
        assert!(late.done(125.0), "gives up after within_s plus slack");
    }

    #[test]
    fn an_answer_older_than_the_question_is_not_this_cases() {
        let c = case("");
        let mut col = Collector::new(&c).asked_at(100_000);
        let mut old = msg("$old", None, "It's 14:42");
        old.ts_ms = 74_000;
        let mut skewed = msg("$skew", None, "Paris");
        skewed.ts_ms = 97_000;
        col.add(&delta(vec![old]), 0.8);
        assert!(
            col.observation(1.0).messages.is_empty(),
            "26 s before the question"
        );
        assert!(!col.done(30.0), "a replayed answer is no activity");
        col.add(&delta(vec![skewed]), 5.0);
        let o = col.observation(6.0);
        assert_eq!(
            o.messages.len(),
            1,
            "3 s of clock skew is still this case's"
        );
        assert_eq!(o.first_s, Some(5.0));
    }

    #[test]
    fn an_edit_of_an_older_message_is_not_this_cases() {
        let c = case("");
        let mut col = Collector::new(&c);
        col.add(&delta(vec![msg("$e", Some("$before"), "late edit")]), 2.0);
        let o = col.observation(3.0);
        assert!(o.messages.is_empty());
        assert_eq!(o.edits, 0, "an edit of an earlier message is not counted");
    }

    #[test]
    fn the_debug_form_of_the_config_hides_the_token() {
        let cfg = Config {
            homeserver: "https://matrix.example.org".to_owned(),
            user_id: "@probe:example.org".to_owned(),
            access_token: "secret-token-value".to_owned(),
            device_id: String::new(),
            iris_user_id: IRIS.to_owned(),
            room_id: ROOM.to_owned(),
        };
        let shown = format!("{cfg:?}");
        assert!(!shown.contains("secret-token-value"));
    }

    /// One answer of the scripted homeserver: wait `delay_ms`, then reply with `status`.
    type Step = (u64, u16, Value);

    /// A homeserver that answers the n-th `/sync` with the n-th step (the last one repeats)
    /// and every other request with an event id. The flag is set when step `flag_at` is served;
    /// the receiver gets the head of every request.
    fn scripted_homeserver(
        steps: Vec<Step>,
        flag_at: usize,
    ) -> (
        String,
        std::sync::Arc<std::sync::atomic::AtomicBool>,
        std::sync::mpsc::Receiver<String>,
    ) {
        use std::io::{Read, Write};
        use std::sync::atomic::Ordering;
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let base = format!("http://{}", listener.local_addr().unwrap());
        let flag = std::sync::Arc::new(std::sync::atomic::AtomicBool::new(false));
        let seen = std::sync::Arc::clone(&flag);
        let (tx, rx) = std::sync::mpsc::channel();
        std::thread::spawn(move || {
            let mut syncs = 0;
            for stream in listener.incoming() {
                let Ok(mut stream) = stream else { break };
                // the head, and the body the head announces: replying before it has all
                // arrived resets the connection under the client
                let mut got = Vec::new();
                let mut buf = [0u8; 4096];
                while let Ok(n) = stream.read(&mut buf) {
                    if n == 0 {
                        break;
                    }
                    got.extend_from_slice(&buf[..n]);
                    let text = String::from_utf8_lossy(&got).to_lowercase();
                    let Some(end) = text.find("\r\n\r\n") else {
                        continue;
                    };
                    let want = text[..end]
                        .lines()
                        .find_map(|l| l.strip_prefix("content-length: "))
                        .and_then(|n| n.trim().parse::<usize>().ok())
                        .unwrap_or(0);
                    if got.len() >= end + 4 + want {
                        break;
                    }
                }
                let head = String::from_utf8_lossy(&got).into_owned();
                let _ = tx.send(head.clone());
                let (status, body) = if head.lines().next().unwrap_or_default().contains("/sync") {
                    let (delay, status, body) = steps[syncs.min(steps.len() - 1)].clone();
                    if syncs == flag_at {
                        seen.store(true, Ordering::SeqCst);
                    }
                    syncs += 1;
                    std::thread::sleep(Duration::from_millis(delay));
                    (status, body)
                } else {
                    (200, json!({"event_id": "$sent"}))
                };
                let body = body.to_string();
                let _ = write!(
                    stream,
                    "HTTP/1.1 {status} X\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                    body.len()
                );
            }
        });
        (base, flag, rx)
    }

    /// The step in which Iris says "It is noon".
    fn answer(id: &str, ts: u64) -> Step {
        let noon = event("m.room.message", IRIS, id, ts, text("It is noon"));
        (0, 200, response(vec![noon], &[]))
    }

    fn config_for(base: String) -> Config {
        Config {
            homeserver: base,
            user_id: "@probe:example.org".to_owned(),
            access_token: "tok".to_owned(),
            device_id: String::new(),
            iris_user_id: IRIS.to_owned(),
            room_id: ROOM.to_owned(),
        }
    }

    #[test]
    fn a_case_that_timed_out_waits_for_iris_to_go_quiet() {
        let mut steps: Vec<Step> = vec![(0, 200, json!({"next_batch": "s1"}))];
        steps.extend((0..12).map(|_| (100, 200, response(vec![], &[]))));
        // the reply to the question arrives after the case gave up
        steps.push((
            100,
            200,
            response(
                vec![event(
                    "m.room.message",
                    IRIS,
                    "$late",
                    1,
                    text("late answer"),
                )],
                &[],
            ),
        ));
        steps.push((100, 200, response(vec![], &[])));
        let late_at = steps.len() - 2;
        let (base, late_served, _) = scripted_homeserver(steps, late_at);
        let config = config_for(base);
        let server = Homeserver::new(&config);
        let c = case("quiet_s=0.5\ntimeout_s=1");
        let began = Instant::now();
        let obs = ask(&server, &config, &c).unwrap();
        assert!(obs.timed_out && obs.messages.is_empty(), "{obs:?}");
        assert!(
            late_served.load(std::sync::atomic::Ordering::SeqCst),
            "returned before the late reply was read"
        );
        assert!(
            began.elapsed() >= Duration::from_millis(1700),
            "did not stay quiet for quiet_s after the late reply: {:?}",
            began.elapsed()
        );
    }

    #[test]
    fn a_failed_poll_at_the_deadline_returns_what_was_collected() {
        let steps: Vec<Step> = vec![
            (0, 200, json!({"next_batch": "s1"})),
            answer("$a", now_ms()),
            (1300, 500, json!({"errcode": "M_UNKNOWN"})),
            (0, 200, response(vec![], &[])),
        ];
        let (base, _, _) = scripted_homeserver(steps, usize::MAX);
        let config = config_for(base);
        let server = Homeserver::new(&config);
        let c = case("quiet_s=0.3\ntimeout_s=1");
        let obs = ask(&server, &config, &c).expect("the collected answer is kept");
        assert_eq!(obs.messages.len(), 1);
        assert_eq!(obs.messages[0].text, "It is noon");
    }

    #[test]
    fn settling_ends_after_the_quiet_time_or_the_cap() {
        let mut calls = 0;
        let mut next = || {
            calls += 1;
            std::thread::sleep(Duration::from_millis(20));
            Ok(if calls <= 3 {
                delta(vec![msg("$x", None, "late")])
            } else {
                Delta::default()
            })
        };
        let began = Instant::now();
        settle(
            &mut next,
            Duration::from_millis(100),
            Duration::from_secs(5),
            Duration::ZERO,
        );
        assert!(
            calls >= 8 && began.elapsed() < Duration::from_secs(2),
            "{calls}"
        );
        let mut busy = || {
            std::thread::sleep(Duration::from_millis(20));
            Ok(delta(vec![msg("$y", None, "again")]))
        };
        let began = Instant::now();
        settle(
            &mut busy,
            Duration::from_millis(100),
            Duration::from_millis(300),
            Duration::ZERO,
        );
        assert!(
            began.elapsed() < Duration::from_secs(1),
            "the cap did not hold"
        );
    }

    #[test]
    fn a_question_is_sent_with_a_user_agent_and_the_answer_is_read() {
        let steps: Vec<Step> = vec![
            (0, 200, json!({"next_batch": "s1"})),
            answer("$r", now_ms()),
        ];
        let (base, _, requests) = scripted_homeserver(steps, usize::MAX);
        let config = config_for(base);
        let server = Homeserver::new(&config);
        let c = case("quiet_s=0.05\ntimeout_s=20");
        let obs = ask(&server, &config, &c).unwrap();
        assert_eq!(obs.messages.len(), 1);
        assert_eq!(obs.messages[0].text, "It is noon");
        let heads: Vec<String> = requests.try_iter().collect();
        assert!(heads.len() >= 3, "sync, send, sync");
        assert!(heads[0].contains("/_matrix/client/v3/sync?timeout=0"));
        assert!(heads[1].starts_with(
            "PUT /_matrix/client/v3/rooms/%21probe%3Aexample.org/send/m.room.message/"
        ));
        for head in &heads {
            let lower = head.to_lowercase();
            assert!(lower.contains("user-agent: iris-probe/"), "{head}");
            assert!(lower.contains("authorization: bearer tok"));
        }
    }

    #[test]
    fn urls_are_encoded() {
        assert_eq!(encode("!a:b.example"), "%21a%3Ab.example");
        assert_eq!(encode("s1_2-3"), "s1_2-3");
    }
}
