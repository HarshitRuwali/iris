//! A plain HTTP/1.1 client for the services on this machine and the tailnet: the agent gateway,
//! the fast tier's model queue and the memory service.
//!
//! The relay needs two things a general client hides: a timeout on every read of a streamed
//! answer (the first token is late, not the whole reply), and hanging up in the middle of one
//! (he said stop, or the header sent the request elsewhere). One connection per request, no
//! `Connection: close` header: the model queue forwards that header and the model server then
//! refuses every second request. `https` is refused at start; nothing here speaks it.

use std::io::{self, BufRead, BufReader, Read, Write};
use std::net::{TcpStream, ToSocketAddrs};
use std::time::{Duration, Instant};

use serde_json::Value;

use crate::fault::{Fault, Outcome};

/// The longest header line or chunk-size line read.
const LINE_MOST: u64 = 64 * 1024;

/// How the body of an answer ends.
enum Body {
    /// So many bytes are left.
    Length(u64),
    /// Chunks; the bytes left of the current one, and whether the last one was seen.
    Chunked { left: u64, over: bool },
    /// When the server hangs up.
    UntilClosed,
}

/// A connection. Each read waits so long at most and, when there is an end, none goes past it: a
/// server that always has one byte more does not hold its reader for ever.
pub struct Timed {
    stream: TcpStream,
    wait: Duration,
    end: Option<Instant>,
}

impl Timed {
    /// `stream` whose reads and writes wait `wait` at most, and whose reads stop at `end`.
    pub fn new(stream: TcpStream, wait: Duration, end: Option<Instant>) -> io::Result<Timed> {
        stream.set_read_timeout(Some(wait))?;
        stream.set_write_timeout(Some(wait))?;
        Ok(Timed { stream, wait, end })
    }

    /// From now on only each single read has a limit, `wait`.
    pub fn endless(&mut self, wait: Duration) -> io::Result<()> {
        (self.wait, self.end) = (wait, None);
        self.stream.set_read_timeout(Some(wait))
    }

    /// The connection itself, to write to.
    pub fn stream(&mut self) -> &mut TcpStream {
        &mut self.stream
    }
}

impl Read for Timed {
    fn read(&mut self, out: &mut [u8]) -> io::Result<usize> {
        if let Some(end) = self.end {
            let left = end.saturating_duration_since(Instant::now());
            if left.is_zero() {
                return Err(io::ErrorKind::TimedOut.into());
            }
            self.stream.set_read_timeout(Some(left.min(self.wait)))?;
        }
        self.stream.read(out)
    }
}

/// An answer: its status and a body to read line by line or whole.
pub struct Answer {
    pub status: u16,
    stream: BufReader<Timed>,
    body: Body,
}

/// What an address is made of.
struct Target<'a> {
    host: &'a str,
    path: &'a str,
}

/// `http://host[:port]/path`, `None` for anything else.
fn target(url: &str) -> Option<Target<'_>> {
    let rest = url.strip_prefix("http://")?;
    let at = rest.find('/').unwrap_or(rest.len());
    let (host, path) = rest.split_at(at);
    let clean = |t: &str| !t.contains(|c: char| c.is_whitespace() || c.is_control());
    (!host.is_empty() && clean(url)).then_some(Target { host, path })
}

/// Whether [`request`] can speak to `url`.
pub fn is_plain(url: &str) -> bool {
    target(url).is_some()
}

fn connect(host: &str, timeout: Duration) -> Outcome<TcpStream> {
    let address = if host.rsplit(']').next().is_some_and(|t| t.contains(':')) {
        host.to_string()
    } else {
        format!("{host}:80")
    };
    let mut last = Fault::new("URLError", "no address");
    for at in address.to_socket_addrs()? {
        match TcpStream::connect_timeout(&at, timeout) {
            Ok(stream) => return Ok(stream),
            Err(e) => last = Fault::from(e),
        }
    }
    Err(last)
}

fn read_line(stream: &mut BufReader<Timed>) -> Outcome<Vec<u8>> {
    let mut line = Vec::new();
    stream.take(LINE_MOST).read_until(b'\n', &mut line)?;
    while line.last().is_some_and(|b| *b == b'\n' || *b == b'\r') {
        line.pop();
    }
    Ok(line)
}

/// Send one request and read the head of its answer. `timeout` bounds the connect and each
/// single read and write, not the whole exchange.
pub fn request(
    method: &str,
    url: &str,
    headers: &[(&str, &str)],
    body: Option<&Value>,
    timeout: Duration,
) -> Outcome<Answer> {
    request_until(method, url, headers, body, (timeout, None))
}

