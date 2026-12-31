//! The HTTP server of the phone endpoint. One request a connection, each in its own thread. The
//! token is checked before anything else, whatever the method and the path are, and every limit is
//! checked before what it limits is read.

use std::io::{self, BufRead, BufReader, Read, Write};
use std::net::{Shutdown, TcpListener, TcpStream};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use iris_core::text::{py_repr, trim};
use serde_json::{json, Value};

use super::brain::Brain;
use super::ear::Ear;
use super::tokens::Tokens;
use super::wav;
use crate::clock::{guarded, http_date, lock, log};
use crate::fault::io_kind;
use crate::http::Timed;
use crate::relay::Relay;
use crate::rx;

/// The largest body: a minute of audio and the header an Apple recorder writes.
const BODY_MOST: usize = wav::PCM_MOST + 65_536;
/// `/v1/ask` requests handled at once; the next one is refused as busy.
const AT_ONCE: usize = 3;
/// A read or write that stalls this long ends the request, and all of a body has this long.
const STALL: Duration = Duration::from_secs(30);
/// The request line and the headers have this long in all.
const HEAD_WAIT: Duration = Duration::from_secs(10);
/// Connections open at once; a further one is closed.
const CONNECTIONS_MOST: usize = 32;
const BODY_WAIT: Duration = Duration::from_secs(60);
/// After an early answer this much of the rest of the body is read, for this long, so that the
/// client can read the answer instead of meeting a reset.
const LINGER_MOST: usize = 4 * 1024 * 1024;
const LINGER: Duration = Duration::from_secs(5);
const TEXT_MOST: usize = 2000;
const LINE_MOST: usize = 65_536;
const HEADERS_MOST: usize = 100;
/// Characters of a journal line that holds what a client sent.
const LOG_MOST: usize = 300;
const WAV_TYPES: [&str; 4] = [
    "audio/wav",
    "audio/x-wav",
    "audio/wave",
    "application/octet-stream",
];
const METHODS: [&str; 7] = ["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS", "HEAD"];

/// The endpoint: what its requests share.
pub struct Phone {
    pub ear: Arc<Ear>,
    pub tokens: Tokens,
    brain: Brain,
    asks: Arc<Places>,
}

impl Phone {
    pub fn new(relay: Arc<Relay>) -> Phone {
        let config = relay.shared.config.phone.clone();
        Phone {
            tokens: Tokens::new(config.tokens.clone()),
            ear: Ear::new(config),
            brain: Brain::new(relay),
            asks: Places::new(AT_ONCE),
        }
    }
}

/// How many places are free of a number of them.
struct Places(Mutex<usize>);

/// One place, given back when it is dropped.
struct Place(Arc<Places>);

impl Places {
    fn new(count: usize) -> Arc<Places> {
        Arc::new(Places(Mutex::new(count)))
    }

    fn take(self: &Arc<Self>) -> Option<Place> {
        let mut free = lock(&self.0);
        *free = free.checked_sub(1)?;
        Some(Place(Arc::clone(self)))
    }
}

impl Drop for Place {
    fn drop(&mut self) {
        *lock(&self.0 .0) += 1;
    }
}

/// Answer every connection of `listener`, [`CONNECTIONS_MOST`] at a time: the relay's own files and
/// sockets come out of the same limit as these connections, so without a cap a client that only
/// opens them would silence the desk.
pub fn serve(listener: &TcpListener, phone: &Arc<Phone>) {
    let places = Places::new(CONNECTIONS_MOST);
    let mut told: Option<Instant> = None;
    for stream in listener.incoming() {
        let Ok(stream) = stream else {
            // out of descriptors, most likely: let a request end first
            std::thread::sleep(Duration::from_millis(100));
            continue;
        };
        let Some(place) = places.take() else {
            if told.is_none_or(|at| at.elapsed() > Duration::from_secs(60)) {
                told = Some(Instant::now());
                log(&format!(
                    "phone: {CONNECTIONS_MOST} connections are open, more are refused"
                ));
            }
            continue; // which closes it
        };
        let phone = Arc::clone(phone);
        // a thread that cannot start costs this connection and not, as elsewhere, the relay
        let _ = std::thread::Builder::new().spawn(move || {
            let _place = place;
            guarded("phone connection", || {
                match Request::answer(&phone, stream) {
                    Err(e) if io_kind(&e) == "TimeoutError" => note("request timed out"),
                    _ => {} // a client that goes away in the middle is nobody's failure
                }
            });
        });
    }
}

