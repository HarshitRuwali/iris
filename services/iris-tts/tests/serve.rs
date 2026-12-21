//! End to end: the real `iris-tts` binary and a real Kokoro model, in serve mode with both
//! engines and in the original one-shot mode.
//!
//! Skipped (and says so) unless `IRIS_TTS_TEST_MODEL` names a Kokoro model directory, for
//! example `IRIS_TTS_TEST_MODEL=~/.local/share/iris/models/kokoro-multi-lang-v1_0 cargo test -p iris-tts
//! --release --test serve -- --nocapture`. The model is not on every machine, so CI and the
//! development host skip it; the protocol itself is covered by the unit tests in `src/lib.rs`.

use serde_json::Value;
use std::io::{BufRead, BufReader, Write};
use std::os::unix::fs::PermissionsExt;
use std::os::unix::net::UnixStream;
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::time::{Duration, Instant};

const BIN: &str = env!("CARGO_BIN_EXE_iris-tts");
/// Generous: the model load on a loaded machine.
const START_TIMEOUT: Duration = Duration::from_secs(180);

fn model_dir() -> Option<String> {
    std::env::var("IRIS_TTS_TEST_MODEL")
        .ok()
        .filter(|v| !v.is_empty())
}

/// A running `iris-tts --serve`, killed and cleaned up on drop.
struct Server {
    child: Child,
    dir: PathBuf,
}

impl Server {
    fn socket(&self) -> PathBuf {
        self.dir.join("tts.sock")
    }

    fn start(model: &str, engine: &str) -> Self {
        let name = format!("iris-tts-e2e-{engine}-{}", std::process::id());
        let dir = std::env::temp_dir().join(name);
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        let child = Command::new(BIN)
            .args(["--serve"])
            .arg(dir.join("tts.sock"))
            .arg(model)
            .args(["--speaker", "21", "--threads", "2", "--engine", engine])
            .stdout(std::fs::File::create(dir.join("log")).unwrap())
            .stdin(Stdio::null())
            .spawn()
            .unwrap();
        let server = Self { child, dir };
        server.wait_for_socket();
        server
    }

    /// The socket file appears only once the model is loaded and warm.
    fn wait_for_socket(&self) {
        let deadline = Instant::now() + START_TIMEOUT;
        while !self.socket().exists() {
            assert!(Instant::now() < deadline, "server did not come up");
            std::thread::sleep(Duration::from_millis(100));
        }
    }

    /// One connection: send `request` plus a newline, return the parsed reply line.
    fn ask(&self, request: &str) -> Value {
        let mut stream = UnixStream::connect(self.socket()).unwrap();
        stream.write_all(request.as_bytes()).unwrap();
        stream.write_all(b"\n").unwrap();
        let mut reply = String::new();
        BufReader::new(stream).read_line(&mut reply).unwrap();
        serde_json::from_str(&reply).unwrap_or_else(|e| panic!("reply {reply:?}: {e}"))
    }

    fn log(&self) -> String {
        std::fs::read_to_string(self.dir.join("log")).unwrap()
    }

    fn out(&self, name: &str) -> String {
        self.dir.join(name).to_string_lossy().into_owned()
    }
}

impl Drop for Server {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
        let _ = std::fs::remove_dir_all(&self.dir);
    }
}

fn assert_wav(path: &Path) {
    let bytes = std::fs::read(path).unwrap_or_else(|e| panic!("{}: {e}", path.display()));
    assert!(bytes.len() > 44, "{} is too short", path.display());
    assert_eq!(&bytes[..4], b"RIFF");
    assert_eq!(&bytes[8..12], b"WAVE");
}

fn assert_refused(reply: &Value, why: &str) {
    assert_eq!(reply["ok"], false, "{why}: {reply}");
    assert!(
        reply["error"].as_str().is_some_and(|e| !e.is_empty()),
        "{why}"
    );
}

fn leftovers(dir: &Path) -> Vec<String> {
    std::fs::read_dir(dir)
        .unwrap()
        .map(|e| e.unwrap().file_name().to_string_lossy().into_owned())
        .filter(|n| n.starts_with('.'))
        .collect()
}

/// The model directory, or `None` (after saying so) when the test is skipped.
fn model_or_skip() -> Option<String> {
    let model = model_dir();
    if model.is_none() {
        eprintln!("skipped: set IRIS_TTS_TEST_MODEL to a Kokoro model directory to run this");
    }
    model
}

