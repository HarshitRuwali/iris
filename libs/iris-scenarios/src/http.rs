//! A small HTTP/1.1 server on `std::net::TcpListener`, enough for the two fakes (the agent
//! gateway and the fast tier).
//!
//! It was hand-rolled rather than taken from a crate because the clients are fixed and simple:
//! the relay's Python code sends one request per connection with a `Content-Length` body (the
//! standard library's `urllib` and `http.client`), and every answer here ends by closing the
//! connection, so no chunked encoding, keep-alive or pipelining is needed. A streamed answer
//! (server-sent events) is a header block followed by the body written piece by piece with a
//! delay before each, ended by the close. If a client with other needs ever appears, this is
//! the module to replace with a crate.
//!
//! The listener binds `127.0.0.1` on port 0, so it can only be reached from this machine and
//! never collides with a live service.

use std::io::{BufRead, BufReader, Read, Write};
use std::net::{Shutdown, TcpListener, TcpStream};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Condvar, Mutex, PoisonError};
use std::thread::{self, JoinHandle};
use std::time::{Duration, Instant};

use crate::error::{with_context, Result};

/// The most body bytes read from one request.
const MAX_BODY: usize = 4 * 1024 * 1024;
/// How long a connection may take to send its request.
const READ_TIMEOUT: Duration = Duration::from_secs(10);
/// The pause between checks of the stop flag while the server sleeps or accepts.
const SLICE: Duration = Duration::from_millis(5);

/// One request as the handler sees it.
#[derive(Clone, Debug)]
pub struct Request {
    /// `GET`, `POST`, ...
    pub method: String,
    /// The path and query, as sent.
    pub path: String,
    /// The headers, names lower-cased.
    pub headers: Vec<(String, String)>,
    /// The body.
    pub body: Vec<u8>,
}

impl Request {
    /// The value of header `name` (lower case).
    pub fn header(&self, name: &str) -> Option<&str> {
        self.headers
            .iter()
            .find(|(k, _)| k == name)
            .map(|(_, v)| v.as_str())
    }

    /// The body as text.
    pub fn text(&self) -> String {
        String::from_utf8_lossy(&self.body).into_owned()
    }
}

/// A gate a streamed body can wait at: closed until something opens it (the gateway opens a
/// run's gate when an approval answer for the run arrives).
#[derive(Debug, Default)]
pub struct Gate {
    open: Mutex<bool>,
    changed: Condvar,
}

impl Gate {
    /// A closed gate.
    pub fn new() -> Arc<Gate> {
        Arc::new(Gate::default())
    }

    /// Open the gate for good.
    pub fn open(&self) {
        *self.open.lock().unwrap_or_else(PoisonError::into_inner) = true;
        self.changed.notify_all();
    }

    /// Wait until the gate is open, at most `max`, giving up when `stop` is set. True when open.
    pub fn wait(&self, max: Duration, stop: &AtomicBool) -> bool {
        let deadline = Instant::now() + max;
        let mut open = self.open.lock().unwrap_or_else(PoisonError::into_inner);
        while !*open {
            let now = Instant::now();
            if now >= deadline || stop.load(Ordering::SeqCst) {
                return false;
            }
            let wait = SLICE.min(deadline - now);
            let (guard, _) = self
                .changed
                .wait_timeout(open, wait)
                .unwrap_or_else(PoisonError::into_inner);
            open = guard;
        }
        true
    }
}

/// One piece of a streamed body: wait for its gate if it has one, wait `delay_ms`, then send
/// `bytes`.
#[derive(Clone, Debug)]
pub struct Chunk {
    /// Milliseconds to wait before the bytes go out.
    pub delay_ms: u64,
    /// The bytes.
    pub bytes: Vec<u8>,
    /// A gate that must be open before the piece goes out.
    pub gate: Option<Arc<Gate>>,
}

impl Chunk {
    /// A piece with no gate.
    pub fn new(delay_ms: u64, bytes: Vec<u8>) -> Chunk {
        Chunk {
            delay_ms,
            bytes,
            gate: None,
        }
    }
}

