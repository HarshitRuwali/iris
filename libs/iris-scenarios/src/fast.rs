//! The fake fast tier: an OpenAI-style chat completion endpoint with streaming.
//!
//! The scenario scripts a list of replies. A request claims the first unclaimed reply whose
//! `match` text is in the last user message (a reply with no `match` takes any). A reply is
//! a list of `deltas` streamed as `data: {"choices":[{"delta":{"content":...}}]}` lines, each
//! after its own `delay_ms`, then `data: [DONE]`; or an HTTP `status`; or a `hang_ms` before
//! the first byte. A request with no reply left answers 503 and is recorded as `unscripted`.
//! Every request is recorded on the lane `fast`, with the system prompt hashed
//! ([`Normaliser::fast_body`]). The keepalive request (one token, not streamed) is answered
//! with a one-line JSON body and recorded the same way; a scenario turns it off with
//! `FAST_KEEPALIVE_S=0`, which the sandbox sets by default.

//!
//! A request to [`MESSAGES_PATH`] is one for a Claude model: it needs the sandbox's key, is
//! recorded as `messages`, and is answered with the events of the Messages API. `"error": true`
//! in a reply ends its stream with an error event.

use std::sync::{Arc, Mutex, PoisonError};

use serde_json::{json, Value};

use crate::error::Result;
use crate::http::{Chunk, Reply, Request};
use crate::jv::{arr, as_obj, opt_str, opt_u64, req_str, unknown_keys};
use crate::normalise::Normaliser;
use crate::recorder::Recorder;

/// The path of the Messages API.
pub const MESSAGES_PATH: &str = "/v1/messages";
/// The key in the sandbox's key file.
pub const CLAUDE_KEY: &str = "sandbox-claude-key";

/// One streamed piece of a reply.
#[derive(Clone, Debug)]
pub struct Delta {
    /// Milliseconds to wait before it is sent.
    pub delay_ms: u64,
    /// The text of the piece.
    pub text: String,
}

/// One scripted reply.
#[derive(Clone, Debug)]
pub struct FastReply {
    /// Text the last user message must contain; `None` takes any request.
    pub matching: Option<String>,
    /// The HTTP status (200 streams the deltas).
    pub status: u16,
    /// Milliseconds to wait before answering.
    pub hang_ms: u64,
    /// The pieces.
    pub deltas: Vec<Delta>,
    /// Send header lines for so long instead of an answer.
    pub slow_head_ms: Option<u64>,
    /// End the stream broken rather than clean.
    pub truncate: bool,
    /// End a Claude model's stream with an error event.
    pub error: bool,
}

impl FastReply {
    /// Read a reply from its JSON.
    pub fn parse(value: &Value) -> Result<FastReply> {
        let o = as_obj(value, "fast reply")?;
        unknown_keys(
            o,
            &[
                "match",
                "status",
                "hang_ms",
                "slow_head_ms",
                "deltas",
                "truncate",
                "error",
            ],
            "fast reply",
        )?;
        let deltas = arr(o, "deltas")?
            .iter()
            .map(|d| match d {
                Value::String(text) => Ok(Delta {
                    delay_ms: 0,
                    text: text.clone(),
                }),
                other => {
                    let d = as_obj(other, "fast delta")?;
                    Ok(Delta {
                        delay_ms: opt_u64(d, "delay_ms")?.unwrap_or(0),
                        text: req_str(d, "text")?,
                    })
                }
            })
            .collect::<Result<Vec<_>>>()?;
        Ok(FastReply {
            matching: opt_str(o, "match")?,
            status: opt_u64(o, "status")?.map_or(200, |n| n as u16),
            hang_ms: opt_u64(o, "hang_ms")?.unwrap_or(0),
            slow_head_ms: opt_u64(o, "slow_head_ms")?,
            deltas,
            truncate: crate::jv::opt_bool(o, "truncate")?.unwrap_or(false),
            error: crate::jv::opt_bool(o, "error")?.unwrap_or(false),
        })
    }
}

/// The fake fast tier.
pub struct Fast {
    replies: Vec<FastReply>,
    claimed: Mutex<Vec<bool>>,
    recorder: Arc<Recorder>,
    norm: Normaliser,
}

impl Fast {
    /// A fast tier answering from `replies`, recording on `recorder`.
    pub fn new(replies: Vec<FastReply>, recorder: Arc<Recorder>, norm: Normaliser) -> Arc<Fast> {
        let n = replies.len();
        Arc::new(Fast {
            replies,
            claimed: Mutex::new(vec![false; n]),
            recorder,
            norm,
        })
    }

