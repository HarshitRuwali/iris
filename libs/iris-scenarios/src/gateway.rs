//! The fake agent gateway: the runs API the relay talks to over HTTP.
//!
//! The scenario scripts a list of runs. A `POST /v1/runs` claims the first unclaimed script
//! whose `match` text is in the request's `input` (a script with no `match` takes any), and
//! the run gets the id `run-<n>`, `n` being the script's place in the list, so ids never
//! depend on timing. Then:
//!
//! - `GET /v1/runs/<id>/events` streams the script's events as server-sent events, each after
//!   its own `delay_ms`, and ends with the close (or a broken stream with `truncate`);
//! - `GET /v1/runs/<id>` answers the script's statuses in turn, the last one for ever (by
//!   default one `completed` answer whose output is every streamed `delta` joined);
//! - `POST /v1/runs/<id>/stop` and `POST /v1/runs/<id>/approval` answer their scripted status.
//!
//! A start with no script left answers 503 and is recorded as `unscripted`, so a scenario that
//! forgot a run fails loudly. Every request is recorded on the lane `gateway:<id>`.

use std::sync::{Arc, Mutex, PoisonError};

use serde_json::{json, Value};

use crate::error::{Error, Result};
use crate::http::{Chunk, Gate, Reply, Request};
use crate::jv::{arr, as_obj, opt_bool, opt_obj, opt_str, opt_u64, unknown_keys, Obj};
use crate::normalise::Normaliser;
use crate::recorder::Recorder;

/// The key the relay sends; the sandbox's env file holds the same.
pub const API_KEY: &str = "sandbox-key";

/// How a run's start is answered.
#[derive(Clone, Debug, PartialEq)]
pub enum Start {
    /// The run id, at once.
    Ok,
    /// This HTTP status and an error body.
    Status(u16),
    /// The run id after this many milliseconds.
    Delay(u64),
    /// The connection closes with no answer.
    Drop,
}

/// One event of a run's stream.
#[derive(Clone, Debug)]
pub struct ScriptEvent {
    /// Milliseconds to wait before it is sent.
    pub delay_ms: u64,
    /// The event object, or the raw line when `raw` is set.
    pub event: Value,
    /// Send `event` (a string) as it is, with no `data:` framing.
    pub raw: bool,
    /// Hold the stream here until an approval answer for the run arrives (`{"wait_for":
    /// "approval"}` in a script): the run waits for him, as a real one does.
    pub gate: bool,
}

/// One answer to `GET /v1/runs/<id>`.
#[derive(Clone, Debug)]
pub struct StatusAnswer {
    /// The status word (`running`, `completed`, `failed`, ...).
    pub status: String,
    /// The run's output, when it has one.
    pub output: Option<String>,
}

/// The script of one run.
#[derive(Clone, Debug)]
pub struct RunScript {
    /// Text the request's `input` must contain; `None` takes any request.
    pub matching: Option<String>,
    /// How the start is answered.
    pub start: Start,
    /// The stream.
    pub events: Vec<ScriptEvent>,
    /// Milliseconds the stream stays open after its last event.
    pub linger_ms: u64,
    /// End the stream broken rather than clean.
    pub truncate: bool,
    /// The statuses `GET /v1/runs/<id>` answers in turn.
    pub statuses: Vec<StatusAnswer>,
    /// The HTTP statuses of the approval answers, in turn; the last repeats (200 if none).
    pub approval: Vec<u16>,
    /// The HTTP status of a stop (200 by default).
    pub stop: u16,
}

const RUN_KEYS: &[&str] = &[
    "match",
    "start",
    "events",
    "linger_ms",
    "truncate",
    "status",
    "approval",
    "stop",
];

