//! The client of the matrix-outbox socket: connect, write one JSON line, read one.
//!
//! The socket is served by the plugin inside the Hermes gateway. The client never starts
//! Hermes and never falls back to `hermes send`, which would corrupt the gateway's Matrix
//! encryption device.
//!
//! Every exchange has one deadline, set from the timeout when it starts and covering the
//! connect, the write and the read, so a gateway that accepts and then says nothing, a peer
//! that reads too slowly and a listener whose queue is full all end in a timeout and nothing
//! blocks for good. (The Python client waits up to the timeout on each step.)

use crate::error::{Error, NoGateway, Transport, Usage};
use crate::target::Target;
use crate::wire::{self, Delivery};
use iris_core::paths::{self, Env, PathError};
use std::io::{self, Read, Write};
use std::os::unix::net::UnixStream;
use std::path::{Path, PathBuf};
use std::sync::mpsc;
use std::time::{Duration, Instant};

/// The socket's file name inside the runtime directory.
pub const SOCKET_FILE: &str = "hermes-matrix-outbox.sock";

/// The socket path: `HERMES_MATRIX_OUTBOX` when it is set and not empty, else
/// `$XDG_RUNTIME_DIR/hermes-matrix-outbox.sock`, else `/run/user/<uid>/hermes-matrix-outbox.sock`.
pub fn socket_path(env: &Env) -> Result<PathBuf, PathError> {
    match env.get("HERMES_MATRIX_OUTBOX") {
        Some(path) => Ok(PathBuf::from(path)),
        None => Ok(paths::runtime_dir(env)?.join(SOCKET_FILE)),
    }
}

/// The moment an exchange must be over.
struct Deadline(Instant);

impl Deadline {
    fn after(timeout: Duration) -> Result<Deadline, Error> {
        match Instant::now().checked_add(timeout) {
            Some(at) if !timeout.is_zero() => Ok(Deadline(at)),
            _ => Err(Error::Usage(Usage::Timeout)),
        }
    }

    /// The time left, or a timeout error when there is none.
    fn left(&self) -> io::Result<Duration> {
        let left = self.0.saturating_duration_since(Instant::now());
        if left.is_zero() {
            Err(io::ErrorKind::TimedOut.into())
        } else {
            Ok(left)
        }
    }
}

/// Run `open` on its own thread and wait for it until the deadline. `UnixStream::connect` has
/// no timeout and blocks while the listener's queue is full; a result that comes in late is
/// dropped, and the thread ends with it or, at worst, with the process.
fn connect_with<F>(path: &Path, deadline: &Deadline, open: F) -> io::Result<UnixStream>
where
    F: FnOnce(PathBuf) -> io::Result<UnixStream> + Send + 'static,
{
    let (done, result) = mpsc::channel();
    let target = path.to_path_buf();
    std::thread::Builder::new()
        .name("matrix-connect".to_owned())
        .spawn(move || {
            let _ = done.send(open(target));
        })?;
    match result.recv_timeout(deadline.left()?) {
        Ok(connected) => connected,
        Err(mpsc::RecvTimeoutError::Timeout) => Err(io::ErrorKind::TimedOut.into()),
        Err(mpsc::RecvTimeoutError::Disconnected) => Err(io::Error::other(
            "the connect thread ended without a result",
        )),
    }
}

/// Connect to `path` within the deadline.
fn connect(path: &Path, deadline: &Deadline) -> io::Result<UnixStream> {
    connect_with(path, deadline, UnixStream::connect)
}

/// Write all of `payload` within the deadline.
fn write_all(stream: &mut UnixStream, payload: &[u8], deadline: &Deadline) -> io::Result<()> {
    let mut sent = 0;
    while let Some(rest) = payload.get(sent..).filter(|rest| !rest.is_empty()) {
        stream.set_write_timeout(Some(deadline.left()?))?;
        match stream.write(rest) {
            Ok(0) => return Err(io::ErrorKind::WriteZero.into()),
            Ok(n) => sent += n,
            Err(e) if e.kind() == io::ErrorKind::Interrupted => {}
            Err(e) => return Err(e),
        }
    }
    Ok(())
}

