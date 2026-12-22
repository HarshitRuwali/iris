//! The model clients of the writer and the daily summary (`models.py`): the local model-queue
//! proxy, or a hosted model when that is switched on and a private key file exists.

use crate::net::request_json;
use crate::{warn, Error, Result};
use iris_core::paths::{self, Env};
use iris_core::text::trim;
use iris_pyjson::py::{dict, Py};
use std::os::unix::fs::PermissionsExt;
use std::path::PathBuf;
use std::time::Duration;

const QUEUE_URL: &str = "http://127.0.0.1:8099/v1/chat/completions";
const QUEUE_MODEL: &str = "qwen3.8-27b";
const ANTHROPIC_URL: &str = "https://api.anthropic.com/v1/messages";
const ANTHROPIC_MODEL: &str = "claude-haiku-5-5";
const KEY_FILE: &str = "~/.config/iris/anthropic.key";
const THINKING_HEADROOM: i64 = 2048;

pub enum Client {
    Queue {
        url: String,
        model: String,
        timeout: Duration,
    },
    Anthropic {
        key_file: PathBuf,
        model: String,
        url: String,
        timeout: Duration,
    },
}

fn setting(env: &Env, name: &str, default: &str) -> String {
    env.get(name)
        .map_or_else(|| default.to_owned(), |v| v.to_string_lossy().into_owned())
}

/// The key file exists, is a regular file and has no group or other permissions.
fn usable_key_file(path: &std::path::Path) -> bool {
    let Ok(info) = std::fs::metadata(path) else {
        return false;
    };
    if !info.is_file() {
        return false;
    }
    if info.permissions().mode() & 0o077 != 0 {
        warn(&format!(
            "{} is readable by others (want 0600); ignoring it",
            path.display()
        ));
        return false;
    }
    true
}

impl Client {
    /// The hosted model only when `IRIS_MEMORY_REMOTE_MODEL=1` and the key file is usable.
    pub fn from_env(env: &Env) -> Result<Client> {
        if env
            .get("IRIS_MEMORY_REMOTE_MODEL")
            .is_some_and(|v| v == "1")
        {
            let raw = setting(env, "IRIS_MEMORY_ANTHROPIC_KEY_FILE", KEY_FILE);
            if let Ok(key_file) = paths::expand_home(raw.as_ref(), env) {
                if usable_key_file(&key_file) {
                    return Ok(Client::Anthropic {
                        key_file,
                        model: setting(env, "IRIS_MEMORY_ANTHROPIC_MODEL", ANTHROPIC_MODEL),
                        url: ANTHROPIC_URL.to_owned(),
                        timeout: Duration::from_secs(60),
                    });
                }
            }
        }
        let raw = setting(env, "IRIS_MEMORY_MODEL_TIMEOUT", "90");
        let timeout = trim(&raw)
            .parse::<f64>()
            .ok()
            .and_then(|s| Duration::try_from_secs_f64(s).ok())
            .ok_or_else(|| Error::Other(format!("could not convert string to float: '{raw}'")))?;
        Ok(Client::Queue {
            url: setting(env, "IRIS_MEMORY_MODEL_URL", QUEUE_URL),
            model: setting(env, "IRIS_MEMORY_MODEL", QUEUE_MODEL),
            timeout,
        })
    }

    pub fn name(&self) -> String {
        match self {
            Client::Queue { model, .. } => format!("queue:{model}"),
            Client::Anthropic { model, .. } => format!("anthropic:{model}"),
        }
    }

    pub fn complete(&self, system: &str, user: &str, max_tokens: i64) -> Result<String> {
        match self {
            Client::Queue {
                url,
                model,
                timeout,
            } => queue(url, model, *timeout, system, user, max_tokens),
            Client::Anthropic {
                key_file,
                model,
                url,
                timeout,
            } => {
                let key = std::fs::read_to_string(key_file).map_err(|e| {
                    let text = e.to_string();
                    let what = text.split(" (os error").next().unwrap_or_default();
                    Error::Model(format!("cannot read the Anthropic key file: {what}"))
                })?;
                let key = trim(&key);
                if key.is_empty() {
                    return Err(Error::Model("the Anthropic key file is empty".into()));
                }
                anthropic(url, model, key, *timeout, system, user, max_tokens)
            }
        }
    }
}

fn message(role: &str, content: &str) -> Py {
    dict([("role", role.into()), ("content", content.into())])
}

fn model_error(text: &str) -> Error {
    Error::Model(text.to_owned())
}