impl RunScript {
    /// Read a run script from its JSON.
    pub fn parse(value: &Value) -> Result<RunScript> {
        let o = as_obj(value, "gateway run")?;
        unknown_keys(o, RUN_KEYS, "gateway run")?;
        let events = arr(o, "events")?
            .iter()
            .map(parse_event)
            .collect::<Result<Vec<_>>>()?;
        let statuses = arr(o, "status")?
            .iter()
            .map(parse_status)
            .collect::<Result<Vec<_>>>()?;
        Ok(RunScript {
            matching: opt_str(o, "match")?,
            start: parse_start(opt_obj(o, "start")?)?,
            linger_ms: opt_u64(o, "linger_ms")?.unwrap_or(0),
            truncate: opt_bool(o, "truncate")?.unwrap_or(false),
            statuses: if statuses.is_empty() {
                vec![default_status(&events)]
            } else {
                statuses
            },
            approval: parse_codes(o, "approval")?,
            stop: parse_stop(o)?,
            events,
        })
    }
}

/// The HTTP status of a stop: the `status` of the `stop` object, 200 when there is none.
fn parse_stop(o: &Obj) -> Result<u16> {
    let status = match opt_obj(o, "stop")? {
        Some(stop) => opt_u64(stop, "status")?,
        None => None,
    };
    Ok(status.map_or(200, |n| n as u16))
}

fn parse_start(start: Option<&Obj>) -> Result<Start> {
    let Some(o) = start else {
        return Ok(Start::Ok);
    };
    unknown_keys(o, &["status", "delay_ms", "drop"], "gateway start")?;
    if opt_bool(o, "drop")?.unwrap_or(false) {
        return Ok(Start::Drop);
    }
    if let Some(status) = opt_u64(o, "status")? {
        return Ok(Start::Status(status as u16));
    }
    Ok(opt_u64(o, "delay_ms")?.map_or(Start::Ok, Start::Delay))
}

fn parse_codes(o: &Obj, key: &str) -> Result<Vec<u16>> {
    arr(o, key)?
        .iter()
        .map(|v| {
            v.as_u64()
                .map(|n| n as u16)
                .ok_or_else(|| Error::new(format!("key `{key}`: expected HTTP status numbers")))
        })
        .collect()
}

fn parse_event(value: &Value) -> Result<ScriptEvent> {
    let o = as_obj(value, "gateway event")?;
    let delay_ms = opt_u64(o, "delay_ms")?.unwrap_or(0);
    if let Some(what) = opt_str(o, "wait_for")? {
        if what != "approval" {
            return Err(Error::new(format!(
                "gateway event: cannot wait for `{what}`"
            )));
        }
        return Ok(ScriptEvent {
            delay_ms,
            event: Value::Null,
            raw: false,
            gate: true,
        });
    }
    if let Some(raw) = opt_str(o, "raw")? {
        return Ok(ScriptEvent {
            delay_ms,
            event: Value::String(raw),
            raw: true,
            gate: false,
        });
    }
    let mut event = o.clone();
    event.remove("delay_ms");
    Ok(ScriptEvent {
        delay_ms,
        event: Value::Object(event),
        raw: false,
        gate: false,
    })
}

fn parse_status(value: &Value) -> Result<StatusAnswer> {
    let o = as_obj(value, "gateway status")?;
    unknown_keys(o, &["status", "output"], "gateway status")?;
    Ok(StatusAnswer {
        status: crate::jv::req_str(o, "status")?,
        output: opt_str(o, "output")?,
    })
}

/// The status a run answers when the script gives none: completed, with the streamed text.
fn default_status(events: &[ScriptEvent]) -> StatusAnswer {
    let output: String = events
        .iter()
        .filter(|e| !e.raw && !e.gate)
        .filter_map(|e| e.event.get("delta").and_then(Value::as_str))
        .collect();
    StatusAnswer {
        status: "completed".to_string(),
        output: Some(output),
    }
}

#[derive(Default)]
struct State {
    claimed: Vec<bool>,
    status_calls: Vec<usize>,
    approval_calls: Vec<usize>,
}

