//! One chat completion, and what a failure of it means: down (back off) or just slow or odd.

use std::io::{self, Read};
use std::time::Duration;

use serde_json::Value;
use ureq::unversioned::resolver::DefaultResolver;
use ureq::unversioned::transport::{Connector, DefaultConnector};

use crate::pyfmt::{ascii_string, errno_text};
use crate::rules::{system_prompt, user_prompt, Line, Turn};
use crate::socket::PerOperation;

/// The largest answer read: a chat completion of eight tokens is far smaller.
const MAX_BODY: u64 = 1 << 20;

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ModelError {
    pub message: String,
    /// The model looks down, as opposed to slow or odd.
    pub connection: bool,
}

/// What is asked.
pub struct Question<'a> {
    pub url: &'a str,
    pub model: &'a str,
    pub context: &'a [Line],
    pub text: &'a str,
    pub dialog: Option<&'a [Turn]>,
    pub timeout_s: f64,
}

/// The request body, byte for byte what `json.dumps` makes of the Python judge's.
pub fn request_body(question: &Question) -> String {
    let system = system_prompt(question.dialog.is_some());
    let user = user_prompt(question.context, question.text, question.dialog);
    format!(
        "{{\"model\": {}, \"messages\": [{{\"role\": \"system\", \"content\": {}}}, \
         {{\"role\": \"user\", \"content\": {}}}], \"temperature\": 0, \"max_tokens\": 8, \
         \"chat_template_kwargs\": {{\"enable_thinking\": false}}}}",
        ascii_string(question.model),
        ascii_string(&system),
        ascii_string(&user),
    )
}

fn down(message: String) -> ModelError {
    ModelError {
        message,
        connection: true,
    }
}

fn odd(message: String) -> ModelError {
    ModelError {
        message,
        connection: false,
    }
}

fn io_failure(error: &io::Error) -> ModelError {
    use io::ErrorKind as Kind;
    match error.kind() {
        Kind::TimedOut | Kind::WouldBlock => odd("timeout: timed out".into()),
        Kind::UnexpectedEof => {
            down("bad answer: Remote end closed connection without response".into())
        }
        Kind::ConnectionReset | Kind::ConnectionAborted | Kind::BrokenPipe => {
            down(format!("bad answer: {}", errno_text(error)))
        }
        _ => down(errno_text(error)),
    }
}

fn failure(error: ureq::Error) -> ModelError {
    use ureq::Timeout;
    match error {
        ureq::Error::StatusCode(code) => ModelError {
            message: format!("http {code}"),
            connection: code >= 500,
        },
        ureq::Error::Timeout(Timeout::Connect | Timeout::Resolve) => odd("timed out".into()),
        ureq::Error::Timeout(_) => odd("timeout: timed out".into()),
        ureq::Error::Io(e) => io_failure(&e),
        ureq::Error::HostNotFound => down("[Errno -2] Name or service not known".into()),
        ureq::Error::ConnectionFailed => down("connection failed".into()),
        ureq::Error::Protocol(e) => down(format!("bad answer: {e}")),
        other @ (ureq::Error::BadUri(_) | ureq::Error::Http(_)) => odd(format!("{other}")),
        other => down(format!("{other}")),
    }
}

/// `str()` of `payload["choices"][0]["message"]["content"]`.
fn content(payload: &Value) -> Result<String, String> {
    let choices = payload.get("choices").ok_or("'choices'")?;
    let first = choices.get(0).ok_or("list index out of range")?;
    let message = first.get("message").ok_or("'message'")?;
    Ok(match message.get("content").ok_or("'content'")? {
        Value::String(s) => s.clone(),
        Value::Null => "None".into(),
        Value::Bool(true) => "True".into(),
        Value::Bool(false) => "False".into(),
        other => other.to_string(),
    })
}

fn agent(timeout_s: f64) -> ureq::Agent {
    let limit = Duration::try_from_secs_f64(timeout_s).ok();
    let config = ureq::Agent::config_builder()
        .timeout_resolve(limit)
        .timeout_connect(limit)
        // a new connection each time: a pooled one the server dropped would be a false error
        .max_idle_connections(0)
        .build();
    // Python's timeout is per socket operation, not for the whole answer
    let connector = DefaultConnector::new().chain(PerOperation(limit));
    ureq::Agent::with_parts(config, connector, DefaultResolver::default())
}

/// The model's reply text.
pub fn ask(question: &Question) -> Result<String, ModelError> {
    let mut response = agent(question.timeout_s)
        .post(question.url)
        .header("Content-Type", "application/json")
        .send(request_body(question).as_bytes())
        .map_err(failure)?;
    let mut body = Vec::new();
    response
        .body_mut()
        .as_reader()
        .take(MAX_BODY)
        .read_to_end(&mut body)
        .map_err(|e| failure(e.into()))?;
    let payload: Value =
        serde_json::from_slice(&body).map_err(|e| odd(format!("bad answer: {e}")))?;
    content(&payload).map_err(|e| odd(format!("bad answer: {e}")))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn content_is_read_as_str_reads_it() {
        let of = |text: &str| content(&serde_json::from_str(text).expect("json"));
        assert_eq!(
            of(r#"{"choices":[{"message":{"content":"YES"}}]}"#),
            Ok("YES".into())
        );
        assert_eq!(
            of(r#"{"choices":[{"message":{"content":null}}]}"#),
            Ok("None".into())
        );
        assert_eq!(
            of(r#"{"choices":[]}"#),
            Err("list index out of range".into())
        );
        assert_eq!(of(r#"{}"#), Err("'choices'".into()));
    }

    #[test]
    fn a_server_error_is_down_and_a_timeout_is_not() {
        assert_eq!(
            failure(ureq::Error::StatusCode(502)),
            down("http 502".into())
        );
        assert_eq!(
            failure(ureq::Error::StatusCode(404)),
            odd("http 404".into())
        );
        let refused = io::Error::from_raw_os_error(libc::ECONNREFUSED);
        assert_eq!(
            io_failure(&refused),
            down("[Errno 111] Connection refused".into())
        );
        let slow = io::Error::from(io::ErrorKind::TimedOut);
        assert_eq!(io_failure(&slow), odd("timeout: timed out".into()));
    }
}