/// The longest a streamed answer waits at a gate.
const GATE_MAX: Duration = Duration::from_secs(150);

/// What the handler answers.
#[derive(Clone, Debug)]
pub enum Reply {
    /// A complete answer with a JSON body.
    Json {
        /// The status code.
        status: u16,
        /// The body.
        body: String,
    },
    /// A streamed answer: the header block, then the chunks, then the close. With
    /// `declared_length` the header promises that many bytes: when fewer are sent the client
    /// sees a broken stream instead of a clean end.
    Stream {
        /// The status code.
        status: u16,
        /// The pieces.
        chunks: Vec<Chunk>,
        /// Milliseconds to keep the connection open after the last piece.
        linger_ms: u64,
        /// A promised body length that the pieces do not reach, or `None` for a clean end.
        declared_length: Option<usize>,
    },
    /// A good status line and then header lines, a few a second, that never end for `ms`.
    SlowHead {
        /// Milliseconds until the head ends, with an empty body.
        ms: u64,
    },
    /// Wait `ms`, then close without answering.
    HangThenClose {
        /// Milliseconds to wait.
        ms: u64,
    },
    /// Answer after waiting `ms`.
    Delayed {
        /// Milliseconds to wait before the answer goes out.
        ms: u64,
        /// The answer.
        then: Box<Reply>,
    },
}

/// The handler of a server: a request in, a reply out. It runs on one thread per connection.
pub type Handler = Arc<dyn Fn(Request) -> Reply + Send + Sync>;

/// A handler that calls `method` on `fake` for every request.
pub fn handler_for<T: Send + Sync + 'static>(
    fake: &Arc<T>,
    method: fn(&T, &Request) -> Reply,
) -> Handler {
    let fake = Arc::clone(fake);
    Arc::new(move |req| method(&fake, &req))
}

/// A running server. Dropping it stops it.
pub struct Server {
    port: u16,
    stop: Arc<AtomicBool>,
    accept: Option<JoinHandle<()>>,
}

impl Server {
    /// Start a server on `127.0.0.1`, port 0, answering with `handler`.
    pub fn start(handler: Handler) -> Result<Server> {
        let listener = with_context(TcpListener::bind("127.0.0.1:0"), "binding the fake server")?;
        let port = with_context(listener.local_addr(), "reading the fake server's port")?.port();
        with_context(
            listener.set_nonblocking(true),
            "configuring the fake server",
        )?;
        let stop = Arc::new(AtomicBool::new(false));
        let flag = Arc::clone(&stop);
        let accept = thread::spawn(move || accept_loop(&listener, &handler, &flag));
        Ok(Server {
            port,
            stop,
            accept: Some(accept),
        })
    }

    /// Start a server that answers every request with `method` called on `fake`.
    pub fn start_for<T: Send + Sync + 'static>(
        fake: &Arc<T>,
        method: fn(&T, &Request) -> Reply,
    ) -> Result<Server> {
        Server::start(handler_for(fake, method))
    }

    /// The port it listens on.
    pub fn port(&self) -> u16 {
        self.port
    }

    /// Stop accepting and tell running answers to end.
    pub fn stop(&mut self) {
        self.stop.store(true, Ordering::SeqCst);
        if let Some(handle) = self.accept.take() {
            let _ = handle.join();
        }
    }
}

impl Drop for Server {
    fn drop(&mut self) {
        self.stop();
    }
}

fn accept_loop(listener: &TcpListener, handler: &Handler, stop: &Arc<AtomicBool>) {
    while !stop.load(Ordering::SeqCst) {
        match listener.accept() {
            Ok((stream, _)) => {
                let handler = Arc::clone(handler);
                let stop = Arc::clone(stop);
                thread::spawn(move || serve_connection(stream, &handler, &stop));
            }
            Err(_) => thread::sleep(SLICE),
        }
    }
}