/// The gate of one run: opened by the first approval answer the gateway gets for it.
type Gates = Vec<Arc<Gate>>;

/// The fake gateway.
pub struct Gateway {
    scripts: Vec<RunScript>,
    gates: Gates,
    state: Mutex<State>,
    recorder: Arc<Recorder>,
    norm: Normaliser,
}

impl Gateway {
    /// A gateway answering from `scripts`, recording on `recorder`.
    pub fn new(scripts: Vec<RunScript>, recorder: Arc<Recorder>, norm: Normaliser) -> Arc<Gateway> {
        let n = scripts.len();
        Arc::new(Gateway {
            gates: (0..n).map(|_| Gate::new()).collect(),
            scripts,
            state: Mutex::new(State {
                claimed: vec![false; n],
                status_calls: vec![0; n],
                approval_calls: vec![0; n],
            }),
            recorder,
            norm,
        })
    }

    /// Answer one request. [`Server::start_for`] runs this for every request of a server.
    pub fn handle(&self, req: &Request) -> Reply {
        let path = req.path.split('?').next().unwrap_or("");
        let parts: Vec<&str> = path.trim_matches('/').split('/').collect();
        if req.header("authorization") != Some(&format!("Bearer {API_KEY}")) {
            self.recorder.push(
                "gateway:auth",
                json!({req.method.clone(): path, "auth": "bad"}),
            );
            return json_error(401, "bad key");
        }
        match (req.method.as_str(), parts.as_slice()) {
            ("POST", ["v1", "runs"]) => self.start(req),
            ("GET", ["v1", "runs", id, "events"]) => self.events(id),
            ("GET", ["v1", "runs", id]) => self.status(id),
            ("POST", ["v1", "runs", id, "stop"]) => self.stop(id),
            ("POST", ["v1", "runs", id, "approval"]) => self.approval(id, req),
            _ => {
                self.recorder
                    .push("gateway:other", json!({req.method.clone(): path}));
                json_error(404, "no such route")
            }
        }
    }

    fn index_of(id: &str) -> Option<usize> {
        id.strip_prefix("run-")?
            .parse::<usize>()
            .ok()?
            .checked_sub(1)
    }