/// Requests the server must refuse, each with what is wrong with it.
fn bad_requests(server: &Server) -> Vec<(String, &'static str)> {
    let out = server.out("c.wav");
    let long = "x ".repeat(2001);
    vec![
        ("not json".to_string(), "not json"),
        (
            r#"{"text":"hi","out":"relative.wav"}"#.to_string(),
            "relative out",
        ),
        (
            r#"{"text":"hi","out":"/nonexistent-iris-tts-dir/a.wav"}"#.to_string(),
            "missing directory",
        ),
        (
            format!(r#"{{"text":"{long}","out":"{out}"}}"#),
            "text over the cap",
        ),
        (
            format!(r#"{{"text":"hi","out":"{out}","speaker":9999}}"#),
            "speaker out of range",
        ),
    ]
}

#[test]
fn serve_mode_end_to_end() {
    let Some(model) = model_or_skip() else {
        return;
    };
    let server = Server::start(&model, "sherpa");
    assert!(server.log().contains("provider=cpu"), "{}", server.log());
    exercise_protocol(&server);
}

#[cfg(target_arch = "x86_64")]
#[test]
fn the_native_engine_serves_the_same_protocol() {
    let Some(model) = model_or_skip() else {
        return;
    };
    let server = Server::start(&model, "native");
    assert!(
        server.log().contains("engine=native threads"),
        "{}",
        server.log()
    );
    exercise_protocol(&server);
}

#[test]
fn a_model_the_native_engine_cannot_run_falls_back() {
    let Some(model) = model_or_skip() else {
        return;
    };
    // The same directory without `model.onnx`, which only the native engine insists on.
    let dir = std::env::temp_dir().join(format!("iris-tts-other-{}", std::process::id()));
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(&dir).unwrap();
    for entry in std::fs::read_dir(&model).unwrap() {
        let name = entry.unwrap().file_name();
        let to = if name == "model.onnx" {
            "model.int8.onnx".into()
        } else {
            name.clone()
        };
        std::os::unix::fs::symlink(Path::new(&model).join(&name), dir.join(to)).unwrap();
    }
    let server = Server::start(dir.to_str().unwrap(), "native");
    let log = server.log();
    let _ = std::fs::remove_dir_all(&dir);
    assert!(log.contains("engine=native failed, using sherpa"), "{log}");
    assert!(log.contains("model=model.int8.onnx provider=cpu"), "{log}");
}

/// Good and bad requests, whatever the engine.
fn exercise_protocol(server: &Server) {
    let mode = std::fs::metadata(server.socket())
        .unwrap()
        .permissions()
        .mode();
    assert_eq!(mode & 0o777, 0o600, "the socket must be 0600");

    let good = format!(
        r#"{{"text":"Hello there.","out":"{}"}}"#,
        server.out("a.wav")
    );
    let reply = server.ask(&good);
    assert_eq!(reply["ok"], true, "{reply}");
    assert!(reply["audio_s"].as_f64().unwrap() > 0.2, "{reply}");
    assert_wav(&server.dir.join("a.wav"));

    let other = format!(
        r#"{{"text":"A different voice, slower.","out":"{}","speaker":3,"speed":0.8}}"#,
        server.out("b.wav")
    );
    assert_eq!(server.ask(&other)["ok"], true);
    assert_wav(&server.dir.join("b.wav"));

    // Bad requests are refused, and none of them takes the server down.
    for (request, why) in bad_requests(server) {
        assert_refused(&server.ask(&request), why);
    }
    assert!(!server.dir.join("c.wav").exists());
    assert_eq!(server.ask(&good)["ok"], true, "server still answers");
    assert!(
        leftovers(&server.dir).is_empty(),
        "{:?}",
        leftovers(&server.dir)
    );
}

#[test]
fn one_shot_keeps_the_old_command_line() {
    let Some(model) = model_or_skip() else {
        return;
    };
    let dir = std::env::temp_dir().join(format!("iris-tts-oneshot-{}", std::process::id()));
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(&dir).unwrap();
    let out = dir.join("say.wav");
    let status = Command::new(BIN)
        .arg(&model)
        .arg(&out)
        .args(["21", "2", "Hello", "there."])
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .status()
        .unwrap();
    assert!(status.success());
    assert_wav(&out);
    assert!(leftovers(&dir).is_empty());
    let _ = std::fs::remove_dir_all(&dir);
}
