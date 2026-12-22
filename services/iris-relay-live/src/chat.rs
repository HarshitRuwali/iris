//! The fast tier's model on the wire: a local model server (OpenAI chat completions) or a Claude
//! model (Anthropic's Messages API), one request shape in and the text of the reply out.
//!
//! A key is read from its file for each request, only when nobody else can read that file, and is
//! never logged; an error never holds it.

use std::io::BufRead;
use std::path::Path;
use std::sync::mpsc::{sync_channel, Receiver, RecvTimeoutError};
use std::sync::OnceLock;
use std::time::{Duration, Instant};

use iris_core::envfile::Secret;
use iris_core::text::trim;
use serde_json::{json, Value};

use crate::clock::spawn;
use crate::config::Fast;
use crate::fault::{io_kind, Fault, Outcome};
use crate::http::{is_plain, request_until, Lines};

/// No first token, or no next one, by then: the request goes on without the tier.
pub const FIRST: Duration = Duration::from_secs(3);
/// A reply still streaming after this is cut short.
pub const TOTAL: Duration = Duration::from_secs(15);

/// A streamed reply.
pub struct Reply {
    lines: Source,
    /// Nothing is read after that: the reply ends there.
    end: Instant,
}

enum Source {
    Plain(Lines),
    /// Lines read by a thread of the TLS client, each awaited at most so long.
    Aside(Receiver<Outcome<String>>, Duration),
}

impl Reply {
    fn next_line(&mut self) -> Outcome<Option<String>> {
        let left = self.end.saturating_duration_since(Instant::now());
        match &mut self.lines {
            Source::Plain(lines) => lines.next_line(),
            Source::Aside(lines, wait) => match lines.recv_timeout(left.min(*wait)) {
                Ok(line) => line.map(Some),
                Err(RecvTimeoutError::Disconnected) => Ok(None),
                Err(RecvTimeoutError::Timeout) => Err(Fault::new("TimeoutError", "timed out")),
            },
        }
    }

    /// The next piece of the model's text, `None` at the end. Everything else in the stream is
    /// stepped over, and none of it makes the reply last longer than [`TOTAL`].
    pub fn next_text(&mut self) -> Outcome<Option<String>> {
        while Instant::now() < self.end {
            let line = match self.next_line() {
                Err(e) if e.is_timeout() && Instant::now() >= self.end => return Ok(None),
                line => line?,
            };
            let Some(line) = line else {
                return Ok(None);
            };
            let text = text_of(&line)?;
            if !text.is_empty() {
                return Ok(Some(text));
            }
        }
        Ok(None)
    }
}

/// The text in one line of the stream, of either API.
fn text_of(line: &str) -> Outcome<String> {
    let Some(data) = trim(line).strip_prefix("data:") else {
        return Ok(String::new());
    };
    let event: Value = serde_json::from_str(trim(data)).unwrap_or_default();
    let text = match event.get("type").and_then(Value::as_str) {
        Some("error") => {
            return Err(Fault::new("OSError", "the Claude stream reported an error"));
        }
        // a thinking or signature delta has no "text"
        Some("content_block_delta") => event.pointer("/delta/text"),
        Some(_) => None,
        None => event.pointer("/choices/0/delta/content"),
    };
    Ok(text.and_then(Value::as_str).unwrap_or("").to_string())
}

/// The key in `file`, which only its owner may read.
fn read_key(file: &Path) -> Outcome<Secret> {
    use std::os::unix::fs::PermissionsExt;
    let failed = |e: std::io::Error| Fault::new(io_kind(&e), "the Claude key file cannot be read");
    let mode = std::fs::metadata(file)
        .map_err(failed)?
        .permissions()
        .mode();
    if mode & 0o077 != 0 {
        let why = "the Claude key file is readable by others";
        return Err(Fault::new("PermissionError", why));
    }
    let text = std::fs::read_to_string(file).map_err(failed)?;
    // through the env file reader, whose values never print
    let held = iris_core::envfile::EnvFile::parse(&format!("KEY={}", trim(&text)));
    let key = held.get("KEY").filter(|k| !k.expose().is_empty()).cloned();
    key.ok_or_else(|| Fault::new("OSError", "the Claude key file is empty"))
}