    fn lock(&self) -> std::sync::MutexGuard<'_, State> {
        self.state.lock().unwrap_or_else(PoisonError::into_inner)
    }

    fn start(&self, req: &Request) -> Reply {
        let body: Value = serde_json::from_slice(&req.body).unwrap_or(Value::Null);
        let input = body.get("input").and_then(Value::as_str).unwrap_or("");
        let claimed = {
            let mut state = self.lock();
            let found = self.scripts.iter().enumerate().find(|(i, s)| {
                !state.claimed[*i] && s.matching.as_ref().is_none_or(|m| input.contains(m))
            });
            found.map(|(i, _)| i).inspect(|&i| state.claimed[i] = true)
        };
        let shown = self.norm.run_body(&body);
        let Some(index) = claimed else {
            self.recorder.push(
                "gateway:start",
                json!({"POST": "/v1/runs", "body": shown, "unscripted": true}),
            );
            return json_error(503, "no script for this run");
        };
        let id = format!("run-{}", index + 1);
        self.recorder.push(
            &format!("gateway:{id}"),
            json!({"POST": "/v1/runs", "body": shown}),
        );
        let ok = Reply::Json {
            status: 200,
            body: json!({"run_id": id}).to_string(),
        };
        match &self.scripts[index].start {
            Start::Ok => ok,
            Start::Status(code) => json_error(*code, "start refused"),
            Start::Delay(ms) => Reply::Delayed {
                ms: *ms,
                then: Box::new(ok),
            },
            Start::Drop => Reply::HangThenClose { ms: 0 },
        }
    }

    /// The script of run `id` and its place in the list, or `None` (recorded) when there is no
    /// such run.
    fn script(&self, id: &str, what: &str) -> Option<(&RunScript, usize)> {
        let index = Self::index_of(id);
        let found = index.and_then(|i| self.scripts.get(i).map(|s| (s, i)));
        if found.is_none() {
            self.recorder.push(
                "gateway:other",
                json!({what: format!("/v1/runs/{id}"), "unknown_run": true}),
            );
        }
        found
    }

    fn events(&self, id: &str) -> Reply {
        let Some((script, index)) = self.script(id, "GET events") else {
            return json_error(404, "no such run");
        };
        self.recorder.push(
            &format!("gateway:{id}"),
            json!({"GET": format!("/v1/runs/{id}/events")}),
        );
        let gate = self.gates.get(index).cloned();
        let chunks: Vec<Chunk> = script
            .events
            .iter()
            .map(|e| Chunk {
                delay_ms: e.delay_ms,
                bytes: if e.gate {
                    Vec::new()
                } else if e.raw {
                    format!("{}\n\n", e.event.as_str().unwrap_or("")).into_bytes()
                } else {
                    format!("data: {}\n\n", e.event).into_bytes()
                },
                gate: if e.gate { gate.clone() } else { None },
            })
            .collect();
        let total: usize = chunks.iter().map(|c| c.bytes.len()).sum();
        Reply::Stream {
            status: 200,
            chunks,
            linger_ms: script.linger_ms,
            declared_length: script.truncate.then_some(total + 4096),
        }
    }

    fn status(&self, id: &str) -> Reply {
        let Some((script, index)) = self.script(id, "GET status") else {
            return json_error(404, "no such run");
        };
        let call = bump(&mut self.lock().status_calls, index);
        self.recorder.push(
            &format!("gateway:{id}"),
            json!({"GET": format!("/v1/runs/{id}")}),
        );
        let answer = &script.statuses[call.min(script.statuses.len() - 1)];
        Reply::Json {
            status: 200,
            body: json!({"run_id": id, "status": answer.status, "output": answer.output})
                .to_string(),
        }
    }

    fn stop(&self, id: &str) -> Reply {
        let Some((script, _)) = self.script(id, "POST stop") else {
            return json_error(404, "no such run");
        };
        self.recorder.push(
            &format!("gateway:{id}"),
            json!({"POST": format!("/v1/runs/{id}/stop")}),
        );
        answer_code(script.stop)
    }

    fn approval(&self, id: &str, req: &Request) -> Reply {
        let Some((script, index)) = self.script(id, "POST approval") else {
            return json_error(404, "no such run");
        };
        let call = bump(&mut self.lock().approval_calls, index);
        let body: Value = serde_json::from_slice(&req.body).unwrap_or(Value::Null);
        self.recorder.push(
            &format!("gateway:{id}"),
            json!({"POST": format!("/v1/runs/{id}/approval"), "body": body}),
        );
        let code = script
            .approval
            .get(call)
            .or(script.approval.last())
            .copied()
            .unwrap_or(200);
        if let Some(gate) = self.gates.get(index) {
            gate.open();
        }
        answer_code(code)
    }
}

/// The number of calls counted so far at `index`, which this call then adds to.
fn bump(counts: &mut [usize], index: usize) -> usize {
    let call = counts[index];
    counts[index] += 1;
    call
}

fn answer_code(code: u16) -> Reply {
    if code == 200 {
        Reply::Json {
            status: 200,
            body: "{}".to_string(),
        }
    } else {
        json_error(code, "refused")
    }
}