/// A journal line. What it holds came from a client, even one without a token, so only printable
/// ASCII is kept.
fn note(line: &str) {
    let shown = format!("phone: http {line}");
    let kept = shown
        .chars()
        .map(|c| if (' '..='~').contains(&c) { c } else { '?' });
    log(&kept.take(LOG_MOST).collect::<String>());
}

fn reason(status: u16) -> &'static str {
    match status {
        200 => "OK",
        400 => "Bad Request",
        401 => "Unauthorized",
        404 => "Not Found",
        408 => "Request Timeout",
        411 => "Length Required",
        413 => "Content Too Large",
        415 => "Unsupported Media Type",
        503 => "Service Unavailable",
        _ => "Internal Server Error",
    }
}

fn error(why: &str) -> Value {
    json!({ "error": why })
}

/// The name, in lower case, and the value of a header line, `None` when it is none.
fn header(line: &str) -> Option<(String, String)> {
    let (name, value) = line.split_once(':')?;
    let value = value.trim_matches([' ', '\t']).to_string();
    let plain = name.bytes().all(|b| b.is_ascii_graphic());
    plain.then(|| (name.to_ascii_lowercase(), value))
}

/// The path and the query of a request target: an origin with it, a fragment and the slashes
/// before the path go. `None` for an origin in brackets, which no client of this endpoint sends.
fn target(raw: &str) -> Option<(String, String)> {
    let raw = raw.split('#').next().unwrap_or("");
    let (path, query) = raw.split_once('?').unwrap_or((raw, ""));
    let path = match rx!(r"^[A-Za-z][A-Za-z0-9+.-]*://[^/]*").and_then(|p| p.find(path)) {
        Some(origin) if origin.as_str().contains(['[', ']']) => return None,
        Some(origin) => &path[origin.end()..],
        None => path,
    };
    let path = match path.strip_prefix("//") {
        Some(rest) => format!("/{}", rest.trim_start_matches('/')),
        None => path.to_string(),
    };
    Some((path, query.to_string()))
}

/// `path` without the mount point the proxy may leave on it.
fn unmounted(path: &str) -> &str {
    match path.strip_prefix("/iris") {
        Some("") => "/",
        Some(rest) if rest.starts_with('/') => rest,
        _ => path,
    }
}

/// Whether `query` gives `name` once, as `value`.
fn is_given(query: &str, name: &str, value: &str) -> bool {
    let given = query.split('&').filter_map(|pair| pair.split_once('='));
    let mut values = given.filter(|(n, v)| *n == name && !v.is_empty());
    values.next().is_some_and(|(_, v)| v == value) && values.next().is_none()
}

/// A length in plain digits.
fn length(raw: &str) -> Option<usize> {
    let plain = !raw.is_empty() && raw.len() < 12 && raw.bytes().all(|b| b.is_ascii_digit());
    raw.parse().ok().filter(|_| plain)
}

/// What a request asks.
struct Ask {
    text: String,
    /// Whether her voice is wanted with the answer.
    audio: bool,
    /// Whether a person started the recording or typed the text.
    press: bool,
}

/// The ask in a JSON body.
fn json_ask(body: &[u8]) -> Result<Ask, String> {
    let body = body.strip_prefix(b"\xEF\xBB\xBF").unwrap_or(body);
    let body: Value = serde_json::from_slice(body).map_err(|_| "body is not JSON")?;
    let body = body.as_object().ok_or("body is not an object")?;
    let text = body.get("text").and_then(Value::as_str).unwrap_or("");
    if trim(text).is_empty() || text.chars().count() > TEXT_MOST {
        return Err(format!("text is 1 to {TEXT_MOST} characters"));
    }
    let flag = |name: &str, default: bool| match body.get(name) {
        None => Ok(default),
        Some(value) => value
            .as_bool()
            .ok_or_else(|| format!("{name} is true or false")),
    };
    Ok(Ask {
        text: text.to_string(),
        audio: flag("audio", true)?,
        press: flag("press", false)?,
    })
}