/// A chat completions body as a Messages request: the system prompt apart, with a cache marker,
/// and turns that start with his.
fn as_messages(chat: &Value) -> Value {
    let empty = Vec::new();
    let all = chat["messages"].as_array().unwrap_or(&empty);
    let system: Vec<&str> = all
        .iter()
        .filter(|m| m["role"] == "system")
        .filter_map(|m| m["content"].as_str())
        .collect();
    let turns: Vec<&Value> = all
        .iter()
        .filter(|m| m["role"] != "system" && m["content"] != "")
        .skip_while(|m| m["role"] != "user")
        .collect();
    json!({
        "model": chat["model"],
        "stream": chat["stream"],
        "max_tokens": chat["max_tokens"],
        "thinking": {"type": "disabled"},
        "output_config": {"effort": "low"},
        "system": [{
            "type": "text",
            "text": system.join("\n"),
            "cache_control": {"type": "ephemeral"},
        }],
        "messages": turns,
    })
}

type Headers<'a> = &'a [(&'a str, &'a str)];

/// How long each step of an exchange may take, and when all of it ends.
#[derive(Clone, Copy)]
struct Limits {
    wait: Duration,
    end: Instant,
}

/// Ask the model; an answer that is no success is an error. Each step of the exchange gets
/// `wait`, all of it [`TOTAL`].
pub fn ask(fast: &Fast, body: &Value, wait: Duration) -> Outcome<Reply> {
    let limits = Limits {
        wait,
        end: Instant::now() + TOTAL,
    };
    if !fast.claude {
        // the model queue takes any token
        let headers = [
            ("Authorization", "Bearer iris"),
            ("Accept", "text/event-stream"),
        ];
        return post(&fast.url, &headers, body, limits);
    }
    let key = read_key(&fast.key_file)?;
    let headers = [
        ("x-api-key", key.expose()),
        ("anthropic-version", "2026-10-21"),
        ("Accept", "text/event-stream"),
    ];
    post(&fast.url, &headers, &as_messages(body), limits)
}

fn post(url: &str, headers: Headers<'_>, body: &Value, limits: Limits) -> Outcome<Reply> {
    if !is_plain(url) {
        return post_tls(url, headers, body, limits);
    }
    let times = (limits.wait, Some(limits.end));
    let answer = request_until("POST", url, headers, Some(body), times)?;
    refuse(answer.status)?;
    Ok(Reply {
        lines: Source::Plain(answer.lines()),
        end: limits.end,
    })
}

fn refuse(status: u16) -> Outcome<()> {
    if status == 200 {
        return Ok(());
    }
    Err(Fault::new("OSError", format!("HTTP {status}")))
}

/// The name of a client error, without its text: that may hold what was sent.
fn tls_fault(e: &ureq::Error) -> Fault {
    match e {
        ureq::Error::Timeout(_) => Fault::new("TimeoutError", "timed out"),
        ureq::Error::Io(e) => Fault::new(io_kind(e), e.kind().to_string()),
        _ => Fault::new("OSError", "the request failed"),
    }
}

