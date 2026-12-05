//! The shims: small executables that stand in for every command the relay runs.
//!
//! Each name in [`COMMANDS`] gets a two-line shell wrapper in the sandbox's `bin/`, which runs
//! this program as `iris-scenarios shim <socket> <name> <args...>`. The shim sends its argv and
//! stdin to the sandbox's shim server (a thread of the harness), which numbers the call, records
//! it, and answers from the scenario's script: an exit code, stdout, stderr and a delay. The
//! shim waits out the delay (so a player that is killed mid-way is seen as cut: its connection
//! closes before the shim says it is done), prints, and exits with the scripted code.
//!
//! Recording happens in the server, in one place, so every call has a place in the one ordered
//! transcript. The recorded lane depends on the command: `matrix` for the Matrix client,
//! `audio` for the player (what was said or which clip, and whether `.speaking` existed when it
//! started: the relay must touch it before it plays), `tts` for the synthesiser binary,
//! `cmd` for the rest, and `tripwire` for everything when the sandbox is a tripwire (nothing
//! scripted, every call refused with exit 99).

use std::collections::HashMap;
use std::io::{BufRead, BufReader, IsTerminal, Read, Write};
use std::os::unix::fs::PermissionsExt;
use std::os::unix::net::UnixStream;
use std::path::{Path, PathBuf};
use std::sync::{mpsc, Arc, Mutex, PoisonError};
use std::thread;
use std::time::Duration;

use serde_json::{json, Value};

use crate::error::{with_context, Error, Result};
use crate::jv::{as_obj, opt_i64, opt_str, opt_u64, unknown_keys};
use crate::normalise::Normaliser;
use crate::recorder::Recorder;
use crate::sockets::{conn_handler_for, read_one_line, silent_wav, SpeechMap, UnixServer};

/// Every command the relay can run, one shim each.
pub const COMMANDS: &[&str] = &[
    "pw-play",
    "soloist",
    "playerctl",
    "iris-lamp",
    "iris-matrix-send",
    "iris-tts",
    "iris-listen",
    "hermes",
    "python3",
];

/// Commands that are refused by default (exit 127): the relay is not meant to run them.
const REFUSED_BY_DEFAULT: &[&str] = &["hermes", "iris-listen", "python3"];

/// How long the player shim "plays" when no rule says otherwise. It is the time `.speaking`
/// exists for a clip, so it must be long next to the control-file watcher's poll.
pub const DEFAULT_PLAY_MS: u64 = 150;

/// How long the shim waits for stdin before it records none.
const STDIN_WAIT: Duration = Duration::from_millis(100);

/// One scripted answer of a command.
#[derive(Clone, Debug)]
pub struct ShimRule {
    /// Text the arguments (joined by spaces) must contain; `None` takes any call.
    pub matching: Option<String>,
    /// The exit code.
    pub exit: i32,
    /// What it prints on stdout.
    pub stdout: String,
    /// What it prints on stderr.
    pub stderr: String,
    /// Milliseconds it takes.
    pub delay_ms: Option<u64>,
    /// How many calls the rule takes (all when `None`).
    pub times: Option<u64>,
}

/// The scripted rules of every command.
pub type Scripts = HashMap<String, Vec<ShimRule>>;

/// Read the `commands` object of a scenario.
pub fn parse_scripts(value: &Value) -> Result<Scripts> {
    let map = as_obj(value, "commands")?;
    let mut scripts = Scripts::new();
    for (name, rules) in map {
        if !COMMANDS.contains(&name.as_str()) {
            return Err(Error::new(format!(
                "commands: unknown command `{name}` (known: {})",
                COMMANDS.join(", ")
            )));
        }
        let list = rules
            .as_array()
            .ok_or_else(|| Error::new(format!("commands.{name}: expected an array of rules")))?;
        let parsed = list
            .iter()
            .map(|r| parse_rule(r).map_err(|e| e.context(format!("commands.{name}"))))
            .collect::<Result<Vec<_>>>()?;
        scripts.insert(name.clone(), parsed);
    }
    Ok(scripts)
}