/// [`request`] whose answer, head and body, is read until `end` at most: reading past it is a
/// timeout, however busy the server is.
pub fn request_until(
    method: &str,
    url: &str,
    headers: &[(&str, &str)],
    body: Option<&Value>,
    (timeout, end): (Duration, Option<Instant>),
) -> Outcome<Answer> {
    let to = target(url).ok_or_else(|| Fault::new("URLError", "not a plain http address"))?;
    let stream = connect(to.host, timeout)?;
    stream.set_nodelay(true)?;
    let mut stream = Timed::new(stream, timeout, end)?;
    let path = if to.path.is_empty() { "/" } else { to.path };
    let mut head = format!("{method} {path} HTTP/1.1\r\nHost: {}\r\n", to.host);
    for (name, value) in headers {
        head.push_str(&format!("{name}: {value}\r\n"));
    }
    let payload = body.map(Value::to_string).unwrap_or_default();
    if body.is_some() {
        head.push_str(&format!(
            "Content-Type: application/json\r\nContent-Length: {}\r\n",
            payload.len()
        ));
    }
    head.push_str("\r\n");
    head.push_str(&payload);
    stream.stream().write_all(head.as_bytes())?;
    read_head(BufReader::new(stream))
}

fn read_head(mut stream: BufReader<Timed>) -> Outcome<Answer> {
    let first = String::from_utf8_lossy(&read_line(&mut stream)?).into_owned();
    if first.is_empty() {
        return Err(Fault::new(
            "RemoteDisconnected",
            "Remote end closed connection without response",
        ));
    }
    let status = first.split(' ').nth(1).and_then(|s| s.parse().ok());
    let status = status.ok_or_else(|| Fault::new("HTTPException", "no status line"))?;
    let mut body = Body::UntilClosed;
    loop {
        let line = String::from_utf8_lossy(&read_line(&mut stream)?).to_lowercase();
        let Some((name, value)) = line.split_once(':') else {
            break;
        };
        match (name, value.trim()) {
            ("transfer-encoding", "chunked") => {
                body = Body::Chunked {
                    left: 0,
                    over: false,
                };
            }
            ("content-length", n) if !matches!(body, Body::Chunked { .. }) => {
                body = Body::Length(n.parse().unwrap_or(0));
            }
            _ => {}
        }
    }
    Ok(Answer {
        status,
        stream,
        body,
    })
}

/// The size of the next chunk; 0 is the end of the answer.
fn chunk_size(stream: &mut BufReader<Timed>) -> io::Result<u64> {
    let mut line = Vec::new();
    // the line end of the chunk before it, then the size
    while line.iter().all(|b: &u8| b.is_ascii_whitespace()) {
        line.clear();
        if stream.take(LINE_MOST).read_until(b'\n', &mut line)? == 0 {
            return Err(io::ErrorKind::UnexpectedEof.into());
        }
    }
    let text = String::from_utf8_lossy(&line);
    let size = text.split(';').next().unwrap_or("").trim();
    u64::from_str_radix(size, 16).map_err(|_| io::ErrorKind::UnexpectedEof.into())
}

impl Read for Answer {
    fn read(&mut self, out: &mut [u8]) -> io::Result<usize> {
        let most = match &mut self.body {
            Body::UntilClosed => return self.stream.read(out),
            Body::Length(left) => *left,
            Body::Chunked { over: true, .. } => 0,
            Body::Chunked { left: 0, over } => {
                let size = chunk_size(&mut self.stream)?;
                *over = size == 0;
                self.body = Body::Chunked {
                    left: size,
                    over: size == 0,
                };
                size
            }
            Body::Chunked { left, .. } => *left,
        };
        let room = usize::try_from(most).unwrap_or(usize::MAX).min(out.len());
        if room == 0 {
            return Ok(0);
        }
        let got = self.stream.read(&mut out[..room])?;
        if got == 0 {
            return Err(io::ErrorKind::UnexpectedEof.into());
        }
        match &mut self.body {
            Body::Length(left) | Body::Chunked { left, .. } => *left -= got as u64,
            Body::UntilClosed => {}
        }
        Ok(got)
    }
}

/// The lines of an answer, as they arrive.
pub struct Lines {
    body: BufReader<Answer>,
}

impl Lines {
    /// The next line without its end, `None` at the end of the answer.
    pub fn next_line(&mut self) -> Outcome<Option<String>> {
        let mut line = Vec::new();
        match self.body.read_until(b'\n', &mut line) {
            // a stream that is cut off ends here, as it does for the Python relay
            Err(e) if e.kind() != io::ErrorKind::UnexpectedEof => return Err(e.into()),
            _ if line.is_empty() => return Ok(None),
            _ => {}
        }
        let text = String::from_utf8_lossy(&line);
        Ok(Some(text.trim_end_matches(['\n', '\r']).to_string()))
    }
}

impl Answer {
    pub fn lines(self) -> Lines {
        Lines {
            body: BufReader::new(self),
        }
    }