/// Read until a newline, the end of the stream or [`wire::MAX_REPLY_BYTES`], within the deadline.
fn read_reply(stream: &mut UnixStream, deadline: &Deadline) -> io::Result<Vec<u8>> {
    let mut reply = Vec::new();
    let mut chunk = [0u8; 8192];
    while !reply.contains(&b'\n') && reply.len() <= wire::MAX_REPLY_BYTES {
        stream.set_read_timeout(Some(deadline.left()?))?;
        match stream.read(&mut chunk) {
            Ok(0) => break,
            Ok(n) => reply.extend_from_slice(chunk.get(..n).unwrap_or_default()),
            Err(e) if e.kind() == io::ErrorKind::Interrupted => {}
            Err(e) => return Err(e),
        }
    }
    Ok(reply)
}

/// A client of one outbox socket.
#[derive(Debug, Clone)]
pub struct Client {
    socket: PathBuf,
}

impl Client {
    /// A client of the socket at `socket`.
    pub fn new(socket: impl Into<PathBuf>) -> Client {
        Client {
            socket: socket.into(),
        }
    }

    /// A client of the socket the environment names ([`socket_path`]).
    pub fn from_env(env: &Env) -> Result<Client, PathError> {
        socket_path(env).map(Client::new)
    }

    /// The socket this client talks to.
    pub fn socket(&self) -> &Path {
        &self.socket
    }

    /// Post `text` to `target`; with `text_only` the gateway posts it verbatim and uploads
    /// nothing for a `MEDIA:` line. Nothing is sent when the text is empty or white space
    /// ([`Usage::EmptyMessage`]) or the request would be over [`wire::MAX_REQUEST_BYTES`]
    /// ([`Usage::TooLarge`]). `timeout` is the whole exchange.
    ///
    /// `Ok(Delivery::Sent)` means the gateway posted it. `Ok(Delivery::Queued)` means the
    /// homeserver was unreachable and the gateway wrote the post to its retry queue: it will
    /// be posted later, so a caller must not report it as posted, and must not post it again.
    pub fn send(
        &self,
        target: &Target,
        text: &str,
        text_only: bool,
        timeout: Duration,
    ) -> Result<Delivery, Error> {
        if wire::is_blank(text) {
            return Err(Usage::EmptyMessage.into());
        }
        if wire::request_size(target, text) > wire::MAX_REQUEST_BYTES {
            return Err(Usage::TooLarge.into());
        }
        let line = wire::request_line(target, text, text_only);
        self.answer(line.as_bytes(), timeout, "send failed")
    }

    /// Ask whether the gateway could send right now, and send nothing: `Ok` when it can, and
    /// otherwise [`Error::Refused`] with the gateway's reason (or `not ready`).
    pub fn ping(&self, timeout: Duration) -> Result<(), Error> {
        self.answer(wire::PING_LINE.as_bytes(), timeout, "not ready")
            .map(|_| ())
    }

    /// Like [`Client::ping`] for `target`: with a channel target (`push`, `telegram:1`...) it asks
    /// whether a send there could go out. `Ok(Delivery::Sent)` means it could,
    /// `Ok(Delivery::Fallback { .. })` that only the Matrix home room could take it, and
    /// [`Error::Refused`] that neither could. A Matrix target is the plain ping.
    pub fn ping_target(&self, target: &Target, timeout: Duration) -> Result<Delivery, Error> {
        let line = if target.is_channel() {
            wire::ping_line(target)
        } else {
            wire::PING_LINE.to_owned()
        };
        self.answer(line.as_bytes(), timeout, "not ready")
    }

    /// Exchange one line and turn the reply into a result; `fallback` is the reason when the
    /// gateway says no without giving one.
    fn answer(&self, line: &[u8], timeout: Duration, fallback: &str) -> Result<Delivery, Error> {
        let reply = self.exchange(line, timeout)?;
        wire::interpret(&reply)
            .map_err(|reason| Error::Refused(reason.unwrap_or_else(|| fallback.to_owned())))
    }

