//! A fake outbox on a temporary socket, and a way to run the real `iris-matrix-send` against it.
//!
//! Nothing here touches the real runtime directory, the real home or the network: the socket
//! lives in a scratch directory, and the binary runs with an empty environment plus the
//! variables a test names.

#![allow(dead_code)]

use std::io::{BufRead, BufReader, Read, Write};
use std::os::unix::net::UnixListener;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::thread::JoinHandle;
use std::time::{Duration, Instant};

pub use iris_core::scratch::Scratch;

/// A scratch directory for one test.
pub fn scratch() -> Scratch {
    Scratch::new("imx").expect("a scratch directory")
}

/// What the fake outbox does with each request it reads.
#[derive(Clone)]
pub enum Answer {
    /// Reply with this line.
    Line(String),
    /// Reply with these bytes, as they are.
    Raw(Vec<u8>),
    /// Read the request and then say nothing, keeping the connection open this long.
    Silent(Duration),
    /// Read the request and close the connection.
    Close,
}

impl Answer {
    pub fn ok() -> Answer {
        Answer::Line(r#"{"ok": true, "result": {"success": true, "message_id": "$e"}}"#.to_owned())
    }

    pub fn refuse(reason: &str) -> Answer {
        Answer::Line(format!(r#"{{"ok": false, "error": "{reason}"}}"#))
    }
}

/// A server on a Unix socket that records every request line and answers as told.
pub struct FakeOutbox {
    socket: PathBuf,
    requests: Arc<Mutex<Vec<Vec<u8>>>>,
    stop: Arc<AtomicBool>,
    thread: Option<JoinHandle<()>>,
    _dir: Scratch,
}

/// Read one request line from a connection, record it and answer it.
fn handle(stream: std::os::unix::net::UnixStream, answer: &Answer, requests: &Mutex<Vec<Vec<u8>>>) {
    let _ = stream.set_nonblocking(false);
    let _ = stream.set_read_timeout(Some(Duration::from_secs(10)));
    let mut line = Vec::new();
    if BufReader::new(&stream)
        .read_until(b'\n', &mut line)
        .unwrap_or(0)
        == 0
    {
        return;
    }
    requests.lock().expect("the request log").push(line);
    let mut writer = &stream;
    match answer {
        Answer::Line(text) => {
            let _ = writer
                .write_all(text.as_bytes())
                .and_then(|()| writer.write_all(b"\n"));
        }
        Answer::Raw(bytes) => {
            let _ = writer.write_all(bytes);
        }
        Answer::Silent(hold) => std::thread::sleep(*hold),
        Answer::Close => {}
    }
}

impl FakeOutbox {
    /// A server on a socket of its own.
    pub fn start(answer: Answer) -> FakeOutbox {
        let dir = scratch();
        let socket = dir.join("s.sock");
        FakeOutbox::start_in(dir, socket, answer)
    }

    /// A server on `socket`, which lies in the scratch directory `dir`.
    pub fn start_in(dir: Scratch, socket: PathBuf, answer: Answer) -> FakeOutbox {
        let listener = UnixListener::bind(&socket).expect("a socket in the scratch directory");
        listener
            .set_nonblocking(true)
            .expect("a non-blocking listener");
        let requests = Arc::new(Mutex::new(Vec::new()));
        let stop = Arc::new(AtomicBool::new(false));
        let (log, flag) = (Arc::clone(&requests), Arc::clone(&stop));
        let thread = std::thread::spawn(move || {
            while !flag.load(Ordering::Relaxed) {
                match listener.accept() {
                    Ok((stream, _)) => {
                        let (answer, log) = (answer.clone(), Arc::clone(&log));
                        std::thread::spawn(move || handle(stream, &answer, &log));
                    }
                    Err(_) => std::thread::sleep(Duration::from_millis(2)),
                }
            }
        });
        FakeOutbox {
            socket,
            requests,
            stop,
            thread: Some(thread),
            _dir: dir,
        }
    }

    pub fn socket(&self) -> &Path {
        &self.socket
    }

    pub fn socket_str(&self) -> &str {
        self.socket.to_str().expect("a UTF-8 socket path")
    }

    /// The request lines received so far, newline included.
    pub fn requests(&self) -> Vec<String> {
        let log = self.requests.lock().expect("the request log");
        log.iter()
            .map(|line| String::from_utf8_lossy(line).into_owned())
            .collect()
    }

    /// The byte length of each request received so far.
    pub fn request_sizes(&self) -> Vec<usize> {
        self.requests
            .lock()
            .expect("the request log")
            .iter()
            .map(Vec::len)
            .collect()
    }
}

impl Drop for FakeOutbox {
    fn drop(&mut self) {
        self.stop.store(true, Ordering::Relaxed);
        if let Some(thread) = self.thread.take() {
            let _ = thread.join();
        }
    }
}

/// How a run of the binary ended.
pub struct Ran {
    pub code: i32,
    pub stdout: String,
    pub stderr: String,
    pub took: Duration,
}

impl Ran {
    /// Check the status and both streams in one place: `stderr` is checked as a suffix (the usage
    /// lines of a usage error come first), `stdout` as the whole.
    pub fn expect(&self, code: i32, stdout: &str, stderr_ends_with: &str) {
        let shown = format!(
            "code {} stdout {:?} stderr {:?}",
            self.code, self.stdout, self.stderr
        );
        assert_eq!(self.code, code, "{shown}");
        assert_eq!(self.stdout, stdout, "{shown}");
        assert!(self.stderr.ends_with(stderr_ends_with), "{shown}");
    }
}

/// A run of the binary: its arguments, the environment it is given and what is on stdin.
pub struct Cmd {
    args: Vec<String>,
    env: Vec<(String, String)>,
    stdin: Option<Vec<u8>>,
}

impl Cmd {
    pub fn new(args: &[&str]) -> Cmd {
        Cmd {
            args: args.iter().map(|a| (*a).to_owned()).collect(),
            env: Vec::new(),
            stdin: None,
        }
    }

    pub fn env(mut self, name: &str, value: &str) -> Cmd {
        self.env.push((name.to_owned(), value.to_owned()));
        self
    }

    pub fn stdin(mut self, bytes: &[u8]) -> Cmd {
        self.stdin = Some(bytes.to_vec());
        self
    }

    /// Run with the arguments `--socket <the fake's socket>` in front.
    pub fn against(mut self, server: &FakeOutbox) -> Ran {
        self.args.splice(
            0..0,
            ["--socket".to_owned(), server.socket_str().to_owned()],
        );
        self.run()
    }

    /// Run with `HERMES_MATRIX_OUTBOX` naming the fake's socket.
    pub fn via_env(self, server: &FakeOutbox) -> Ran {
        let socket = server.socket_str().to_owned();
        self.env("HERMES_MATRIX_OUTBOX", &socket).run()
    }

    /// Run the binary and wait up to 30 s for it.
    pub fn run(self) -> Ran {
        let started = Instant::now();
        let mut command = Command::new(env!("CARGO_BIN_EXE_iris-matrix-send"));
        command
            .args(&self.args)
            .env_clear()
            .envs(self.env.iter().map(|(k, v)| (k, v)));
        command.stdin(if self.stdin.is_some() {
            Stdio::piped()
        } else {
            Stdio::null()
        });
        command.stdout(Stdio::piped()).stderr(Stdio::piped());
        let mut child = command.spawn().expect("the iris-matrix-send binary");
        let feed = child.stdin.take().zip(self.stdin).map(|(mut pipe, bytes)| {
            // the command may stop reading early (a message that is too large), so a write error is fine
            std::thread::spawn(move || {
                let _ = pipe.write_all(&bytes);
            })
        });
        let collect = |mut pipe: Box<dyn Read + Send>| {
            std::thread::spawn(move || {
                let mut bytes = Vec::new();
                let _ = pipe.read_to_end(&mut bytes);
                String::from_utf8_lossy(&bytes).into_owned()
            })
        };
        let out = collect(Box::new(child.stdout.take().expect("a stdout pipe")));
        let err = collect(Box::new(child.stderr.take().expect("a stderr pipe")));
        let status = loop {
            match child.try_wait().expect("the child's status") {
                Some(status) => break status,
                None if started.elapsed() < Duration::from_secs(30) => {
                    std::thread::sleep(Duration::from_millis(5))
                }
                None => {
                    let _ = child.kill();
                    panic!("iris-matrix-send did not finish within 30 s");
                }
            }
        };
        if let Some(feed) = feed {
            let _ = feed.join();
        }
        let (stdout, stderr) = (out.join().expect("stdout"), err.join().expect("stderr"));
        Ran {
            code: status.code().unwrap_or(-1),
            stdout,
            stderr,
            took: started.elapsed(),
        }
    }
}