fn parse_rule(value: &Value) -> Result<ShimRule> {
    let o = as_obj(value, "rule")?;
    unknown_keys(
        o,
        &["match", "exit", "stdout", "stderr", "delay_ms", "times"],
        "rule",
    )?;
    Ok(ShimRule {
        matching: opt_str(o, "match")?,
        exit: opt_i64(o, "exit")?.unwrap_or(0) as i32,
        stdout: opt_str(o, "stdout")?.unwrap_or_default(),
        stderr: opt_str(o, "stderr")?.unwrap_or_default(),
        delay_ms: opt_u64(o, "delay_ms")?,
        times: opt_u64(o, "times")?,
    })
}

/// The wrapper scripts, one per command, in `bin_dir`. `exe` is the program that runs the
/// shim (`iris-scenarios`), `socket` the shim server's socket.
pub fn write_wrappers(bin_dir: &Path, exe: &Path, socket: &Path) -> Result<()> {
    for name in COMMANDS {
        let script = format!(
            "#!/bin/sh\nexec {} shim {} {} \"$@\"\n",
            shell_quote(exe)?,
            shell_quote(socket)?,
            name
        );
        let path = bin_dir.join(name);
        with_context(
            std::fs::write(&path, script),
            format!("writing {}", path.display()),
        )?;
        with_context(
            std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o755)),
            "making a shim executable",
        )?;
    }
    Ok(())
}

fn shell_quote(path: &Path) -> Result<String> {
    let text = path.to_string_lossy();
    if text.contains('\'') {
        return Err(Error::new(format!(
            "a path with a quote cannot be used: {text}"
        )));
    }
    Ok(format!("'{text}'"))
}

/// The state the shim server needs.
pub struct ShimConfig {
    /// The scripted rules.
    pub scripts: Scripts,
    /// Refuse every call and record it on the `tripwire` lane.
    pub tripwire: bool,
    /// Which text each synthesised wav holds.
    pub speech: Arc<SpeechMap>,
    /// Where calls are recorded.
    pub recorder: Arc<Recorder>,
    /// The normaliser.
    pub norm: Normaliser,
    /// The sandbox root (only wavs under it, or `/dev/shm/iris-say-`, are ever written).
    pub root: PathBuf,
    /// The spool directory, where `.speaking` lives.
    pub spool: PathBuf,
}

/// The shim server's state.
pub struct ShimServer {
    cfg: ShimConfig,
    used: Mutex<HashMap<(String, usize), u64>>,
}

/// What the server tells a shim to do.
struct Verdict {
    exit: i32,
    stdout: String,
    stderr: String,
    delay_ms: u64,
}

impl ShimServer {
    /// A server for `cfg`.
    pub fn new(cfg: ShimConfig) -> Arc<ShimServer> {
        Arc::new(ShimServer {
            cfg,
            used: Mutex::new(HashMap::new()),
        })
    }

    /// Listen on `socket`.
    pub fn listen(self: &Arc<Self>, socket: &Path) -> Result<UnixServer> {
        UnixServer::start(socket, conn_handler_for(self, Self::serve))
    }

