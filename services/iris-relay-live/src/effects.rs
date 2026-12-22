//! Everything the relay does to the world outside its own files, each behind a small trait: what
//! makes sound, the commands it runs, the room, the voiceprint scorer. The real ones are here;
//! the tests put theirs in [`Effects`].

use std::io::{Read, Write};
use std::os::unix::net::UnixStream;
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::mpsc::{channel, Receiver};
use std::sync::Arc;
use std::time::{Duration, Instant};

use serde_json::{json, Value};

use crate::clock::{log, Alarms, Clock};
use crate::config::{Config, Sound};
use crate::fault::{io_kind, Fault, Outcome};
use crate::speaker::SinkWatch;

/// How a command ended.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Ran {
    pub code: i32,
    pub stdout: String,
    pub stderr: String,
}

/// Runs the commands of the players, the lamp and the background jobs.
pub trait Commands: Send + Sync {
    /// Run `argv` to its end, at most `timeout` seconds.
    fn run(&self, argv: &[&str], timeout: f64) -> Outcome<Ran>;
    /// Start `argv` on its own and do not wait for it.
    fn detach(&self, argv: &[&str]) -> Outcome<()>;
}

/// Turns text into a sound file.
pub trait Speech: Send + Sync {
    /// Synthesise `text` into `out`; false when no synthesiser could.
    fn synthesize(&self, text: &str, out: &Path) -> Outcome<bool>;
}

/// A sound that is playing.
pub trait Playing: Send {
    /// Whether it has ended.
    fn ended(&mut self) -> bool;
    /// Silence it now.
    fn stop(&mut self);
}

/// Plays sound files on the desk speaker.
pub trait Clips: Send + Sync {
    fn play(&self, file: &Path) -> Outcome<Box<dyn Playing>>;
}

/// The Matrix rooms.
pub trait Rooms: Send + Sync {
    /// Post `text` as it is.
    fn text(&self, room: &str, text: &str) -> Outcome<Ran>;
    /// Upload the recording `file`.
    fn upload(&self, room: &str, file: &Path) -> Outcome<Ran>;
}

/// The voiceprint scorer.
pub trait Scorer: Send + Sync {
    /// How much the recording sounds like him, `None` when there is no answer.
    fn score(&self, wav: &Path) -> Option<f64>;
}

/// The sink replies play on.
pub trait Sink: Send + Sync {
    /// Whether nothing played now could be heard. Unknown is false.
    fn silent(&self) -> bool;
}

/// What the relay acts through.
#[derive(Clone)]
pub struct Effects {
    pub clock: Arc<dyn Clock>,
    pub alarms: Arc<dyn Alarms>,
    pub commands: Arc<dyn Commands>,
    pub speech: Arc<dyn Speech>,
    pub clips: Arc<dyn Clips>,
    pub rooms: Arc<dyn Rooms>,
    pub scorer: Arc<dyn Scorer>,
    pub sink: Arc<dyn Sink>,
}

impl Effects {
    /// The real ones, for `config`.
    pub fn real(config: &Config) -> Effects {
        let commands: Arc<dyn Commands> = Arc::new(Shell);
        Effects {
            clock: Arc::new(crate::clock::SystemClock::default()),
            alarms: Arc::new(crate::clock::AlarmClock::start()),
            speech: Arc::new(Synthesiser::new(&config.sound)),
            clips: Arc::new(PipeWire {
                sink: config.sound.sink.clone(),
            }),
            rooms: Arc::new(MatrixSend {
                command: config.sound.matrix_send.clone(),
            }),
            scorer: Arc::new(ScorerSocket {
                socket: config.voiceprint.socket.clone(),
            }),
            sink: Arc::new(SinkWatch::new(config.sound.sink.clone())),
            commands,
        }
    }
}

/// Runs commands as child processes.
pub struct Shell;

/// The environment of a desktop command: a service inherits no session bus and no display.
fn desktop(command: &mut Command) {
    // SAFETY: getuid has no preconditions and cannot fail.
    let uid = unsafe { libc::getuid() };
    let defaults = [
        ("XDG_RUNTIME_DIR", format!("/run/user/{uid}")),
        (
            "DBUS_SESSION_BUS_ADDRESS",
            format!("unix:path=/run/user/{uid}/bus"),
        ),
        ("DISPLAY", ":0".to_string()),
    ];
    for (name, value) in defaults {
        if std::env::var_os(name).is_none() {
            command.env(name, value);
        }
    }
}