    /// Write `line`, read the reply line, all within `timeout`.
    fn exchange(&self, line: &[u8], timeout: Duration) -> Result<Vec<u8>, Error> {
        let deadline = Deadline::after(timeout)?;
        let mut stream = connect(&self.socket, &deadline).map_err(|e| self.connect_error(&e))?;
        write_all(&mut stream, line, &deadline).map_err(|e| Error::Io(Transport::from(&e)))?;
        read_reply(&mut stream, &deadline).map_err(|e| Error::Io(Transport::from(&e)))
    }

    /// The error for a failed connect: a missing or refusing socket means no gateway.
    fn connect_error(&self, err: &io::Error) -> Error {
        let cause = match err.kind() {
            io::ErrorKind::NotFound => NoGateway::Missing,
            io::ErrorKind::ConnectionRefused => NoGateway::Refusing,
            _ => return Error::Io(Transport::from(err)),
        };
        Error::NoGateway {
            socket: self.socket.clone(),
            cause,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::{connect_with, socket_path, Client, Deadline, SOCKET_FILE};
    use crate::error::{Error, NoGateway, Usage};
    use crate::target::Target;
    use crate::wire::{request_size, Delivery, MAX_REQUEST_BYTES};
    use iris_core::paths::{Env, PathError};
    use iris_core::scratch::Scratch;
    use std::io::{BufRead, BufReader, Write};
    use std::os::unix::net::{UnixListener, UnixStream};
    use std::path::{Path, PathBuf};
    use std::time::{Duration, Instant};

    #[test]
    fn the_socket_path_rules_are_the_python_clients() {
        let uid = |n| Some(n);
        let both = Env::from_pairs(
            [
                ("HERMES_MATRIX_OUTBOX", "/x/s"),
                ("XDG_RUNTIME_DIR", "/run/u"),
            ],
            uid(1),
        );
        let runtime = Env::from_pairs([("XDG_RUNTIME_DIR", "/run/u")], uid(1));
        let empty = Env::from_pairs(
            [("HERMES_MATRIX_OUTBOX", ""), ("XDG_RUNTIME_DIR", "")],
            uid(1000),
        );
        let bare = Env::from_pairs(std::iter::empty::<(&str, &str)>(), uid(42));
        let nobody = Env::from_pairs(std::iter::empty::<(&str, &str)>(), None);
        assert_eq!(socket_path(&both), Ok(PathBuf::from("/x/s")));
        assert_eq!(
            socket_path(&runtime),
            Ok(PathBuf::from("/run/u/hermes-matrix-outbox.sock"))
        );
        assert_eq!(
            socket_path(&empty),
            Ok(PathBuf::from("/run/user/1000/hermes-matrix-outbox.sock"))
        );
        assert_eq!(
            socket_path(&bare),
            Ok(PathBuf::from("/run/user/42/hermes-matrix-outbox.sock"))
        );
        assert_eq!(socket_path(&nobody), Err(PathError::NoUid));
        assert_eq!(SOCKET_FILE, "hermes-matrix-outbox.sock");
        assert_eq!(Client::from_env(&both).unwrap().socket(), Path::new("/x/s"));
    }

    /// A scratch directory and a socket in it that something listens on.
    fn listening(tag: &str) -> (Scratch, PathBuf, UnixListener) {
        let dir = Scratch::new(tag).unwrap();
        let path = dir.join("s.sock");
        let listener = UnixListener::bind(&path).unwrap();
        (dir, path, listener)
    }

    /// Answers one connection: reads the request line, writes `reply` (when there is one), keeps
    /// the connection open for `hold` and returns what it read.
    fn serve_once(
        listener: UnixListener,
        reply: Option<&'static str>,
        hold: Duration,
    ) -> std::thread::JoinHandle<String> {
        std::thread::spawn(move || {
            let (stream, _) = listener.accept().unwrap();
            let mut request = String::new();
            BufReader::new(&stream).read_line(&mut request).unwrap();
            if let Some(reply) = reply {
                (&stream).write_all(reply.as_bytes()).unwrap();
            }
            std::thread::sleep(hold);
            request
        })
    }

    #[test]
    fn a_post_is_one_line_out_and_one_in() {
        let (_dir, path, listener) = listening("client-post");
        let server = serve_once(listener, Some("{\"ok\": true}\n"), Duration::ZERO);
        let target = Target::room("!r:example.org").unwrap();
        let delivery = Client::new(&path)
            .send(&target, "hello", true, Duration::from_secs(5))
            .unwrap();
        assert_eq!(delivery, Delivery::Sent);
        assert_eq!(
            server.join().unwrap(),
            "{\"target\": \"matrix:!r:example.org\", \"message\": \"hello\", \"text_only\": true}\n"
        );
    }

    #[test]
    fn a_queued_reply_is_a_typed_result_not_an_error() {
        let (_dir, path, listener) = listening("client-queued");
        let reply = "{\"ok\": true, \"queued\": true, \"result\": {\"queued\": true}}\n";
        let server = serve_once(listener, Some(reply), Duration::ZERO);
        let delivery = Client::new(&path)
            .send(&Target::home(), "hello", false, Duration::from_secs(5))
            .unwrap();
        assert_eq!(delivery, Delivery::Queued);
        server.join().unwrap();
    }

    #[test]
    fn a_ping_that_is_refused_carries_the_gateways_reason() {
        let (_dir, path, listener) = listening("client-ping");
        let reply = "{\"ok\": false, \"error\": \"the gateway runner is not up\"}\n";
        let server = serve_once(listener, Some(reply), Duration::ZERO);
        let error = Client::new(&path).ping(Duration::from_secs(5)).unwrap_err();
        assert_eq!(
            error,
            Error::Refused("the gateway runner is not up".to_owned())
        );
        assert_eq!(server.join().unwrap(), "{\"type\": \"ping\"}\n");
    }

    #[test]
    fn nothing_is_sent_for_an_empty_message_or_an_oversize_one() {
        let client = Client::new("/nonexistent/never-connected.sock");
        let home = Target::home();
        let wait = Duration::from_secs(1);
        assert_eq!(
            client.send(&home, " \n", false, wait),
            Err(Error::Usage(Usage::EmptyMessage))
        );
        let at_limit = "x".repeat(MAX_REQUEST_BYTES - request_size(&home, ""));
        let over = format!("{at_limit}x");
        assert_eq!(
            client.send(&home, &over, false, wait),
            Err(Error::Usage(Usage::TooLarge))
        );
        // at the limit it passes the check, so the first thing to fail is the connect
        let error = client.send(&home, &at_limit, false, wait).unwrap_err();
        assert!(
            matches!(
                error,
                Error::NoGateway {
                    cause: NoGateway::Missing,
                    ..
                }
            ),
            "{error:?}"
        );
    }

    #[test]
    fn a_missing_socket_and_a_socket_nobody_listens_on_are_no_gateway() {
        let dir = Scratch::new("client-absent").unwrap();
        let wait = Duration::from_secs(1);
        let missing = Client::new(dir.join("none.sock")).ping(wait).unwrap_err();
        assert!(
            matches!(
                missing,
                Error::NoGateway {
                    cause: NoGateway::Missing,
                    ..
                }
            ),
            "{missing:?}"
        );
        let dead = dir.join("dead.sock");
        drop(UnixListener::bind(&dead).unwrap());
        let refused = Client::new(&dead).ping(wait).unwrap_err();
        assert!(
            matches!(
                refused,
                Error::NoGateway {
                    cause: NoGateway::Refusing,
                    ..
                }
            ),
            "{refused:?}"
        );
        assert_eq!(refused.exit_code(), 3);
    }

    /// Ping the socket with a 300 ms timeout, check that it ends in the timeout error, and say
    /// how long it took.
    fn ping_until_timeout(path: &Path) -> Duration {
        let started = Instant::now();
        let error = Client::new(path)
            .ping(Duration::from_millis(300))
            .unwrap_err();
        assert_eq!(error.to_string(), "send failed (TimeoutError: timed out)");
        assert_eq!(error.exit_code(), 1);
        started.elapsed()
    }

    #[test]
    fn a_gateway_that_accepts_and_stays_silent_times_out() {
        let (_dir, path, listener) = listening("client-silent");
        let server = serve_once(listener, None, Duration::from_millis(900));
        assert!(ping_until_timeout(&path) < Duration::from_secs(5));
        server.join().unwrap();
    }

    #[test]
    fn a_gateway_that_drips_bytes_cannot_stretch_the_deadline() {
        let (_dir, path, listener) = listening("client-drip");
        let server = std::thread::spawn(move || {
            let (stream, _) = listener.accept().unwrap();
            let mut request = String::new();
            BufReader::new(&stream).read_line(&mut request).unwrap();
            for _ in 0..40 {
                if (&stream).write_all(b" ").is_err() {
                    break;
                }
                std::thread::sleep(Duration::from_millis(50));
            }
        });
        assert!(ping_until_timeout(&path) < Duration::from_millis(1500));
        server.join().unwrap();
    }

    #[test]
    fn a_connection_closed_without_a_reply_is_a_refusal_with_that_reason() {
        let (_dir, path, listener) = listening("client-closed");
        let server = serve_once(listener, None, Duration::ZERO);
        // the server drops the connection after reading the request
        let error = Client::new(&path).ping(Duration::from_secs(5)).unwrap_err();
        assert_eq!(
            error,
            Error::Refused("the gateway closed the connection without a reply".to_owned())
        );
        server.join().unwrap();
    }

    #[test]
    fn a_connect_that_blocks_is_given_up_at_the_deadline() {
        // what a full listener queue does to UnixStream::connect: it does not return
        let blocked = |_: PathBuf| -> std::io::Result<UnixStream> {
            std::thread::sleep(Duration::from_secs(2));
            Err(std::io::Error::other("late"))
        };
        let deadline = Deadline::after(Duration::from_millis(200)).unwrap();
        let started = Instant::now();
        let error = connect_with(Path::new("/x/s.sock"), &deadline, blocked).unwrap_err();
        assert_eq!(error.kind(), std::io::ErrorKind::TimedOut);
        assert!(
            started.elapsed() < Duration::from_millis(1500),
            "{:?}",
            started.elapsed()
        );
        // an opener that returns in time is the result
        let deadline = Deadline::after(Duration::from_secs(5)).unwrap();
        let quick = |_: PathBuf| -> std::io::Result<UnixStream> {
            Err(std::io::ErrorKind::NotFound.into())
        };
        let error = connect_with(Path::new("/x/s.sock"), &deadline, quick).unwrap_err();
        assert_eq!(error.kind(), std::io::ErrorKind::NotFound);
    }

    #[test]
    fn a_timeout_of_zero_or_too_large_to_count_down_is_a_usage_error() {
        for timeout in [Duration::MAX, Duration::ZERO] {
            let error = Client::new("/nonexistent/s.sock")
                .ping(timeout)
                .unwrap_err();
            assert_eq!(error, Error::Usage(Usage::Timeout), "{timeout:?}");
        }
    }

    #[test]
    fn a_push_ping_names_the_target_and_a_fallback_is_a_typed_result() {
        let (_dir, path, listener) = listening("client-push-ping");
        let server = std::thread::spawn(move || {
            let mut seen = Vec::new();
            for reply in [
                "{\"ok\": true}\n",
                "{\"ok\": true, \"fallback\": \"matrix\", \"reason\": \"r\"}\n",
            ] {
                let (mut conn, _) = listener.accept().unwrap();
                let mut line = String::new();
                BufReader::new(&conn).read_line(&mut line).unwrap();
                conn.write_all(reply.as_bytes()).unwrap();
                seen.push(line);
            }
            seen
        });
        let client = Client::new(&path);
        let wait = Duration::from_secs(5);
        assert_eq!(
            client.ping_target(&Target::push(), wait).unwrap(),
            Delivery::Sent
        );
        assert_eq!(
            client.ping_target(&Target::push(), wait).unwrap(),
            Delivery::Fallback {
                reason: "r".to_owned(),
                queued: false
            }
        );
        assert_eq!(
            server.join().unwrap(),
            ["{\"type\": \"ping\", \"target\": \"push\"}\n"; 2]
        );
    }
}