    fn verdict(&self, name: &str, joined: &str) -> Verdict {
        let default_delay = if name == "pw-play" {
            DEFAULT_PLAY_MS
        } else {
            0
        };
        if self.cfg.tripwire {
            return Verdict {
                exit: 99,
                stdout: String::new(),
                stderr: "tripwire: this command must not run in the sandbox\n".to_string(),
                delay_ms: 0,
            };
        }
        let mut used = self.used.lock().unwrap_or_else(PoisonError::into_inner);
        for (i, rule) in self.cfg.scripts.get(name).into_iter().flatten().enumerate() {
            let key = (name.to_string(), i);
            let taken = used.get(&key).copied().unwrap_or(0);
            let applies = rule.matching.as_ref().is_none_or(|m| joined.contains(m))
                && rule.times.is_none_or(|t| taken < t);
            if applies {
                used.insert(key, taken + 1);
                return Verdict {
                    exit: rule.exit,
                    stdout: rule.stdout.clone(),
                    stderr: rule.stderr.clone(),
                    delay_ms: rule.delay_ms.unwrap_or(default_delay),
                };
            }
        }
        if REFUSED_BY_DEFAULT.contains(&name) {
            return Verdict {
                exit: 127,
                stdout: String::new(),
                stderr: format!("{name}: not available in the sandbox\n"),
                delay_ms: 0,
            };
        }
        Verdict {
            exit: 0,
            stdout: String::new(),
            stderr: String::new(),
            delay_ms: default_delay,
        }
    }

    fn serve(&self, mut stream: UnixStream) {
        let Some(line) = read_one_line(&stream) else {
            return;
        };
        let call: Value = serde_json::from_str(&line).unwrap_or(Value::Null);
        let name = call["name"].as_str().unwrap_or("").to_string();
        let argv: Vec<String> = call["argv"]
            .as_array()
            .map(|a| {
                a.iter()
                    .filter_map(|v| v.as_str().map(str::to_string))
                    .collect()
            })
            .unwrap_or_default();
        let stdin = call["stdin"].as_str().unwrap_or("").to_string();
        let verdict = self.verdict(&name, &argv.join(" "));
        let lane = self.record(&name, &argv, &stdin);
        let reply = json!({"exit": verdict.exit, "stdout": verdict.stdout, "stderr": verdict.stderr, "delay_ms": verdict.delay_ms});
        if stream.write_all(format!("{reply}\n").as_bytes()).is_err() {
            return;
        }
        let waited = Duration::from_millis(verdict.delay_ms) + Duration::from_secs(10);
        let _ = stream.set_read_timeout(Some(waited));
        let mut done = String::new();
        let n = BufReader::new(&stream).read_line(&mut done).unwrap_or(0);
        if n == 0 {
            self.recorder_cut(&lane, &name, &argv);
        }
    }

    /// Record a call and return what to call a cut of it.
    fn record(&self, name: &str, argv: &[String], stdin: &str) -> Value {
        let rec = &self.cfg.recorder;
        let shown: Vec<String> = argv.iter().map(|a| self.cfg.norm.text(a)).collect();
        if self.cfg.tripwire {
            rec.push("tripwire", json!({"cmd": name, "argv": shown}));
            return Value::Null;
        }
        match name {
            "pw-play" => {
                let what = self.played(argv);
                let speaking = self.cfg.spool.join(".speaking").exists();
                let mut event = what.clone();
                event["speaking"] = Value::Bool(speaking);
                rec.push("audio", event);
                what
            }
            "iris-matrix-send" => {
                rec.push("matrix", self.matrix_call(&shown, stdin));
                Value::Null
            }
            "iris-tts" => {
                self.spawned_speech(argv);
                Value::Null
            }
            _ => {
                let mut data = json!({"cmd": name, "argv": shown});
                if !stdin.is_empty() {
                    data["stdin"] = Value::String(self.cfg.norm.text(stdin));
                }
                rec.push("cmd", data);
                json!({"cmd": name})
            }
        }
    }

    fn recorder_cut(&self, what: &Value, name: &str, argv: &[String]) {
        let rec = &self.cfg.recorder;
        match name {
            "pw-play" => rec.push("audio", json!({"cut": what})),
            "iris-matrix-send" | "iris-tts" => {}
            _ if self.cfg.tripwire => {}
            _ => rec.push(
                "cmd",
                json!({"cmd": name, "cut": true, "argv": argv.iter().map(|a| self.cfg.norm.text(a)).collect::<Vec<_>>()}),
            ),
        }
    }