fn serve_connection(stream: TcpStream, handler: &Handler, stop: &AtomicBool) {
    if stream.set_nonblocking(false).is_err() {
        return;
    }
    let _ = stream.set_read_timeout(Some(READ_TIMEOUT));
    let Ok(read_half) = stream.try_clone() else {
        return;
    };
    let Some(request) = read_request(&mut BufReader::new(read_half)) else {
        return;
    };
    let reply = handler(request);
    let mut out = stream;
    write_reply(&mut out, reply, stop);
    let _ = out.shutdown(Shutdown::Both);
}

fn read_request(reader: &mut BufReader<TcpStream>) -> Option<Request> {
    let mut line = String::new();
    reader.read_line(&mut line).ok()?;
    let mut parts = line.split_whitespace();
    let method = parts.next()?.to_string();
    let path = parts.next()?.to_string();
    let mut headers = Vec::new();
    loop {
        let mut header = String::new();
        let n = reader.read_line(&mut header).ok()?;
        let trimmed = header.trim_end();
        if n == 0 || trimmed.is_empty() {
            break;
        }
        let (name, value) = trimmed.split_once(':')?;
        headers.push((name.trim().to_ascii_lowercase(), value.trim().to_string()));
    }
    let length = headers
        .iter()
        .find(|(k, _)| k == "content-length")
        .and_then(|(_, v)| v.parse::<usize>().ok())
        .unwrap_or(0)
        .min(MAX_BODY);
    let mut body = vec![0u8; length];
    reader.read_exact(&mut body).ok()?;
    Some(Request {
        method,
        path,
        headers,
        body,
    })
}

fn reason(status: u16) -> &'static str {
    match status {
        200 => "OK",
        400 => "Bad Request",
        401 => "Unauthorized",
        404 => "Not Found",
        409 => "Conflict",
        500 => "Internal Server Error",
        503 => "Service Unavailable",
        _ => "Status",
    }
}

/// Sleep `ms`, in slices, returning false at once when the server is stopping.
fn pause(ms: u64, stop: &AtomicBool) -> bool {
    let until = Instant::now() + Duration::from_millis(ms);
    while Instant::now() < until {
        if stop.load(Ordering::SeqCst) {
            return false;
        }
        thread::sleep(SLICE.min(until.saturating_duration_since(Instant::now())));
    }
    !stop.load(Ordering::SeqCst)
}

fn write_reply(out: &mut TcpStream, reply: Reply, stop: &AtomicBool) {
    let mut reply = reply;
    while let Reply::Delayed { ms, then } = reply {
        if !pause(ms, stop) {
            return;
        }
        reply = *then;
    }
    match reply {
        Reply::Json { status, body } => {
            let head = format!(
                "HTTP/1.1 {status} {}\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
                reason(status),
                body.len()
            );
            let _ = out.write_all(head.as_bytes());
            let _ = out.write_all(body.as_bytes());
            let _ = out.flush();
        }
        Reply::Stream {
            status,
            chunks,
            linger_ms,
            declared_length,
        } => write_stream(out, status, &chunks, linger_ms, declared_length, stop),
        Reply::SlowHead { ms } => write_slow_head(out, ms, stop),
        Reply::HangThenClose { ms } => {
            pause(ms, stop);
        }
        Reply::Delayed { .. } => {}
    }
}

fn write_slow_head(out: &mut TcpStream, ms: u64, stop: &AtomicBool) {
    const EVERY_MS: u64 = 250;
    let mut line = "HTTP/1.1 200 OK\r\n";
    for _ in 0..ms / EVERY_MS {
        let sent = out.write_all(line.as_bytes()).and_then(|()| out.flush());
        if sent.is_err() || !pause(EVERY_MS, stop) {
            return;
        }
        line = "X-Wait: 1\r\n";
    }
    let _ = out.write_all(b"\r\n");
}

