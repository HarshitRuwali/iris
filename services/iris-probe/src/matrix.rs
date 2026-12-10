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
/// An event older than the question by more than this is a replay, not an answer.
const REPLAY_SLACK_MS: u64 = 2000;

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

/// Read a `/sync` response. `since_ms` is the question's send time: events stamped more than
/// two seconds before it are replays of older history and are left out.
pub fn parse_sync(reply: &Value, room: &str, iris: &str, since_ms: u64) -> Delta {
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
        if ts < since_ms.saturating_sub(REPLAY_SLACK_MS) {
            continue;
        }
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
        }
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
            if !self.seen_ids.insert(ev.event_id.clone()) {
                continue;
            }
            self.last_activity = Some(now);
            match &ev.replaces {
                Some(target) => {
                    self.edits += 1;
                    match self.texts.get_mut(target) {
                        Some(entry) => entry.1.clone_from(&ev.body),
                        None => {
                            // An edit of a message from before the question: not this case's.
                        }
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

/// Ask `case.text` in the probe room and collect Iris's answer.
pub fn ask(server: &Homeserver, config: &Config, case: &Case) -> Result<Observation, MatrixError> {
    let first = server.sync(None, 0)?;
    let mut since = first
        .get("next_batch")
        .and_then(Value::as_str)
        .ok_or_else(|| MatrixError("sync: no next_batch".to_owned()))?
        .to_owned();
    let sent_ms = now_ms();
    let started = Instant::now();
    server.send_text(
        &config.room_id,
        &format!("iris-probe-{sent_ms}"),
        &case.text,
    )?;
    let mut collector = Collector::new(case);
    loop {
        let now = started.elapsed().as_secs_f64();
        if collector.done(now) {
            return Ok(collector.observation(now));
        }
        let reply = match server.sync(Some(&since), POLL_MS) {
            Ok(reply) => reply,
            Err(e) if started.elapsed().as_secs_f64() < case.deadline_s() => {
                // A failed poll is retried until the case's time is up.
                let _ = e;
                std::thread::sleep(Duration::from_secs(2));
                continue;
            }
            Err(e) => return Err(e),
        };
        let now = started.elapsed().as_secs_f64();
        let delta = parse_sync(&reply, &config.room_id, &config.iris_user_id, sent_ms);
        if !delta.next_batch.is_empty() {
            since = delta.next_batch.clone();
        }
        collector.add(&delta, now);
    }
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
        let d = parse_sync(&reply, ROOM, IRIS, 9_000);
        assert_eq!(d.next_batch, "s2");
        assert!(d.typing);
        assert_eq!(d.events.len(), 2);
        assert_eq!(d.events[0].replaces, None);
        assert_eq!(d.events[1].replaces.as_deref(), Some("$a"));
        assert_eq!(d.events[1].body, "It is noon");
    }

    #[test]
    fn a_replayed_old_event_is_ignored() {
        let reply = response(
            vec![
                event("m.room.message", IRIS, "$old", 5_000, text("last night")),
                event("m.room.message", IRIS, "$edge", 8_100, text("just inside")),
                event("m.room.message", IRIS, "$new", 9_500, text("answer")),
            ],
            &[],
        );
        let d = parse_sync(&reply, ROOM, IRIS, 10_000);
        let ids: Vec<_> = d.events.iter().map(|e| e.event_id.as_str()).collect();
        assert_eq!(ids, ["$edge", "$new"]);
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
        let d = parse_sync(&reply, ROOM, IRIS, 9_000);
        assert_eq!(d.encrypted, 1);
        assert!(d.events.is_empty());
        let none = parse_sync(&json!({"next_batch": "s9"}), ROOM, IRIS, 0);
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
    fn an_edit_of_an_older_message_is_not_this_cases() {
        let c = case("");
        let mut col = Collector::new(&c);
        col.add(&delta(vec![msg("$e", Some("$before"), "late edit")]), 2.0);
        let o = col.observation(3.0);
        assert!(o.messages.is_empty());
        assert_eq!(o.edits, 1);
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

    /// A homeserver on a local port: answers `/sync` with a first batch, then with the
    /// reply, and records every request's head.
    fn fake_homeserver() -> (String, std::sync::mpsc::Receiver<String>) {
        use std::io::{Read, Write};
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let base = format!("http://{}", listener.local_addr().unwrap());
        let (tx, rx) = std::sync::mpsc::channel();
        std::thread::spawn(move || {
            let mut syncs = 0;
            for stream in listener.incoming() {
                let Ok(mut stream) = stream else { break };
                let mut buf = vec![0u8; 8192];
                let n = stream.read(&mut buf).unwrap_or(0);
                let head = String::from_utf8_lossy(&buf[..n]).into_owned();
                let first_line = head.lines().next().unwrap_or_default().to_owned();
                let _ = tx.send(head);
                let body = if first_line.contains("/sync") {
                    syncs += 1;
                    if syncs == 1 {
                        json!({"next_batch": "s1"}).to_string()
                    } else {
                        let now = now_ms();
                        response(
                            vec![event("m.room.message", IRIS, "$r", now, text("It is noon"))],
                            &[],
                        )
                        .to_string()
                    }
                } else {
                    json!({"event_id": "$sent"}).to_string()
                };
                let _ = write!(
                    stream,
                    "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                    body.len()
                );
            }
        });
        (base, rx)
    }

    #[test]
    fn a_question_is_sent_with_a_user_agent_and_the_answer_is_read() {
        let (base, requests) = fake_homeserver();
        let config = Config {
            homeserver: base,
            user_id: "@probe:example.org".to_owned(),
            access_token: "tok".to_owned(),
            device_id: String::new(),
            iris_user_id: IRIS.to_owned(),
            room_id: ROOM.to_owned(),
        };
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