    /// What the player was asked to play: the text of a synthesised wav, or the clip.
    fn played(&self, argv: &[String]) -> Value {
        let wav = argv.last().map_or("", String::as_str);
        if let Some(text) = self.cfg.speech.text_of(wav) {
            return json!({"say": self.cfg.norm.text(&text)});
        }
        json!({"clip": self.cfg.norm.text(wav)})
    }

    fn matrix_call(&self, shown: &[String], stdin: &str) -> Value {
        let mut flags = Vec::new();
        let mut to = Value::Null;
        let mut text = Value::Null;
        let mut rest = shown.iter();
        while let Some(arg) = rest.next() {
            if arg == "--to" {
                to = rest.next().map_or(Value::Null, |v| json!(v));
            } else if arg.starts_with('-') && arg.len() > 1 {
                flags.push(arg.clone());
            } else {
                text = json!(arg);
            }
        }
        // "-" as the message means "read it from stdin": the record shows the text that was
        // sent, wherever it came from.
        if text == json!("-") {
            return json!({"to": to, "flags": flags, "text": self.cfg.norm.text(stdin)});
        }
        let mut data = json!({"to": to, "flags": flags, "text": text});
        if !stdin.is_empty() {
            data["stdin"] = Value::String(self.cfg.norm.text(stdin));
        }
        data
    }

    /// The synthesiser binary: `<model> <wav> <speaker> <speed> <text>`.
    fn spawned_speech(&self, argv: &[String]) {
        let wav = argv
            .iter()
            .find(|a| a.ends_with(".wav"))
            .cloned()
            .unwrap_or_default();
        let text = argv.last().cloned().unwrap_or_default();
        let writable =
            wav.starts_with("/dev/shm/iris-say-") || Path::new(&wav).starts_with(&self.cfg.root);
        if writable {
            self.cfg.speech.remember(&wav, &text);
            let _ = std::fs::write(&wav, silent_wav());
        }
        self.cfg.recorder.push(
            "tts",
            json!({"via": "spawn", "text": self.cfg.norm.text(&text), "result": if writable { "ok" } else { "refused" }}),
        );
    }
}

/// Run as a shim: `args` are `<socket> <name> <argv...>`. Returns the exit code.
pub fn run_shim(args: &[String]) -> i32 {
    let (Some(socket), Some(name)) = (args.first(), args.get(1)) else {
        eprintln!("usage: iris-scenarios shim <socket> <name> [args...]");
        return 98;
    };
    let argv = &args[2..];
    let stdin = read_stdin();
    let mut stream = match UnixStream::connect(socket) {
        Ok(s) => s,
        Err(e) => {
            eprintln!("{name}: the sandbox is gone ({e})");
            return 98;
        }
    };
    let call = json!({"name": name, "argv": argv, "stdin": stdin});
    if stream.write_all(format!("{call}\n").as_bytes()).is_err() {
        return 98;
    }
    let mut reply = String::new();
    if BufReader::new(&stream).read_line(&mut reply).unwrap_or(0) == 0 {
        return 98;
    }
    let verdict: Value = serde_json::from_str(&reply).unwrap_or(Value::Null);
    thread::sleep(Duration::from_millis(
        verdict["delay_ms"].as_u64().unwrap_or(0),
    ));
    let _ = stream.write_all(b"done\n");
    let _ = std::io::stdout().write_all(verdict["stdout"].as_str().unwrap_or("").as_bytes());
    let _ = std::io::stderr().write_all(verdict["stderr"].as_str().unwrap_or("").as_bytes());
    let _ = std::io::stdout().flush();
    verdict["exit"].as_i64().unwrap_or(0) as i32
}

/// What arrives on stdin within [`STDIN_WAIT`] (nothing for a terminal or an idle pipe).
fn read_stdin() -> String {
    if std::io::stdin().is_terminal() {
        return String::new();
    }
    let (tx, rx) = mpsc::channel();
    thread::spawn(move || {
        let mut text = Vec::new();
        let _ = std::io::stdin().take(1 << 20).read_to_end(&mut text);
        let _ = tx.send(String::from_utf8_lossy(&text).into_owned());
    });
    rx.recv_timeout(STDIN_WAIT).unwrap_or_default()
}