fn command(argv: &[&str]) -> Outcome<Command> {
    let (program, args) = argv
        .split_first()
        .ok_or_else(|| Fault::new("ValueError", "no command"))?;
    let mut command = Command::new(program);
    command.args(args).stdin(Stdio::null());
    Ok(command)
}

/// Read a pipe of a child to its end in a thread.
fn drain(pipe: Option<impl Read + Send + 'static>) -> Receiver<Vec<u8>> {
    let (tx, rx) = channel();
    std::thread::spawn(move || {
        let mut bytes = Vec::new();
        if let Some(mut pipe) = pipe {
            let _ = pipe.read_to_end(&mut bytes);
        }
        let _ = tx.send(bytes);
    });
    rx
}

/// Wait for `child` until `deadline`; `None` when it is still running then.
fn wait_until(child: &mut Child, deadline: Instant) -> Outcome<Option<i32>> {
    let mut pause = Duration::from_millis(1);
    loop {
        if let Some(status) = child.try_wait()? {
            use std::os::unix::process::ExitStatusExt;
            let signal = status.signal().map_or(-1, |s| -s);
            return Ok(Some(status.code().unwrap_or(signal)));
        }
        let left = deadline.saturating_duration_since(Instant::now());
        if left.is_zero() {
            return Ok(None);
        }
        std::thread::sleep(pause.min(left));
        pause = (pause * 2).min(Duration::from_millis(20));
    }
}

/// Run `command` to its end with `input` on its standard input. `timeout` covers all of it: the
/// input it may not read, and a child of its own that keeps its output open.
fn finish(mut command: Command, input: Option<&str>, timeout: f64) -> Outcome<Ran> {
    if input.is_some() {
        command.stdin(Stdio::piped());
    }
    command.stdout(Stdio::piped()).stderr(Stdio::piped());
    let mut child = command.spawn()?;
    let deadline = Instant::now() + crate::clock::span(timeout);
    let (out, err) = (drain(child.stdout.take()), drain(child.stderr.take()));
    if let (Some(text), Some(mut pipe)) = (input.map(str::to_string), child.stdin.take()) {
        // a command that does not read its input still says how it ended
        std::thread::spawn(move || pipe.write_all(text.as_bytes()));
    }
    let code = wait_until(&mut child, deadline)?;
    if code.is_none() {
        let _ = child.kill();
        let _ = child.wait();
    }
    let text = |pipe: Receiver<Vec<u8>>| {
        let left = deadline.saturating_duration_since(Instant::now());
        let bytes = pipe.recv_timeout(left).ok()?;
        Some(String::from_utf8_lossy(&bytes).into_owned())
    };
    let ran = code.and_then(|code| {
        Some(Ran {
            code,
            stdout: text(out)?,
            stderr: text(err)?,
        })
    });
    ran.ok_or_else(|| {
        Fault::new(
            "TimeoutExpired",
            format!("timed out after {timeout} seconds"),
        )
    })
}

impl Commands for Shell {
    fn run(&self, argv: &[&str], timeout: f64) -> Outcome<Ran> {
        let mut command = command(argv)?;
        desktop(&mut command);
        finish(command, None, timeout)
    }

    fn detach(&self, argv: &[&str]) -> Outcome<()> {
        use std::os::unix::process::CommandExt;
        let mut command = command(argv)?;
        command
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .process_group(0);
        let mut child = command.spawn()?;
        std::thread::spawn(move || child.wait());
        Ok(())
    }
}

/// The text of the first line from `stream`, at most `most` bytes.
fn first_line(stream: &mut UnixStream, most: usize) -> std::io::Result<String> {
    let mut seen = Vec::new();
    let mut chunk = [0; 4096];
    while !seen.contains(&b'\n') && seen.len() < most {
        let n = stream.read(&mut chunk)?;
        if n == 0 {
            break;
        }
        seen.extend_from_slice(&chunk[..n]);
    }
    let line = seen.split(|b| *b == b'\n').next().unwrap_or_default();
    Ok(String::from_utf8_lossy(line).into_owned())
}