    /// The whole answer as JSON; a status that is no success is a [`Fault::http`].
    pub fn json(mut self) -> Outcome<Value> {
        if !(200..300).contains(&self.status) {
            return Err(Fault::http(self.status));
        }
        let mut text = String::new();
        self.read_to_string(&mut text)?;
        Ok(serde_json::from_str(&text)?)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::net::TcpListener;

    /// A server that answers one request with `parts`, and hands back what it was sent.
    fn answers(parts: Vec<&'static str>) -> (String, std::thread::JoinHandle<String>) {
        let listener = TcpListener::bind("127.0.0.1:0").expect("bind");
        let url = format!("http://{}/x?y=1", listener.local_addr().expect("addr"));
        let served = std::thread::spawn(move || {
            let (mut conn, _) = listener.accept().expect("accept");
            let mut seen = vec![0; 4096];
            let n = conn.read(&mut seen).expect("read");
            for part in parts {
                conn.write_all(part.as_bytes()).expect("write");
                std::thread::sleep(Duration::from_millis(5));
            }
            String::from_utf8_lossy(&seen[..n]).into_owned()
        });
        (url, served)
    }

    const SHORT: Duration = Duration::from_millis(300);

    #[test]
    fn a_chunked_stream_is_read_line_by_line_across_its_chunks() {
        let (url, served) = answers(vec![
            "HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n",
            "8\r\ndata: a\n\r\n3;x=1\r\nda",
            "t\r\n5\r\na: b\n\r\n0\r\n\r\n",
        ]);
        let body = serde_json::json!({"a": 1});
        let head = [("Authorization", "Bearer k")];
        let answer = request("POST", &url, &head, Some(&body), SHORT).expect("answer");
        let mut lines = answer.lines();
        assert_eq!(lines.next_line(), Ok(Some("data: a".to_string())));
        assert_eq!(lines.next_line(), Ok(Some("data: b".to_string())));
        assert_eq!(lines.next_line(), Ok(None));
        let sent = served.join().expect("served");
        assert!(
            sent.starts_with("POST /x?y=1 HTTP/1.1\r\nHost: 127.0.0.1:"),
            "{sent}"
        );
        assert!(sent.ends_with("\r\n\r\n{\"a\":1}"), "{sent}");
        assert!(!sent.to_lowercase().contains("connection:"), "{sent}");
    }

    #[test]
    fn a_stream_that_is_cut_off_just_ends() {
        let head = "HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n8\r\ndata: a\n\r\n";
        let (url, _served) = answers(vec![head]);
        let mut lines = request("GET", &url, &[], None, SHORT)
            .expect("answer")
            .lines();
        assert_eq!(lines.next_line(), Ok(Some("data: a".to_string())));
        assert_eq!(lines.next_line(), Ok(None));
    }

    #[test]
    fn the_end_covers_the_head_a_line_of_it_and_the_body() {
        let slow = ["X: 1\r\n"; 40].to_vec();
        let head = "HTTP/1.1 200 OK\r\n";
        let endless_line = [vec![head, "X: "], ["y"; 40].to_vec()].concat();
        let body = [vec![head, "\r\n"], slow.clone()].concat();
        for parts in [[vec![head], slow].concat(), endless_line, body] {
            let (url, _served) = answers(parts);
            let began = Instant::now();
            let limits = (SHORT, Some(began + Duration::from_millis(60)));
            let got = request_until("GET", &url, &[], None, limits).and_then(Answer::json);
            assert!(got.is_err_and(|f| f.is_timeout()));
            assert!(began.elapsed() < Duration::from_millis(150));
        }
    }

    #[test]
    fn a_length_is_kept_and_a_refusal_is_its_status() {
        let (url, _served) = answers(vec!["HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n[]xx"]);
        let got = request("GET", &url, &[], None, SHORT).and_then(Answer::json);
        assert_eq!(got, Ok(serde_json::json!([])));
        let (url, _served) = answers(vec!["HTTP/1.1 409 No\r\nContent-Length: 0\r\n\r\n"]);
        let got = request("GET", &url, &[], None, SHORT).and_then(Answer::json);
        assert_eq!(got.map_err(|f| f.status), Err(409));
    }

    #[test]
    fn silence_is_a_timeout_a_cut_answer_an_error_and_nobody_there_a_refusal() {
        let (url, _served) = answers(vec!["HTTP/1.1 200 OK\r\nContent-Length: 9\r\n\r\nabc"]);
        let got = request("GET", &url, &[], None, SHORT).and_then(Answer::json);
        assert_eq!(got.map_err(|f| f.kind), Err("IncompleteRead"));
        let listener = TcpListener::bind("127.0.0.1:0").expect("bind");
        let url = format!("http://{}", listener.local_addr().expect("addr"));
        let got = request("GET", &url, &[], None, Duration::from_millis(50));
        assert!(got.is_err_and(|f| f.is_timeout()));
        drop(listener);
        let got = request("GET", &url, &[], None, SHORT);
        assert_eq!(got.err().map(|f| f.kind), Some("ConnectionRefusedError"));
        assert!(!is_plain("https://x/") && !is_plain("http:///x") && !is_plain("http://a b/"));
    }
}