/// A request that is answered.
struct Request<'a> {
    phone: &'a Phone,
    stream: BufReader<Timed>,
    method: String,
    path: String,
    query: String,
    /// Names in lower case.
    headers: Vec<(String, String)>,
    device: String,
}

/// Why a request is no HTTP the server takes: the status and the text.
type Broken = (u16, String);

impl<'a> Request<'a> {
    /// Read the request on `stream` and answer it.
    fn answer(phone: &'a Phone, stream: TcpStream) -> io::Result<()> {
        let end = Instant::now() + HEAD_WAIT;
        let mut request = Request {
            phone,
            stream: BufReader::new(Timed::new(stream, STALL, Some(end))?),
            method: "-".to_string(),
            path: "-".to_string(),
            query: String::new(),
            headers: Vec::new(),
            device: "-".to_string(),
        };
        let head = request.read_head()?;
        request.stream.get_mut().endless(STALL)?;
        match head {
            None => Ok(()), // the client said nothing
            Some(Ok(())) => request.dispatch(),
            Some(Err((status, why))) => request.send_page(status, &why),
        }
    }

    /// One line of the head, `None` when it is too long.
    fn line(&mut self) -> io::Result<Option<String>> {
        let mut line = Vec::new();
        let limit = LINE_MOST as u64 + 1;
        (&mut self.stream)
            .take(limit)
            .read_until(b'\n', &mut line)?;
        // each byte is a character, as headers have been read since the beginning
        let text: String = line.iter().map(|b| char::from(*b)).collect();
        Ok((line.len() <= LINE_MOST).then(|| text.trim_end_matches(['\r', '\n']).to_string()))
    }

    /// Read the request line and the headers.
    fn read_head(&mut self) -> io::Result<Option<Result<(), Broken>>> {
        if self.stream.fill_buf()?.is_empty() {
            return Ok(None);
        }
        let Some(first) = self.line()? else {
            return Ok(Some(Err((414, "URI Too Long".to_string()))));
        };
        if first.is_empty() {
            return Ok(None);
        }
        let (method, raw) = match request_line(&first) {
            Ok(parts) => parts,
            Err(broken) => return Ok(Some(Err(broken))),
        };
        // the journal names only a method it knows: anything else may be a token
        let known = METHODS.contains(&method.as_str());
        if known {
            self.method.clone_from(&method);
        }
        let mut over = false;
        for count in 1.. {
            let Some(line) = self.line()? else {
                return Ok(Some(Err((431, "Line too long".to_string()))));
            };
            if line.is_empty() {
                break;
            }
            if count >= HEADERS_MOST {
                return Ok(Some(Err((431, "Too many headers".to_string()))));
            }
            // a line that is no header ends them, as if a blank line had come before it
            over |= !line.starts_with([' ', '\t']) && header(&line).is_none();
            self.headers.extend(header(&line).filter(|_| !over));
        }
        if !known {
            let why = format!("Unsupported method ({})", py_repr(&method));
            return Ok(Some(Err((501, why))));
        }
        let Some((path, query)) = target(&raw) else {
            return Ok(Some(Err((400, "Bad request target".to_string()))));
        };
        self.path = unmounted(&path).to_string();
        self.query = query;
        Ok(Some(Ok(())))
    }

    fn header(&self, name: &str) -> Option<&str> {
        let found = self.headers.iter().find(|(n, _)| n == name);
        found.map(|(_, v)| v.as_str())
    }

    // ---- answers ----

    fn send(&mut self, status: &str, headers: &str, body: &str) -> io::Result<()> {
        let head = format!(
            "HTTP/1.0 {status}\r\nServer: iris\r\nDate: {}\r\n{headers}Content-Length: {}\r\nConnection: close\r\n\r\n",
            http_date(),
            body.len()
        );
        let out = self.stream.get_mut().stream();
        out.write_all(head.as_bytes())?;
        out.write_all(body.as_bytes())?;
        out.flush()
    }