fn queue(
    url: &str,
    model: &str,
    timeout: Duration,
    system: &str,
    user: &str,
    max_tokens: i64,
) -> Result<String> {
    let messages = Py::List(vec![message("system", system), message("user", user)]);
    let payload = dict([
        ("model", model.into()),
        ("messages", messages),
        ("max_tokens", max_tokens.into()),
        ("temperature", Py::Int(0)),
        ("reasoning_effort", "none".into()),
    ]);
    let reply = request_json("POST", url, Some(&payload), &[], timeout)
        .map_err(|e| Error::Model(format!("model queue unavailable: {e}")))?;
    let content = match reply.get("choices") {
        Some(Py::List(c)) => c.first().and_then(|c| c.get("message")?.get("content")),
        _ => None,
    }
    .ok_or_else(|| model_error("model queue reply has no message content"))?;
    let text = content.as_str().map(trim).unwrap_or_default();
    if text.is_empty() {
        return Err(model_error("model queue returned an empty message"));
    }
    Ok(text.to_owned())
}

/// No sampling parameters; the model thinks by default, so the cap leaves room for it.
fn anthropic(
    url: &str,
    model: &str,
    key: &str,
    timeout: Duration,
    system: &str,
    user: &str,
    max_tokens: i64,
) -> Result<String> {
    let payload = dict([
        ("model", model.into()),
        ("max_tokens", (max_tokens + THINKING_HEADROOM).into()),
        ("output_config", dict([("effort", "low".into())])),
        ("system", system.into()),
        ("messages", Py::List(vec![message("user", user)])),
    ]);
    let headers = [("x-api-key", key), ("anthropic-version", "2023-06-01")];
    let reply = request_json("POST", url, Some(&payload), &headers, timeout)
        .map_err(|e| Error::Model(format!("Anthropic API unavailable: {e}")))?;
    let Some(blocks) = reply.get("content") else {
        return Err(model_error("Anthropic reply has no content"));
    };
    let stop = reply.get("stop_reason").and_then(Py::as_str);
    if stop == Some("refusal") {
        let category = reply
            .get("stop_details")
            .and_then(|d| d.get("category"))
            .filter(|c| c.truthy())
            .map_or_else(|| "no category".to_owned(), Py::to_str);
        return Err(Error::Model(format!(
            "Anthropic declined the request ({category})"
        )));
    }
    let text: String = match blocks {
        Py::List(blocks) => blocks
            .iter()
            .filter(|b| b.get("type").and_then(Py::as_str) == Some("text"))
            .filter_map(|b| b.get("text").and_then(Py::as_str))
            .collect(),
        _ => String::new(),
    };
    if trim(&text).is_empty() {
        return Err(model_error(if stop == Some("max_tokens") {
            "Anthropic ran out of max_tokens before any text"
        } else {
            "Anthropic returned an empty message"
        }));
    }
    Ok(trim(&text).to_owned())
}

#[cfg(test)]
mod tests {
    use super::Client;
    use std::io::{Read, Write};
    use std::net::TcpListener;
    use std::time::Duration;

    /// Answer one request with `body`; returns what was asked.
    fn stub(body: &'static str) -> (String, std::thread::JoinHandle<String>) {
        let listener = TcpListener::bind("127.0.0.1:0").expect("bind");
        let url = format!(
            "http://{}/v1/messages",
            listener.local_addr().expect("addr")
        );
        let served = std::thread::spawn(move || {
            let (mut stream, _) = listener.accept().expect("accept");
            let mut asked = Vec::new();
            let mut chunk = [0; 4096];
            while !asked.ends_with(b"}]}") {
                let n = stream.read(&mut chunk).expect("read");
                assert!(n > 0, "closed early");
                asked.extend_from_slice(&chunk[..n]);
            }
            write!(
                stream,
                "HTTP/1.1 200 OK\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                body.len()
            )
            .expect("write");
            String::from_utf8(asked).expect("utf-8")
        });
        (url, served)
    }

    #[test]
    fn the_hosted_call_sends_the_key_and_reads_only_the_text_blocks() {
        let (url, served) =
            stub(r#"{"content":[{"type":"thinking","text":"no"},{"type":"text","text":" yes "}]}"#);
        let key = iris_core::scratch::Scratch::new("memory-key").expect("scratch");
        std::fs::write(key.join("k"), "not-a-key\n").expect("key");
        let client = Client::Anthropic {
            key_file: key.join("k"),
            model: "m".into(),
            url,
            timeout: Duration::from_secs(5),
        };
        assert_eq!(client.complete("s", "u", 400).expect("answer"), "yes");
        let asked = served.join().expect("served").to_lowercase();
        assert!(asked.contains("x-api-key: not-a-key"));
        assert!(asked.contains("anthropic-version: 2023-06-01"));
        assert!(asked.contains(r#""max_tokens": 2448, "output_config": {"effort": "low"}"#));
        assert!(!asked.contains("temperature"));
    }
}