    /// Answer one request. [`Server::start_for`] runs this for every request of a server.
    pub fn handle(&self, req: &Request) -> Reply {
        let body: Value = serde_json::from_slice(&req.body).unwrap_or(Value::Null);
        let shown = self.norm.fast_body(&body);
        let claude = req.path == MESSAGES_PATH;
        let kind = if claude { "messages" } else { "request" };
        if claude && req.header("x-api-key") != Some(CLAUDE_KEY) {
            self.recorder
                .push("fast", json!({kind: shown, "refused": "no key"}));
            return Reply::Json {
                status: 401,
                body: json!({"type": "error"}).to_string(),
            };
        }
        if body.get("stream") == Some(&Value::Bool(false)) {
            self.recorder.push("fast", json!({"keepalive": shown}));
            return Reply::Json {
                status: 200,
                body: json!({"choices": [{"message": {"content": "ok"}}]}).to_string(),
            };
        }
        let user = last_user(&body);
        let claimed = {
            let mut claimed = self.claimed.lock().unwrap_or_else(PoisonError::into_inner);
            let found = self.replies.iter().enumerate().find(|(i, r)| {
                !claimed[*i] && r.matching.as_ref().is_none_or(|m| user.contains(m))
            });
            found.map(|(i, _)| i).inspect(|&i| claimed[i] = true)
        };
        let Some(index) = claimed else {
            self.recorder
                .push("fast", json!({kind: shown, "unscripted": true}));
            return Reply::Json {
                status: 503,
                body: json!({"error": "no script for this request"}).to_string(),
            };
        };
        self.recorder.push("fast", json!({kind: shown}));
        self.answer(&self.replies[index], claude)
    }

    fn answer(&self, reply: &FastReply, claude: bool) -> Reply {
        if let Some(ms) = reply.slow_head_ms {
            return Reply::SlowHead { ms };
        }
        let answer = if reply.status == 200 {
            stream_of(reply, claude)
        } else {
            Reply::Json {
                status: reply.status,
                body: json!({"error": "scripted failure"}).to_string(),
            }
        };
        if reply.hang_ms > 0 {
            return Reply::Delayed {
                ms: reply.hang_ms,
                then: Box::new(answer),
            };
        }
        answer
    }
}

/// The events of a reply in the API's own shape.
fn stream_of(reply: &FastReply, claude: bool) -> Reply {
    let event = |event: Value| format!("event: x\ndata: {event}\n\n").into_bytes();
    let mut chunks: Vec<Chunk> = reply
        .deltas
        .iter()
        .map(|d| {
            if claude {
                let delta = json!({"type": "text_delta", "text": d.text});
                let piece = json!({"type": "content_block_delta", "delta": delta});
                return Chunk::new(d.delay_ms, event(piece));
            }
            Chunk::new(
                d.delay_ms,
                format!(
                    "data: {}\n\n",
                    json!({"choices": [{"delta": {"content": d.text}}]})
                )
                .into_bytes(),
            )
        })
        .collect();
    if claude {
        chunks.insert(0, Chunk::new(0, event(json!({"type": "message_start"}))));
        let last = if reply.error { "error" } else { "message_stop" };
        chunks.push(Chunk::new(0, event(json!({"type": last}))));
    } else if !reply.truncate {
        chunks.push(Chunk::new(0, b"data: [DONE]\n\n".to_vec()));
    }
    let total: usize = chunks.iter().map(|c| c.bytes.len()).sum();
    Reply::Stream {
        status: 200,
        chunks,
        linger_ms: 0,
        declared_length: reply.truncate.then_some(total + 4096),
    }
}

/// The content of the last user message of a chat completion body.
fn last_user(body: &Value) -> String {
    body.get("messages")
        .and_then(Value::as_array)
        .and_then(|m| m.iter().rev().find(|x| x["role"] == "user"))
        .and_then(|m| m["content"].as_str())
        .unwrap_or("")
        .to_string()
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::path::Path;

    fn fast(replies: Value) -> (Arc<Fast>, Arc<Recorder>) {
        let rec = Recorder::new();
        let parsed = replies
            .as_array()
            .unwrap()
            .iter()
            .map(|r| FastReply::parse(r).unwrap())
            .collect();
        (
            Fast::new(parsed, Arc::clone(&rec), Normaliser::new(Path::new("/x"))),
            rec,
        )
    }

    fn chat(user: &str) -> Request {
        Request {
            method: "POST".to_string(),
            path: "/v1/chat/completions".to_string(),
            headers: Vec::new(),
            body: json!({"stream": true, "messages": [
                {"role": "system", "content": "p\nr"},
                {"role": "user", "content": user}
            ]})
            .to_string()
            .into_bytes(),
        }
    }

    #[test]
    fn a_reply_streams_its_deltas_and_ends_with_done() {
        let (f, rec) = fast(json!([{"match": "capital", "deltas": ["=> answer\n", "Paris."]}]));
        let Reply::Stream { chunks, .. } = f.handle(&chat("what is the capital of France")) else {
            panic!("not a stream")
        };
        assert_eq!(chunks.len(), 3);
        assert!(String::from_utf8_lossy(&chunks[1].bytes).contains("Paris."));
        assert_eq!(chunks[2].bytes, b"data: [DONE]\n\n");
        assert_eq!(rec.events()[0].lane, "fast");
    }

    #[test]
    fn a_request_with_no_script_left_is_refused_and_recorded() {
        let (f, rec) = fast(json!([{"match": "a"}]));
        assert!(matches!(
            f.handle(&chat("zzz")),
            Reply::Json { status: 503, .. }
        ));
        assert!(rec.events()[0].line().contains("unscripted"));
    }

    #[test]
    fn a_failure_status_and_a_delay_are_kept() {
        let (f, _) = fast(json!([{"status": 500, "hang_ms": 10}]));
        let Reply::Delayed { ms, then } = f.handle(&chat("x")) else {
            panic!("no delay")
        };
        assert_eq!(ms, 10);
        assert!(matches!(*then, Reply::Json { status: 500, .. }));
    }
}