/// One line to the socket at `path`, one line back.
fn ask_socket(path: &Path, line: &str, timeout: Duration, most: usize) -> std::io::Result<String> {
    let mut stream = UnixStream::connect(path)?;
    stream.set_read_timeout(Some(timeout))?;
    stream.set_write_timeout(Some(timeout))?;
    stream.write_all(format!("{line}\n").as_bytes())?;
    first_line(&mut stream, most)
}

/// The resident synthesiser on its socket, else its command run once.
pub struct Synthesiser {
    socket: PathBuf,
    bin: String,
    model: String,
}

impl Synthesiser {
    fn new(sound: &Sound) -> Synthesiser {
        Synthesiser {
            socket: sound.tts_socket.clone(),
            bin: sound.tts_bin.clone(),
            model: sound.tts_model.clone(),
        }
    }

    /// Whether the resident synthesiser wrote `out`. Why not is logged, never the text.
    fn resident(&self, text: &str, out: &Path) -> bool {
        if !self.socket.exists() {
            return false;
        }
        let ask = json!({"text": text, "out": out.to_string_lossy()}).to_string();
        let answer = match ask_socket(&self.socket, &ask, Duration::from_secs(30), 65536) {
            Ok(line) => serde_json::from_str::<Value>(&line).unwrap_or_default(),
            Err(e) => {
                log(&format!("tts socket failed: {}: {e}", io_kind(&e)));
                return false;
            }
        };
        if answer.get("ok") == Some(&Value::Bool(true)) {
            return true;
        }
        let why = answer
            .get("error")
            .map(Value::to_string)
            .unwrap_or_default();
        log(&format!(
            "tts socket refused: {}",
            crate::text::clip(&why, 200)
        ));
        false
    }
}

impl Speech for Synthesiser {
    fn synthesize(&self, text: &str, out: &Path) -> Outcome<bool> {
        if self.resident(text, out) {
            return Ok(true);
        }
        let out = out.to_string_lossy();
        let ran = finish(
            command(&[&self.bin, &self.model, &out, "21", "4", text])?,
            None,
            120.0,
        )?;
        if ran.code != 0 {
            log(&format!("tts exited with {}", ran.code));
        }
        Ok(ran.code == 0)
    }
}

/// Plays through `pw-play`.
pub struct PipeWire {
    sink: String,
}

struct Player(Child);

impl Playing for Player {
    fn ended(&mut self) -> bool {
        !matches!(self.0.try_wait(), Ok(None))
    }

    fn stop(&mut self) {
        if self.ended() {
            return;
        }
        // SAFETY: the child has not been waited for (`ended` just said so), so its id is its own.
        if let Ok(pid) = i32::try_from(self.0.id()) {
            unsafe { libc::kill(pid, libc::SIGTERM) };
        }
        let deadline = Instant::now() + Duration::from_secs(5);
        if !matches!(wait_until(&mut self.0, deadline), Ok(Some(_))) {
            let _ = self.0.kill();
            let _ = self.0.wait();
        }
    }
}

impl Drop for Player {
    /// Never leave a player running behind a failed wait.
    fn drop(&mut self) {
        self.stop();
    }
}

impl Clips for PipeWire {
    fn play(&self, file: &Path) -> Outcome<Box<dyn Playing>> {
        let file = file.to_string_lossy();
        let mut argv = vec!["pw-play"];
        if !self.sink.is_empty() {
            argv.extend(["--target", &self.sink]);
        }
        argv.push(&file);
        let mut command = command(&argv)?;
        command.stdout(Stdio::null()).stderr(Stdio::null());
        Ok(Box::new(Player(command.spawn()?)))
    }
}

/// Posts through `iris-matrix-send`, the client that uses the gateway's live session.
pub struct MatrixSend {
    command: String,
}

/// One Matrix send may take this long.
const POST_S: f64 = 120.0;