    /// The answer to a request that is no HTTP the server takes.
    fn send_page(&mut self, status: u16, why: &str) -> io::Result<()> {
        self.note_status(status); // and no more: what cannot be read may hold a token
                                  // the text may hold what the client sent: one line of printable ASCII
        let why: String = why.chars().filter(|c| (' '..='~').contains(c)).collect();
        let page = format!("Error code: {status}\n");
        self.send(
            &format!("{status} {why}"),
            "Content-Type: text/html;charset=utf-8\r\n",
            &page,
        )
    }

    fn note_status(&self, status: u16) {
        let (method, path, device) = (&self.method, &self.path, &self.device);
        note(&format!("{method} {path} {status} device {device}"));
    }

    fn send_json(&mut self, status: u16, body: &Value) -> io::Result<()> {
        self.note_status(status);
        let who = if status == 401 {
            "WWW-Authenticate: Bearer\r\n"
        } else {
            ""
        };
        let headers = format!("Content-Type: application/json\r\nCache-Control: no-store\r\n{who}");
        let status = format!("{status} {}", reason(status));
        self.send(&status, &headers, &body.to_string())
    }

    /// Answer before the body was read, and drop what still comes of it.
    fn refuse(&mut self, status: u16, why: &str) -> io::Result<()> {
        self.send_json(status, &error(why))?;
        let connection = self.stream.get_mut();
        connection.stream().shutdown(Shutdown::Write)?;
        connection.endless(Duration::from_secs(1))?;
        let declared = self.header("content-length").and_then(length);
        let mut left = declared.unwrap_or(0).min(LINGER_MOST);
        let end = Instant::now() + LINGER;
        while left > 0 && Instant::now() < end {
            let got = self.stream.fill_buf()?.len().min(left);
            if got == 0 {
                break;
            }
            self.stream.consume(got);
            left -= got;
        }
        Ok(())
    }

    // ---- the request ----

    fn dispatch(&mut self) -> io::Result<()> {
        let Some(device) = self.bearer() else {
            return self.refuse(401, "unauthorized");
        };
        self.device = device;
        match (self.method.as_str(), self.path.as_str()) {
            ("GET", "/v1/ping") => {
                let pong = json!({"ok": true, "device": self.device});
                self.send_json(200, &pong)
            }
            ("POST", "/v1/ask") => {
                let Some(_place) = self.phone.asks.take() else {
                    return self.refuse(503, "busy");
                };
                self.ask()
            }
            _ => self.refuse(404, "not found"),
        }
    }

    /// The device whose token the request carries.
    fn bearer(&self) -> Option<String> {
        let (scheme, token) = self.header("authorization")?.split_once(' ')?;
        let bearer = scheme.eq_ignore_ascii_case("bearer");
        bearer.then(|| self.phone.tokens.device(trim(token)))?
    }

    /// The body, or the status and the reason it is refused with.
    fn body(&mut self) -> Result<Vec<u8>, (u16, &'static str)> {
        let declared = trim(self.header("content-length").unwrap_or(""));
        let wanted = length(declared).ok_or((411, "Content-Length required"))?;
        if wanted > BODY_MOST {
            return Err((413, "too large"));
        }
        let (mut body, end) = (Vec::new(), Instant::now() + BODY_WAIT);
        while body.len() < wanted {
            let more = match self.stream.fill_buf() {
                Ok(more) if Instant::now() < end => more,
                _ => &[], // stalled, cut off or too slow
            };
            let got = more.len().min(wanted - body.len());
            if got == 0 {
                return Err((408, "request body incomplete"));
            }
            body.extend_from_slice(&more[..got]);
            self.stream.consume(got);
        }
        Ok(body)
    }

    fn ask(&mut self) -> io::Result<()> {
        let started = Instant::now();
        if WAV_TYPES.contains(&self.kind().as_str()) {
            self.phone.ear.load_ahead();
        }
        let body = match self.body() {
            Ok(body) => body,
            Err((status, why)) => return self.refuse(status, why),
        };
        let answered = guarded("phone request", || self.reply(&body));
        let (status, mut reply) = answered.unwrap_or_else(|| (500, error("internal")));
        if status == 200 {
            reply["ms"] = json!(started.elapsed().as_millis() as u64);
        }
        self.send_json(status, &reply)
    }