#[cfg(test)]
mod tests {
    use super::*;
    use iris_core::scratch::Scratch;

    fn server(scripts: Value, tripwire: bool) -> (Arc<ShimServer>, Arc<Recorder>, Scratch) {
        let dir = Scratch::new("shim-test").unwrap();
        let rec = Recorder::new();
        let cfg = ShimConfig {
            scripts: parse_scripts(&scripts).unwrap(),
            tripwire,
            speech: Arc::new(SpeechMap::default()),
            recorder: Arc::clone(&rec),
            norm: Normaliser::new(dir.path()),
            root: dir.path().to_path_buf(),
            spool: dir.path().to_path_buf(),
        };
        (ShimServer::new(cfg), rec, dir)
    }

    #[test]
    fn rules_apply_in_order_with_their_counts_and_defaults() {
        let (srv, _, _dir) = server(
            json!({"soloist": [
                {"match": "ctl status", "stdout": "active device: yes\n", "times": 1},
                {"match": "ctl now", "exit": 3}
            ]}),
            false,
        );
        assert_eq!(
            srv.verdict("soloist", "ctl status").stdout,
            "active device: yes\n"
        );
        assert_eq!(srv.verdict("soloist", "ctl status").stdout, "");
        assert_eq!(srv.verdict("soloist", "ctl now").exit, 3);
        assert_eq!(srv.verdict("pw-play", "x.wav").delay_ms, DEFAULT_PLAY_MS);
        assert_eq!(srv.verdict("hermes", "x").exit, 127);
    }

    #[test]
    fn a_tripwire_refuses_everything_and_ignores_scripts() {
        let (srv, _, _dir) = server(json!({"soloist": [{"exit": 0}]}), true);
        assert_eq!(srv.verdict("soloist", "ctl now").exit, 99);
    }

    #[test]
    fn a_shim_run_is_recorded_and_answers_from_its_rule() {
        let (srv, rec, dir) = server(json!({"iris-lamp": [{"stdout": "ok\n", "exit": 0}]}), false);
        let sock = dir.join("shim.sock");
        let _listener = srv.listen(&sock).unwrap();
        let args = vec![
            sock.to_string_lossy().into_owned(),
            "iris-lamp".to_string(),
            "preset".to_string(),
            "warm".to_string(),
        ];
        assert_eq!(run_shim(&args), 0);
        assert!(rec.wait_for(Duration::from_secs(5), |e| !e.is_empty()));
        let events = rec.events();
        assert_eq!(events[0].lane, "cmd");
        assert_eq!(events[0].data["argv"], json!(["preset", "warm"]));
    }

    #[test]
    fn a_matrix_call_is_split_into_target_flags_and_text() {
        let (srv, _, _dir) = server(json!({}), false);
        let shown: Vec<String> = ["-q", "--to", "matrix:!r:test", "Iris: hi"]
            .iter()
            .map(|s| s.to_string())
            .collect();
        assert_eq!(
            srv.matrix_call(&shown, ""),
            json!({"to": "matrix:!r:test", "flags": ["-q"], "text": "Iris: hi"})
        );
    }

    #[test]
    fn a_matrix_message_read_from_stdin_is_recorded_as_the_text() {
        let (srv, _, _dir) = server(json!({}), false);
        let shown: Vec<String> = ["-q", "--to", "matrix:!r:test", "--text-only", "-"]
            .iter()
            .map(|s| s.to_string())
            .collect();
        assert_eq!(
            srv.matrix_call(&shown, "MEDIA:/x is only text"),
            json!({"to": "matrix:!r:test", "flags": ["-q", "--text-only"], "text": "MEDIA:/x is only text"})
        );
    }

    #[test]
    fn an_unknown_command_in_a_script_is_an_error() {
        assert!(parse_scripts(&json!({"rm": []})).is_err());
    }
}