impl Rooms for MatrixSend {
    fn text(&self, room: &str, text: &str) -> Outcome<Ran> {
        let to = format!("matrix:{room}");
        let argv = [&self.command, "-q", "--to", &to, "--text-only", "-"];
        finish(command(&argv)?, Some(text), POST_S)
    }

    fn upload(&self, room: &str, file: &Path) -> Outcome<Ran> {
        let to = format!("matrix:{room}");
        let media = format!("MEDIA:{}", file.display());
        finish(
            command(&[&self.command, "-q", "--to", &to, &media])?,
            None,
            POST_S,
        )
    }
}

/// The voiceprint scorer on its socket.
pub struct ScorerSocket {
    socket: Option<PathBuf>,
}

impl Scorer for ScorerSocket {
    fn score(&self, wav: &Path) -> Option<f64> {
        let socket = self.socket.as_ref().filter(|s| s.exists())?;
        let wav = wav.canonicalize().unwrap_or_else(|_| wav.to_path_buf());
        let ask = wav.to_string_lossy();
        let answer = match ask_socket(socket, &ask, Duration::from_millis(500), 256) {
            Ok(line) => line,
            Err(e) => {
                log(&format!("voiceprint: no answer ({})", io_kind(&e)));
                return None;
            }
        };
        let score = iris_spool::control::python_float(&answer);
        if score.is_none() {
            let word = answer.split(' ').next().filter(|w| !w.is_empty());
            log(&format!(
                "voiceprint: no score ({})",
                word.unwrap_or("empty")
            ));
        }
        score
    }
}

#[cfg(test)]
pub mod fake {
    //! Effects that only remember what was asked of them.
    use super::*;
    use crate::clock::fake::{FakeAlarms, FakeClock};
    use crate::clock::lock;
    use std::collections::HashMap;
    use std::sync::atomic::{AtomicBool, Ordering};
    use std::sync::Mutex;

    /// What happened, in order: `say ...`, `play ...`, `post <room> ...`, `run ...`.
    #[derive(Default)]
    pub struct World {
        pub done: Mutex<Vec<String>>,
        /// How a command that holds the key ends.
        pub answers: Mutex<HashMap<String, Outcome<Ran>>>,
        pub score: Mutex<Option<f64>>,
        pub silent: AtomicBool,
        pub mute_speech: AtomicBool,
        /// A player started now never exits by itself.
        pub stuck: AtomicBool,
    }

    impl World {
        fn note(&self, what: String) {
            lock(&self.done).push(what);
        }

        /// What was done so far that starts with `kind`, without it.
        pub fn seen(&self, kind: &str) -> Vec<String> {
            let done = lock(&self.done);
            done.iter()
                .filter_map(|d| d.strip_prefix(kind))
                .map(|d| d.trim_start().to_string())
                .collect()
        }

        /// A command whose line holds `part` prints `stdout` and exits with `code`.
        pub fn answer(&self, part: &str, code: i32, stdout: &str) {
            let ran = Ran {
                code,
                stdout: stdout.to_string(),
                stderr: String::new(),
            };
            lock(&self.answers).insert(part.to_string(), Ok(ran));
        }
    }

    pub struct Hands(pub Arc<World>);

    struct Over;
    impl Playing for Over {
        fn ended(&mut self) -> bool {
            true
        }
        fn stop(&mut self) {}
    }

    struct Stuck(Arc<World>);
    impl Playing for Stuck {
        fn ended(&mut self) -> bool {
            false
        }
        fn stop(&mut self) {
            self.0.note("stopped".to_string());
        }
    }