    /// The content type of the request, without its parameters.
    fn kind(&self) -> String {
        let kind = self.header("content-type").unwrap_or("");
        trim(kind.split(';').next().unwrap_or("")).to_ascii_lowercase()
    }

    /// What is asked in `body`, or the answer that refuses it.
    fn read_ask(&self, body: &[u8]) -> Result<Ask, (u16, Value)> {
        let kind = self.kind();
        if kind == "application/json" {
            return json_ask(body).map_err(|why| (400, error(&why)));
        }
        if !WAV_TYPES.contains(&kind.as_str()) {
            return Err((415, error("send audio/wav or application/json")));
        }
        let pcm = wav::samples(body).map_err(|why| (415, error(&why)))?;
        let text = self.phone.ear.hear(pcm).map_err(|why| {
            log(&format!("phone: transcriber failed: {why}"));
            (503, error("speech to text unavailable"))
        })?;
        Ok(Ask {
            text,
            audio: !is_given(&self.query, "audio", "0"),
            press: is_given(&self.query, "press", "1"),
        })
    }

    fn reply(&self, body: &[u8]) -> (u16, Value) {
        let ask = match self.read_ask(body) {
            Ok(ask) => ask,
            Err(refused) => return refused,
        };
        let brain = &self.phone.brain;
        let mut reply = brain.ask(&self.device, &ask.text, ask.press);
        let spoken = reply["spoken"].as_str().unwrap_or("");
        let voice = if ask.audio && !spoken.is_empty() {
            brain.say(spoken)
        } else {
            None
        };
        reply["audio"] = json!(voice.map(|wav| wav::base64(&wav)));
        (200, reply)
    }
}

/// The method and the target of a request line.
fn request_line(line: &str) -> Result<(String, String), Broken> {
    let words: Vec<&str> = line.split_whitespace().collect();
    let [method, target, version] = words[..] else {
        return Err((400, format!("Bad request syntax ({})", py_repr(line))));
    };
    let number = version
        .strip_prefix("HTTP/")
        .and_then(|v| v.split_once('.'));
    let digits = |t: &str| (t.len() <= 10).then(|| t.parse::<u64>().ok())?;
    match number.and_then(|(major, minor)| digits(major).zip(digits(minor))) {
        None => Err((400, format!("Bad request version ({})", py_repr(version)))),
        Some((major, _)) if major >= 2 => {
            let given = version.trim_start_matches("HTTP/");
            Err((505, format!("Invalid HTTP version ({given})")))
        }
        Some(_) => Ok((method.to_string(), target.to_string())),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_target_is_a_path_and_a_query() {
        for (raw, path, query) in [
            ("/v1/ask?audio=0#x", "/v1/ask", "audio=0"),
            ("//v1/ping", "/v1/ping", ""),
            ("http://host:1/iris/v1/ping?a", "/iris/v1/ping", "a"),
            ("*", "*", ""),
        ] {
            let want = (path.to_string(), query.to_string());
            assert_eq!(target(raw), Some(want));
        }
        assert_eq!(target("http://[::1/v1/ping"), None);
        for (path, want) in [("/iris", "/"), ("/iris/v1", "/v1"), ("/irisx", "/irisx")] {
            assert_eq!(unmounted(path), want);
        }
    }

    #[test]
    fn a_flag_counts_when_it_is_given_once() {
        assert!(is_given("a=b&press=1", "press", "1"));
        for query in [
            "",
            "press",
            "press=",
            "press=1&press=1",
            "xpress=1",
            "press=11",
        ] {
            assert!(!is_given(query, "press", "1"), "{query}");
        }
    }

    #[test]
    fn a_length_is_plain_digits() {
        assert_eq!(length("12"), Some(12));
        for raw in ["", "-1", "+1", "1_0", "0x1", "123456789012"] {
            assert_eq!(length(raw), None, "{raw}");
        }
    }
}