fn json_error(status: u16, message: &str) -> Reply {
    Reply::Json {
        status,
        body: json!({"error": message}).to_string(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::path::Path;

    fn gateway(scripts: Value) -> (Arc<Gateway>, Arc<Recorder>) {
        let rec = Recorder::new();
        let parsed = scripts
            .as_array()
            .unwrap()
            .iter()
            .map(|s| RunScript::parse(s).unwrap())
            .collect();
        let gw = Gateway::new(parsed, Arc::clone(&rec), Normaliser::new(Path::new("/x")));
        (gw, rec)
    }

    fn req(method: &str, path: &str, body: &str) -> Request {
        Request {
            method: method.to_string(),
            path: path.to_string(),
            headers: vec![("authorization".to_string(), format!("Bearer {API_KEY}"))],
            body: body.as_bytes().to_vec(),
        }
    }

    fn body_of(reply: &Reply) -> String {
        match reply {
            Reply::Json { body, .. } => body.clone(),
            other => panic!("not json: {other:?}"),
        }
    }

    #[test]
    fn a_start_takes_the_first_matching_script_and_ids_follow_the_list() {
        let (gw, rec) = gateway(json!([
            {"match": "weather"},
            {"match": "joke"},
            {}
        ]));
        let a = gw.handle(&req("POST", "/v1/runs", r#"{"input": "tell me a joke"}"#));
        assert_eq!(body_of(&a), r#"{"run_id":"run-2"}"#);
        let b = gw.handle(&req("POST", "/v1/runs", r#"{"input": "anything"}"#));
        assert_eq!(body_of(&b), r#"{"run_id":"run-1"}"#.replace('1', "3"));
        let none = gw.handle(&req("POST", "/v1/runs", r#"{"input": "weather now"}"#));
        assert_eq!(body_of(&none), r#"{"run_id":"run-1"}"#);
        let last = gw.handle(&req("POST", "/v1/runs", r#"{"input": "zzz"}"#));
        assert!(matches!(last, Reply::Json { status: 503, .. }));
        assert!(rec.events().iter().any(|e| e.lane == "gateway:start"));
    }

    #[test]
    fn the_default_status_is_completed_with_the_streamed_text() {
        let (gw, _) = gateway(json!([{"events": [
            {"event": "message.delta", "delta": "Hello. "},
            {"event": "message.delta", "delta": "Bye."},
            {"event": "run.completed"}
        ]}]));
        gw.handle(&req("POST", "/v1/runs", r#"{"input": "hi"}"#));
        let status = gw.handle(&req("GET", "/v1/runs/run-1", ""));
        let v: Value = serde_json::from_str(&body_of(&status)).unwrap();
        assert_eq!(v["status"], "completed");
        assert_eq!(v["output"], "Hello. Bye.");
        let stream = gw.handle(&req("GET", "/v1/runs/run-1/events", ""));
        let Reply::Stream { chunks, .. } = stream else {
            panic!("not a stream")
        };
        assert_eq!(chunks.len(), 3);
        assert!(String::from_utf8_lossy(&chunks[0].bytes).starts_with("data: {"));
    }

    #[test]
    fn a_wrong_key_is_refused_and_recorded() {
        let (gw, rec) = gateway(json!([{}]));
        let mut bad = req("POST", "/v1/runs", "{}");
        bad.headers.clear();
        assert!(matches!(gw.handle(&bad), Reply::Json { status: 401, .. }));
        assert_eq!(rec.events()[0].lane, "gateway:auth");
    }

    #[test]
    fn approval_answers_follow_the_scripted_codes_and_the_last_repeats() {
        let (gw, _) = gateway(json!([{"approval": [500, 200]}]));
        gw.handle(&req("POST", "/v1/runs", "{}"));
        let codes: Vec<u16> = (0..3)
            .map(|_| {
                match gw.handle(&req(
                    "POST",
                    "/v1/runs/run-1/approval",
                    r#"{"choice":"once"}"#,
                )) {
                    Reply::Json { status, .. } => status,
                    other => panic!("{other:?}"),
                }
            })
            .collect();
        assert_eq!(codes, vec![500, 200, 200]);
    }

    #[test]
    fn a_script_with_a_typo_is_an_error() {
        assert!(RunScript::parse(&json!({"evnts": []})).is_err());
    }
}