fn write_stream(
    out: &mut TcpStream,
    status: u16,
    chunks: &[Chunk],
    linger_ms: u64,
    declared_length: Option<usize>,
    stop: &AtomicBool,
) {
    let length = declared_length.map_or(String::new(), |n| format!("Content-Length: {n}\r\n"));
    let head = format!(
        "HTTP/1.1 {status} {}\r\nContent-Type: text/event-stream\r\nCache-Control: no-cache\r\n{length}Connection: close\r\n\r\n",
        reason(status)
    );
    if out.write_all(head.as_bytes()).is_err() || out.flush().is_err() {
        return;
    }
    for chunk in chunks {
        if let Some(gate) = &chunk.gate {
            if !gate.wait(GATE_MAX, stop) {
                return;
            }
        }
        if !pause(chunk.delay_ms, stop) {
            return;
        }
        if out.write_all(&chunk.bytes).is_err() || out.flush().is_err() {
            return;
        }
    }
    pause(linger_ms, stop);
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::Read;

    fn request_over_tcp(port: u16, request: &str) -> String {
        let mut conn = TcpStream::connect(("127.0.0.1", port)).unwrap();
        conn.write_all(request.as_bytes()).unwrap();
        let mut text = String::new();
        conn.read_to_string(&mut text).unwrap();
        text
    }

    #[test]
    fn a_json_answer_has_its_length_and_a_posted_body_arrives_whole() {
        let handler: Handler = Arc::new(|req| Reply::Json {
            status: 200,
            body: format!("{{\"echo\":\"{}\",\"path\":\"{}\"}}", req.text(), req.path),
        });
        let server = Server::start(handler).unwrap();
        let text = request_over_tcp(
            server.port(),
            "POST /v1/x HTTP/1.1\r\nContent-Length: 5\r\nAuthorization: Bearer k\r\n\r\nhello",
        );
        assert!(text.starts_with("HTTP/1.1 200 OK"), "{text}");
        assert!(
            text.ends_with("{\"echo\":\"hello\",\"path\":\"/v1/x\"}"),
            "{text}"
        );
    }

    #[test]
    fn a_stream_arrives_in_order_and_ends_with_the_close() {
        let handler: Handler = Arc::new(|_| Reply::Stream {
            status: 200,
            chunks: vec![
                Chunk::new(0, b"data: 1\n\n".to_vec()),
                Chunk::new(20, b"data: 2\n\n".to_vec()),
            ],
            linger_ms: 0,
            declared_length: None,
        });
        let server = Server::start(handler).unwrap();
        let text = request_over_tcp(server.port(), "GET /e HTTP/1.1\r\n\r\n");
        assert!(text.ends_with("data: 1\n\ndata: 2\n\n"), "{text}");
        assert!(text.contains("text/event-stream"));
    }

    #[test]
    fn a_gated_piece_waits_for_its_gate() {
        let gate = Gate::new();
        let held = Arc::clone(&gate);
        let handler: Handler = Arc::new(move |_| Reply::Stream {
            status: 200,
            chunks: vec![
                Chunk::new(0, b"data: 1\n\n".to_vec()),
                Chunk {
                    delay_ms: 0,
                    bytes: b"data: 2\n\n".to_vec(),
                    gate: Some(Arc::clone(&held)),
                },
            ],
            linger_ms: 0,
            declared_length: None,
        });
        let server = Server::start(handler).unwrap();
        let port = server.port();
        let reader = thread::spawn(move || request_over_tcp(port, "GET /e HTTP/1.1\r\n\r\n"));
        thread::sleep(Duration::from_millis(100));
        assert!(!reader.is_finished(), "the stream waits at the gate");
        gate.open();
        assert!(reader.join().unwrap().ends_with("data: 1\n\ndata: 2\n\n"));
    }

    #[test]
    fn stopping_ends_a_hanging_connection_quickly() {
        let handler: Handler = Arc::new(|_| Reply::HangThenClose { ms: 60_000 });
        let mut server = Server::start(handler).unwrap();
        let port = server.port();
        let waiter = thread::spawn(move || request_over_tcp(port, "GET /h HTTP/1.1\r\n\r\n"));
        thread::sleep(Duration::from_millis(50));
        let started = Instant::now();
        server.stop();
        assert_eq!(waiter.join().unwrap(), "");
        assert!(started.elapsed() < Duration::from_secs(5));
    }
}