/// The same over TLS. A thread reads the lines, so each can be awaited on its own; it ends with
/// the answer, when the reply is dropped, or at [`TOTAL`].
fn post_tls(url: &str, headers: Headers<'_>, body: &Value, limits: Limits) -> Outcome<Reply> {
    let Limits { wait, end } = limits;
    static AGENT: OnceLock<ureq::Agent> = OnceLock::new();
    let agent = AGENT.get_or_init(|| {
        let config = ureq::Agent::config_builder()
            .http_status_as_error(false)
            .timeout_recv_body(Some(TOTAL))
            .build();
        config.new_agent()
    });
    let mut ask = agent
        .post(url)
        .config()
        .timeout_connect(Some(wait))
        .timeout_recv_response(Some(wait))
        .build()
        .header("Content-Type", "application/json");
    for (name, value) in headers {
        ask = ask.header(*name, *value);
    }
    let answer = ask.send(body.to_string()).map_err(|e| tls_fault(&e))?;
    refuse(answer.status().as_u16())?;
    let (tx, rx) = sync_channel(64);
    spawn("model", move || {
        let body = std::io::BufReader::new(answer.into_body().into_reader());
        for line in body.lines() {
            let line = line.map_err(Fault::from);
            let broken = line.is_err();
            if tx.send(line).is_err() || broken {
                return;
            }
        }
    });
    Ok(Reply {
        lines: Source::Aside(rx, wait),
        end,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use iris_core::scratch::Scratch;
    use std::io::{Read, Write};
    use std::net::TcpListener;
    use std::os::unix::fs::PermissionsExt;

    /// A stand-in for a model server: answers one request with `events`, holding the connection
    /// open for `linger` after them, and hands back what it was sent.
    fn serve(events: &[Value], linger: u64) -> (String, std::thread::JoinHandle<String>) {
        let listener = TcpListener::bind("127.0.0.1:0").expect("bind");
        let url = format!(
            "http://{}/v1/messages",
            listener.local_addr().expect("addr")
        );
        let lines: String = events
            .iter()
            .map(|e| format!("event: {}\ndata: {e}\n\n", e["type"].as_str().unwrap_or("")))
            .collect();
        let served = std::thread::spawn(move || {
            let (mut conn, _) = listener.accept().expect("accept");
            let mut seen = Vec::new();
            let mut chunk = [0; 4096];
            loop {
                let n = conn.read(&mut chunk).expect("read");
                seen.extend_from_slice(&chunk[..n]);
                let text = String::from_utf8_lossy(&seen).into_owned();
                let Some((head, body)) = text.split_once("\r\n\r\n") else {
                    continue;
                };
                let length = head.to_lowercase();
                let length = length
                    .lines()
                    .find_map(|l| l.strip_prefix("content-length: "));
                if length.is_none_or(|l| l.parse() == Ok(body.len())) {
                    break;
                }
            }
            let head = "HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n";
            conn.write_all(format!("{head}{lines}").as_bytes())
                .expect("write");
            std::thread::sleep(Duration::from_millis(linger));
            String::from_utf8_lossy(&seen).into_owned()
        });
        (url, served)
    }

    fn piece(text: &str) -> Value {
        json!({"type": "content_block_delta", "delta": {"type": "text_delta", "text": text}})
    }

    fn claude(dir: &Scratch, url: &str) -> Fast {
        let key = dir.join("key");
        std::fs::write(&key, "test-key\n").expect("write");
        std::fs::set_permissions(&key, std::fs::Permissions::from_mode(0o600)).expect("mode");
        let key = key.to_string_lossy().into_owned();
        let pairs = [
            ("IRIS_FAST_MODEL", "claude-haiku-5-5"),
            ("IRIS_FAST_KEY_FILE", &key),
        ];
        Fast {
            url: url.to_string(),
            ..crate::config::tests::config(dir, &pairs).fast
        }
    }

    fn chat() -> Value {
        json!({
            "model": "claude-haiku-5-5", "stream": true, "max_tokens": 200,
            "reasoning_effort": "none",
            "messages": [
                {"role": "system", "content": "You route."},
                {"role": "assistant", "content": "An old reply."},
                {"role": "user", "content": "hello"},
                {"role": "assistant", "content": ""},
                {"role": "user", "content": "what time is it in Lima"},
            ],
        })
    }

    fn all(mut reply: Reply) -> Outcome<String> {
        let mut text = String::new();
        while let Some(more) = reply.next_text()? {
            text.push_str(&more);
        }
        Ok(text)
    }

    #[test]
    fn a_claude_request_has_the_key_and_the_messages_shape() {
        let dir = Scratch::new("claude").expect("scratch");
        let thinking = json!({"type": "content_block_delta",
            "delta": {"type": "thinking_delta", "thinking": "hm"}});
        let start = json!({"type": "message_start", "message": {}});
        let events = [
            start,
            thinking,
            piece("=> answer\n"),
            piece("Noon."),
            json!({"type": "message_stop"}),
        ];
        let (url, served) = serve(&events, 0);
        let reply = ask(&claude(&dir, &url), &chat(), FIRST).and_then(all);
        assert_eq!(reply.as_deref(), Ok("=> answer\nNoon."));
        let sent = served.join().expect("served");
        assert!(sent.contains("x-api-key: test-key\r\n"));
        assert!(!sent.to_lowercase().contains("authorization"));
        let (_, body) = sent.split_once("\r\n\r\n").expect("body");
        let body: Value = serde_json::from_str(body).expect("json");
        assert_eq!(body["system"][0]["text"], "You route.");
        assert_eq!(
            body["system"][0]["cache_control"],
            json!({"type": "ephemeral"})
        );
        let turns = json!([
            {"role": "user", "content": "hello"},
            {"role": "user", "content": "what time is it in Lima"},
        ]);
        assert_eq!(body["messages"], turns);
        assert_eq!(body["thinking"], json!({"type": "disabled"}));
        assert!(body.get("reasoning_effort").is_none());
        assert_eq!(
            (&body["max_tokens"], &body["stream"]),
            (&json!(200), &json!(true))
        );
    }

    #[test]
    fn a_key_others_can_read_is_refused_and_never_named() {
        let dir = Scratch::new("claude-key").expect("scratch");
        let fast = claude(&dir, "http://127.0.0.1:9/");
        let failure = || ask(&fast, &chat(), FIRST).err().expect("refused");
        std::fs::set_permissions(&fast.key_file, std::fs::Permissions::from_mode(0o640)).unwrap();
        let e = failure();
        assert_eq!(e.kind, "PermissionError");
        assert!(!format!("{e} {e:?}").contains("test-key"));
        std::fs::set_permissions(&fast.key_file, std::fs::Permissions::from_mode(0o600)).unwrap();
        std::fs::write(&fast.key_file, "\n").expect("write");
        assert_eq!(failure().kind, "OSError");
        std::fs::remove_file(&fast.key_file).expect("remove");
        assert_eq!(failure().kind, "FileNotFoundError");
    }

    #[test]
    fn an_error_event_breaks_the_stream_and_a_refusal_has_no_text() {
        let dir = Scratch::new("claude-error").expect("scratch");
        let (url, _served) = serve(&[piece("Half an"), json!({"type": "error"})], 0);
        let broken = ask(&claude(&dir, &url), &chat(), FIRST).and_then(all);
        assert_eq!(broken.map_err(|e| e.kind), Err("OSError"));
        let refusal = json!({"type": "message_delta", "delta": {"stop_reason": "refusal"}});
        let (url, _served) = serve(&[refusal], 0);
        assert_eq!(
            ask(&claude(&dir, &url), &chat(), FIRST)
                .and_then(all)
                .as_deref(),
            Ok("")
        );
    }

    #[test]
    fn the_tls_client_gives_the_same_text_and_the_same_patience() {
        let headers = [("x-api-key", "k")];
        let limits = |wait| Limits {
            wait,
            end: Instant::now() + TOTAL,
        };
        let (url, served) = serve(&[piece("One. "), piece("Two.")], 0);
        let reply = post_tls(&url, &headers, &json!({"a": 1}), limits(FIRST)).and_then(all);
        assert_eq!(reply.as_deref(), Ok("One. Two."));
        assert!(served.join().expect("served").contains("x-api-key: k\r\n"));
        let (url, _served) = serve(&[piece("One. ")], 600);
        let short = Duration::from_millis(100);
        let stalled = post_tls(&url, &headers, &json!({}), limits(short)).and_then(all);
        assert!(stalled.is_err_and(|e| e.is_timeout()));
        let gone = post_tls("http://127.0.0.1:9/", &headers, &json!({}), limits(short));
        assert!(gone.is_err());
    }

    #[test]
    fn a_server_that_sends_everything_but_text_does_not_hold_the_reply_open() {
        // comments, empty lines, and a line that never ends
        for noise in [": queued\n\n", "\n", "x"] {
            let listener = TcpListener::bind("127.0.0.1:0").expect("bind");
            let url = format!("http://{}/", listener.local_addr().expect("addr"));
            std::thread::spawn(move || {
                let (mut conn, _) = listener.accept().expect("accept");
                let _ = conn.read(&mut [0; 4096]);
                let _ = conn.write_all(b"HTTP/1.1 200 OK\r\n\r\n");
                while conn.write_all(noise.as_bytes()).is_ok() {
                    std::thread::sleep(Duration::from_millis(5));
                }
            });
            let began = Instant::now();
            let end = began + Duration::from_millis(300);
            let mut reply =
                post(&url, &[], &json!({}), Limits { wait: FIRST, end }).expect("reply");
            assert_eq!(reply.next_text(), Ok(None), "{noise:?}");
            assert!(began.elapsed() < Duration::from_secs(2), "{noise:?}");
        }
    }

    #[test]
    fn a_local_server_is_read_as_before() {
        let line = r#"data: {"choices": [{"delta": {"content": "hi"}}]}"#;
        assert_eq!(text_of(line).as_deref(), Ok("hi"));
        for quiet in [
            "",
            ": ping",
            "data: [DONE]",
            "data: {}",
            r#"data: {"choices": []}"#,
        ] {
            assert_eq!(text_of(quiet).as_deref(), Ok(""), "{quiet}");
        }
    }
}