    impl Commands for Hands {
        fn run(&self, argv: &[&str], _timeout: f64) -> Outcome<Ran> {
            let line = argv.join(" ");
            self.0.note(format!("run {line}"));
            let answers = lock(&self.0.answers);
            let longest = answers
                .iter()
                .filter(|(part, _)| line.contains(part.as_str()))
                .max_by_key(|(part, _)| part.len());
            longest.map_or_else(|| Ok(Ran::default()), |(_, a)| a.clone())
        }
        fn detach(&self, argv: &[&str]) -> Outcome<()> {
            self.0.note(format!("detach {}", argv.join(" ")));
            Ok(())
        }
    }
    impl Speech for Hands {
        fn synthesize(&self, text: &str, _out: &Path) -> Outcome<bool> {
            self.0.note(format!("say {text}"));
            Ok(!self.0.mute_speech.load(Ordering::SeqCst))
        }
    }
    impl Clips for Hands {
        fn play(&self, file: &Path) -> Outcome<Box<dyn Playing>> {
            let name = file.file_name().unwrap_or_default().to_string_lossy();
            self.0.note(format!("play {name}"));
            if self.0.stuck.load(Ordering::SeqCst) {
                return Ok(Box::new(Stuck(Arc::clone(&self.0))));
            }
            Ok(Box::new(Over))
        }
    }
    impl Rooms for Hands {
        fn text(&self, room: &str, text: &str) -> Outcome<Ran> {
            self.0.note(format!("post {room} {text}"));
            Ok(Ran::default())
        }
        fn upload(&self, room: &str, file: &Path) -> Outcome<Ran> {
            let name = file.file_name().unwrap_or_default().to_string_lossy();
            self.0.note(format!("upload {room} {name}"));
            Ok(Ran::default())
        }
    }
    impl Scorer for Hands {
        fn score(&self, _wav: &Path) -> Option<f64> {
            self.0.note("score".to_string());
            *lock(&self.0.score)
        }
    }
    impl Sink for Hands {
        fn silent(&self) -> bool {
            self.0.silent.load(Ordering::SeqCst)
        }
    }

    /// The fakes together, with their clock at 1000 s.
    pub struct Fakes {
        pub world: Arc<World>,
        pub clock: Arc<FakeClock>,
        pub alarms: Arc<FakeAlarms>,
        pub effects: Effects,
    }

    pub fn fakes() -> Fakes {
        let world = Arc::new(World::default());
        let clock = FakeClock::at(1000.0);
        let alarms = Arc::new(FakeAlarms::default());
        let hands = Arc::new(Hands(Arc::clone(&world)));
        let effects = Effects {
            clock: clock.clone(),
            alarms: alarms.clone(),
            commands: hands.clone(),
            speech: hands.clone(),
            clips: hands.clone(),
            rooms: hands.clone(),
            scorer: hands.clone(),
            sink: hands,
        };
        Fakes {
            world,
            clock,
            alarms,
            effects,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_command_says_how_it_ended_and_a_slow_one_is_killed() {
        let ran = Shell.run(&["/bin/sh", "-c", "echo out; echo err >&2; exit 3"], 5.0);
        let want = Ran {
            code: 3,
            stdout: "out\n".into(),
            stderr: "err\n".into(),
        };
        assert_eq!(ran, Ok(want));
        let began = Instant::now();
        let slow = Shell.run(&["/bin/sleep", "20"], 0.1);
        assert_eq!(slow.map_err(|f| f.kind), Err("TimeoutExpired"));
        assert!(began.elapsed() < Duration::from_secs(5));
        let gone = Shell.run(&["/no/such/program"], 1.0);
        assert_eq!(gone.map_err(|f| f.kind), Err("FileNotFoundError"));
        let fed = finish(command(&["/bin/cat"]).unwrap(), Some("-x\nMEDIA:/y"), 5.0);
        assert_eq!(fed.map(|r| r.stdout), Ok("-x\nMEDIA:/y".to_string()));
    }

    #[test]
    fn a_child_that_keeps_the_output_open_is_covered_by_the_limit() {
        let began = Instant::now();
        let held = Shell.run(&["/bin/sh", "-c", "/bin/sleep 6 & echo done"], 0.3);
        assert_eq!(held.map_err(|f| f.kind), Err("TimeoutExpired"));
        let deaf = finish(
            command(&["/bin/sleep", "6"]).unwrap(),
            Some(&"x".repeat(1 << 20)),
            0.3,
        );
        assert_eq!(deaf.map_err(|f| f.kind), Err("TimeoutExpired"));
        assert!(began.elapsed() < Duration::from_secs(3));
    }

    #[test]
    fn a_player_that_is_stopped_is_gone() {
        let mut player = Player(Command::new("/bin/sleep").arg("20").spawn().expect("sleep"));
        assert!(!player.ended());
        player.stop();
        assert!(player.ended());
    }
}
