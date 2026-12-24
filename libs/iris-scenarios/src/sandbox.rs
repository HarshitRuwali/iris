//! The sandbox: a temporary home in which a relay process runs with nothing real in reach.
//!
//! One sandbox is one directory tree under the system temporary directory, removed when the
//! sandbox is dropped (also when a scenario fails):
//!
//! ```text
//! <root>/home/      HOME (and XDG_CONFIG_HOME, XDG_DATA_HOME, XDG_CACHE_HOME, XDG_STATE_HOME)
//! <root>/data/      IRIS_DATA_DIR: voice-spool/, voice-notes/, voice-notes-room, work-room, ...
//! <root>/hermes/background/   IRIS_BG_DIR (a seed file named `bg/<file>` goes there)
//! <root>/run/       XDG_RUNTIME_DIR: the speech, voiceprint and shim sockets
//! <root>/bin/       the shims, the only entry of PATH
//! <root>/hermes/    HERMES_HOME, with the .env file that holds the sandbox's API key
//! <root>/tmp/       TMPDIR
//! ```
//!
//! The relay is started with an environment built here and nothing else: no variable is
//! inherited, every variable the relay reads is set (to the value the relay would default to,
//! or to one that points into the sandbox), and every address is `127.0.0.1` on a port the
//! sandbox's own fake listens on. [`ENV_NOT_SET`] would name a variable left unset on purpose,
//! and why; it is empty today. The confinement test reads the relay's source and fails when the
//! relay reads a variable that is neither set nor listed there.

use std::path::{Path, PathBuf};
use std::sync::Arc;

use iris_core::scratch::Scratch;
use serde_json::Value;

use crate::error::{with_context, Error, Result};
use crate::fast::{Fast, FastReply, CLAUDE_KEY, MESSAGES_PATH};
use crate::gateway::{Gateway, RunScript, API_KEY};
use crate::http::Server;
use crate::inputs::Inputs;
use crate::jv::{arr, as_obj, opt_bool, opt_obj, unknown_keys};
use crate::normalise::Normaliser;
use crate::recorder::Recorder;
use crate::shim::{parse_scripts, write_wrappers, Scripts, ShimConfig, ShimServer};
use crate::sockets::{
    silent_wav, Speech, SpeechMap, SpeechScript, UnixServer, Voiceprint, VoiceprintScript,
};
use crate::watch::Watcher;

/// The longest socket path a unix socket can have is 107 bytes; keep well inside it.
const MAX_SOCKET_PATH: usize = 100;

/// Variables the relay's code can read that the sandbox leaves unset, with the reason for each.
/// None today: a variable goes here only when leaving it unset is safe and is explained.
pub const ENV_NOT_SET: &[(&str, &str)] = &[];

/// A file the scenario puts in the data directory before the relay starts.
#[derive(Clone, Debug)]
pub struct SeedFile {
    /// The path inside the data directory (a path starting with `bg/` is inside IRIS_BG_DIR).
    pub path: String,
    /// The content.
    pub content: Vec<u8>,
}

/// What a scenario asks of its sandbox.
#[derive(Clone, Debug, Default)]
pub struct Setup {
    /// Environment overrides, by name.
    pub env: Vec<(String, String)>,
    /// Files for the data directory.
    pub files: Vec<SeedFile>,
    /// The gateway's run scripts.
    pub gateway: Vec<RunScript>,
    /// The fast tier's replies; `None` turns the fast tier off.
    pub fast: Option<Vec<FastReply>>,
    /// The speech server's script.
    pub tts: SpeechScript,
    /// The voiceprint scorer's script; `None` turns the gate off.
    pub voiceprint: Option<VoiceprintScript>,
    /// The scripted answers of the commands.
    pub commands: Scripts,
    /// Extra control files to observe.
    pub watch: Vec<String>,
    /// The phone endpoint; `None` turns it off.
    pub phone: Option<crate::phone::Endpoint>,
    /// Refuse every command (the self-test).
    pub tripwire: bool,
}

const SETUP_KEYS: &[&str] = &[
    "env",
    "files",
    "gateway",
    "fast",
    "tts",
    "voiceprint",
    "commands",
    "watch",
    "phone",
];

impl Setup {
    /// Read the setup keys of a scenario (`env`, `files`, `gateway`, ...) from its object.
    pub fn parse(o: &crate::jv::Obj) -> Result<Setup> {
        let mut setup = Setup::default();
        setup.read_files(o)?;
        setup.read_http_fakes(o)?;
        setup.read_socket_fakes(o)?;
        if let Some(env) = opt_obj(o, "env")? {
            for (k, v) in env {
                let text = v
                    .as_str()
                    .ok_or_else(|| Error::new(format!("env.{k}: expected a string")))?;
                setup.env.push((k.clone(), text.to_string()));
            }
        }
        setup.phone = o
            .get("phone")
            .map(crate::phone::Endpoint::parse)
            .transpose()?;
        setup.watch = crate::jv::str_list(o, "watch")?;
        Ok(setup)
    }

    fn read_files(&mut self, o: &crate::jv::Obj) -> Result<()> {
        if let Some(files) = opt_obj(o, "files")? {
            for (path, spec) in files {
                self.files.push(SeedFile {
                    path: path.clone(),
                    content: seed_content(spec).map_err(|e| e.context(format!("files.{path}")))?,
                });
            }
        }
        Ok(())
    }

    /// The scripts of the two HTTP fakes: the gateway and the fast tier.
    fn read_http_fakes(&mut self, o: &crate::jv::Obj) -> Result<()> {
        if let Some(gw) = opt_obj(o, "gateway")? {
            unknown_keys(gw, &["runs"], "gateway")?;
            self.gateway = arr(gw, "runs")?
                .iter()
                .map(RunScript::parse)
                .collect::<Result<Vec<_>>>()?;
        }
        if let Some(fast) = opt_obj(o, "fast")? {
            unknown_keys(fast, &["replies"], "fast")?;
            self.fast = Some(
                arr(fast, "replies")?
                    .iter()
                    .map(FastReply::parse)
                    .collect::<Result<Vec<_>>>()?,
            );
        }
        Ok(())
    }

    /// The scripts of the speech and voiceprint sockets and of the commands.
    fn read_socket_fakes(&mut self, o: &crate::jv::Obj) -> Result<()> {
        if let Some(v) = o.get("tts") {
            self.tts = SpeechScript::parse(v)?;
        }
        if let Some(v) = o.get("voiceprint") {
            self.voiceprint = Some(VoiceprintScript::parse(v)?);
        }
        if let Some(v) = o.get("commands") {
            self.commands = parse_scripts(v)?;
        }
        Ok(())
    }

    /// The setup keys a scenario may carry.
    pub fn keys() -> &'static [&'static str] {
        SETUP_KEYS
    }
}

/// A seed file's content: a string as it is, `{"wav": true}` a silent wav, `{"json": v}` the
/// JSON text of `v`.
fn seed_content(spec: &Value) -> Result<Vec<u8>> {
    if let Some(text) = spec.as_str() {
        return Ok(text.as_bytes().to_vec());
    }
    let o = as_obj(spec, "seed file")?;
    unknown_keys(o, &["wav", "json"], "seed file")?;
    if opt_bool(o, "wav")?.unwrap_or(false) {
        return Ok(silent_wav());
    }
    match o.get("json") {
        Some(v) => Ok(format!("{v}\n").into_bytes()),
        None => Err(Error::new(
            "expected a string, {\"wav\": true} or {\"json\": ...}",
        )),
    }
}

/// Where everything is inside a sandbox.
#[derive(Clone, Debug)]
pub struct Paths {
    /// The sandbox root.
    pub root: PathBuf,
    /// HOME.
    pub home: PathBuf,
    /// IRIS_DATA_DIR.
    pub data: PathBuf,
    /// The spool directory.
    pub spool: PathBuf,
    /// The notes directory the relay moves sessions to.
    pub notes: PathBuf,
    /// IRIS_BG_DIR.
    pub bg: PathBuf,
    /// XDG_RUNTIME_DIR.
    pub run: PathBuf,
    /// The shims.
    pub bin: PathBuf,
    /// HERMES_HOME.
    pub hermes: PathBuf,
    /// TMPDIR.
    pub tmp: PathBuf,
}

impl Paths {
    fn new(root: &Path) -> Paths {
        let data = root.join("data");
        Paths {
            root: root.to_path_buf(),
            home: root.join("home"),
            spool: data.join("voice-spool"),
            notes: data.join("voice-notes"),
            data,
            bg: root.join("hermes/background"),
            run: root.join("run"),
            bin: root.join("bin"),
            hermes: root.join("hermes"),
            tmp: root.join("tmp"),
        }
    }

    fn create(&self) -> Result<()> {
        for dir in [
            &self.home,
            &self.spool,
            &self.notes,
            &self.data.join("context"),
            &self.bg,
            &self.run,
            &self.bin,
            &self.hermes,
            &self.tmp,
            &self.home.join(".config/iris"),
            &self.home.join(".local/share"),
            &self.root.join("models/tts"),
        ] {
            with_context(
                std::fs::create_dir_all(dir),
                format!("creating {}", dir.display()),
            )?;
        }
        Ok(())
    }
}

/// A sandbox with its fakes running.
pub struct Sandbox {
    /// Where everything is.
    pub paths: Paths,
    /// Where effects are recorded.
    pub recorder: Arc<Recorder>,
    /// The normaliser for this sandbox.
    pub norm: Normaliser,
    /// The phone endpoint's port, 0 when it is off.
    pub phone_port: u16,
    env: Vec<(String, String)>,
    watcher: Option<Watcher>,
    unix: Vec<UnixServer>,
    http: Vec<Server>,
    scratch: Scratch,
}

impl Sandbox {
    /// Build a sandbox for `setup`. `exe` is the program the shims run (`iris-scenarios`).
    pub fn new(setup: &Setup, exe: &Path) -> Result<Sandbox> {
        let scratch = with_context(Scratch::new("scn"), "creating the sandbox directory")?;
        let paths = Paths::new(scratch.path());
        if paths.run.join("iris-voiceprint.sock").as_os_str().len() > MAX_SOCKET_PATH {
            return Err(Error::new(format!(
                "the sandbox path {} is too long for a unix socket; set TMPDIR to a shorter directory",
                paths.root.display()
            )));
        }
        paths.create()?;
        let recorder = Recorder::new();
        let norm = Normaliser::new(&paths.root);
        let mut sandbox = Sandbox {
            phone_port: 0,
            env: Vec::new(),
            watcher: None,
            unix: Vec::new(),
            http: Vec::new(),
            norm: norm.clone(),
            recorder: Arc::clone(&recorder),
            paths,
            scratch,
        };
        sandbox.seed(setup)?;
        sandbox.start_fakes(setup, exe)?;
        Ok(sandbox)
    }

    fn seed(&self, setup: &Setup) -> Result<()> {
        let p = &self.paths;
        let defaults: [(PathBuf, Vec<u8>); 2] = [
            (
                p.data.join("voice-notes-room"),
                b"!notes:sandbox.test\n".to_vec(),
            ),
            (
                p.hermes.join(".env"),
                format!("API_SERVER_KEY={API_KEY}\n").into_bytes(),
            ),
        ];
        for (path, content) in defaults {
            with_context(
                std::fs::write(&path, content),
                format!("writing {}", path.display()),
            )?;
        }
        let key = p.root.join("anthropic.key");
        with_context(
            iris_core::atomic::write_private(&key, CLAUDE_KEY.as_bytes()),
            "writing the sandbox's Claude key",
        )?;
        for file in &setup.files {
            let path = match file.path.strip_prefix("bg/") {
                Some(job) => p.bg.join(job),
                None => p.data.join(&file.path),
            };
            if let Some(parent) = path.parent() {
                with_context(std::fs::create_dir_all(parent), "creating a seed directory")?;
            }
            with_context(
                std::fs::write(&path, &file.content),
                format!("writing {}", path.display()),
            )?;
        }
        Ok(())
    }

    fn start_fakes(&mut self, setup: &Setup, exe: &Path) -> Result<()> {
        let rec = &self.recorder;
        let norm = &self.norm;
        let gateway = Gateway::new(setup.gateway.clone(), Arc::clone(rec), norm.clone());
        let gateway = Server::start_for(&gateway, Gateway::handle)?;
        let fast = Fast::new(
            setup.fast.clone().unwrap_or_default(),
            Arc::clone(rec),
            norm.clone(),
        );
        let fast = Server::start_for(&fast, Fast::handle)?;
        let map = Arc::new(SpeechMap::default());
        let run = self.paths.run.clone();
        let tts_socket = run.join("iris-tts.sock");
        if !setup.tts.absent && !setup.tripwire {
            let speech = Speech::new(
                setup.tts.clone(),
                Arc::clone(&map),
                Arc::clone(rec),
                norm.clone(),
                &self.paths.root,
            );
            self.unix
                .push(UnixServer::start(&tts_socket, speech.handler())?);
        }
        let voiceprint_socket = run.join("iris-voiceprint.sock");
        let gate = setup.voiceprint.as_ref().filter(|v| !v.absent);
        if let Some(script) = gate {
            let scorer = Voiceprint::new(script.clone(), Arc::clone(rec));
            self.unix
                .push(UnixServer::start(&voiceprint_socket, scorer.handler())?);
        }
        let shim_socket = run.join("shim.sock");
        let shims = ShimServer::new(ShimConfig {
            scripts: setup.commands.clone(),
            tripwire: setup.tripwire,
            speech: map,
            recorder: Arc::clone(rec),
            norm: norm.clone(),
            root: self.paths.root.clone(),
            spool: self.paths.spool.clone(),
        });
        self.unix.push(shims.listen(&shim_socket)?);
        write_wrappers(&self.paths.bin, exe, &shim_socket)?;
        if let Some(phone) = &setup.phone {
            let tokens = self.paths.home.join(".config/iris/phone-tokens");
            phone.install(&tokens, &self.paths.bin, &self.paths.root)?;
            self.phone_port = crate::phone::free_port()?;
        }
        let plan = EnvPlan {
            phone_port: self.phone_port,
            gateway_port: gateway.port(),
            fast_port: fast.port(),
            fast_on: setup.fast.is_some(),
            gate_on: setup.voiceprint.is_some(),
        };
        self.env = build_env(&self.paths, &plan, &setup.env);
        self.http.push(gateway);
        self.http.push(fast);
        self.watcher = Some(Watcher::start(
            &self.paths.spool,
            &setup.watch,
            Arc::clone(rec),
            norm.clone(),
        ));
        Ok(())
    }

    /// The environment the relay runs with: this and nothing else.
    pub fn env(&self) -> &[(String, String)] {
        &self.env
    }

    /// The sandbox root.
    pub fn root(&self) -> &Path {
        self.scratch.path()
    }

    /// Write the spool file `name` for the relay to read and delete, and record it: `created`
    /// (with its content, for the files that carry one) just before it is written, `removed`
    /// when the relay deletes it. A step never writes the file again before the last write was
    /// seen gone.
    pub fn write_control_file(&self, inputs: &Inputs, name: &str, content: &str) -> Result<()> {
        if let Some(watcher) = &self.watcher {
            watcher.wait_drained(name);
        }
        self.recorder.push(
            &format!("ctl:{name}"),
            crate::watch::created_event(name, content, &self.norm),
        );
        inputs.write_file(name, content, false)?;
        if let Some(watcher) = &self.watcher {
            watcher.owe(name);
        }
        Ok(())
    }

    /// Stop the watcher (after one last look) and the fakes.
    pub fn finish(&mut self) {
        if let Some(mut watcher) = self.watcher.take() {
            watcher.stop();
        }
        for server in &mut self.http {
            server.stop();
        }
        for server in &mut self.unix {
            server.stop();
        }
    }
}

impl Drop for Sandbox {
    fn drop(&mut self) {
        self.finish();
    }
}

/// Which of the sandbox's fakes the relay is pointed at.
struct EnvPlan {
    phone_port: u16,
    gateway_port: u16,
    fast_port: u16,
    fast_on: bool,
    gate_on: bool,
}

/// The relay's environment. Every variable the relay reads is here, set to the value it would
/// default to or to one inside the sandbox; `overrides` (a scenario's `env`) win.
fn build_env(p: &Paths, plan: &EnvPlan, overrides: &[(String, String)]) -> Vec<(String, String)> {
    let mut env: Vec<(String, String)> = places_env(p, plan.gateway_port)
        .into_iter()
        .chain(settings_env(p, plan))
        .map(|(k, v)| (k.to_string(), v))
        .collect();
    for (key, value) in overrides {
        match env.iter_mut().find(|(k, _)| k == key) {
            Some(slot) => slot.1.clone_from(value),
            None => env.push((key.clone(), value.clone())),
        }
    }
    env
}

/// The variables that say where things are: the home and XDG directories, `PATH`, the data,
/// the commands and the sockets, all inside the sandbox, and the gateway's address.
fn places_env(p: &Paths, gateway_port: u16) -> Vec<(&'static str, String)> {
    let path = |q: &Path| q.to_string_lossy().into_owned();
    let bin = |name: &str| path(&p.bin.join(name));
    vec![
        ("HOME", path(&p.home)),
        ("XDG_RUNTIME_DIR", path(&p.run)),
        ("XDG_CONFIG_HOME", path(&p.home.join(".config"))),
        (
            "IRIS_SITE_WORK_TERMS",
            path(&p.home.join(".config/iris/work-terms")),
        ),
        ("XDG_DATA_HOME", path(&p.home.join(".local/share"))),
        ("XDG_CACHE_HOME", path(&p.home.join(".cache"))),
        ("XDG_STATE_HOME", path(&p.home.join(".local/state"))),
        ("TMPDIR", path(&p.tmp)),
        ("PATH", path(&p.bin)),
        ("TZ", "UTC".to_string()),
        ("LANG", "C.UTF-8".to_string()),
        ("LC_ALL", "C.UTF-8".to_string()),
        (
            "DBUS_SESSION_BUS_ADDRESS",
            format!("unix:path={}", path(&p.run.join("no-bus"))),
        ),
        ("DISPLAY", String::new()),
        ("IRIS_DATA_DIR", path(&p.data)),
        ("IRIS_BG_DIR", path(&p.bg)),
        ("HERMES_HOME", path(&p.hermes)),
        // the default backend; HERMES_API and HERMES_ENV_FILE below decide where it is reached
        ("IRIS_AGENT", "hermes".to_string()),
        ("HERMES_ENV_FILE", path(&p.hermes.join(".env"))),
        ("HERMES_API", format!("http://127.0.0.1:{gateway_port}")),
        ("HERMES_PYTHON", path(&p.hermes.join("no-python"))),
        ("IRIS_SPOTIFY_SEARCH", path(&p.hermes.join("no-search.py"))),
        ("IRIS_MATRIX_SEND", bin("iris-matrix-send")),
        ("IRIS_TTS_BIN", bin("iris-tts")),
        ("IRIS_TTS_MODEL", path(&p.root.join("models/tts"))),
        ("IRIS_TTS_SOCKET", path(&p.run.join("iris-tts.sock"))),
        ("IRIS_SINK", "sandbox-sink".to_string()),
        ("SOLOIST_BIN", bin("soloist")),
        (
            "SOLOIST_DEVICE_ID_FILE",
            path(&p.home.join(".local/share/soloist/.device_id")),
        ),
        ("IRIS_LAMP_BIN", bin("iris-lamp")),
        ("IRIS_LAMP_STATE", path(&p.data.join("lamp-state.json"))),
        // the conversation export for iris-judge, next to IRIS_JUDGE_DIR and outside the
        // recorded data directory
        ("IRIS_DIALOG_FILE", path(&p.root.join("judge/dialog.json"))),
        // The repairs store and the corpus pause file the relay reads: both inside the sandbox, the
        // store beside the data directory so the recordings of its listing do not hold it.
        ("IRIS_REPAIR_LOG_DIR", path(&p.root.join("repairs"))),
        ("CORPUS_PAUSE_FILE", path(&p.data.join("corpus-paused"))),
        ("IRIS_REPAIR_LOG_MAX_GB", "5".to_string()),
        (
            "IRIS_DAYLIST_URI",
            "spotify:playlist:37i9dQZF1EP6YuccBxUcC1".to_string(),
        ),
    ]
}

/// The relay's settings, each at the value it would default to (or "off" where the default is
/// a service of the real system), and the fast tier's and the voiceprint scorer's addresses.
fn settings_env(p: &Paths, plan: &EnvPlan) -> Vec<(&'static str, String)> {
    let path = |q: &Path| q.to_string_lossy().into_owned();
    let bin = |name: &str| path(&p.bin.join(name));
    let EnvPlan {
        fast_port,
        fast_on,
        gate_on,
        ..
    } = *plan;
    vec![
        ("IRIS_FAST", (if fast_on { "1" } else { "0" }).to_string()),
        (
            "IRIS_FAST_URL",
            format!("http://127.0.0.1:{fast_port}/v1/chat/completions"),
        ),
        ("IRIS_FAST_MODEL", "qwen3.8-27b".to_string()),
        // Only read for a Claude model; inside the sandbox and absent, so no run can use a real key.
        ("IRIS_FAST_KEY_FILE", path(&p.root.join("anthropic.key"))),
        // a Claude model is asked at the same fake, in the shape of its own API
        (
            "IRIS_FAST_CLAUDE_URL",
            format!("http://127.0.0.1:{fast_port}{MESSAGES_PATH}"),
        ),
        ("IRIS_ROUTE", "1".to_string()),
        // iris-brain stays off (the default), and where it would be loaded from is inside the sandbox
        ("IRIS_BRAIN", "0".to_string()),
        ("IRIS_BRAIN_DIR", path(&p.root.join("iris-brain"))),
        ("IRIS_REPAIR_CONTEXT", "1".to_string()),
        // Off: the vocabulary's player commands would be recorded as Soloist calls in every
        // fast-tier scenario, and the sandbox's player is a shim.
        ("IRIS_REPAIR_MUSIC", "0".to_string()),
        ("IRIS_LOOKUP_MODEL", "claude-haiku-5-5".to_string()),
        ("IRIS_LOOKUP_PROVIDER", "anthropic".to_string()),
        ("FAST_KEEPALIVE_S", "0".to_string()),
        ("IRIS_WEATHER_LATLON", String::new()),
        ("IRIS_PLACE", "the sandbox".to_string()),
        ("IRIS_WARM_SESSION", "0".to_string()),
        ("IRIS_WARM_MAX_TURNS", "12".to_string()),
        ("IRIS_WARM_MAX_CHARS", "40000".to_string()),
        ("IRIS_WAIT_CLIPS", "0".to_string()),
        ("IRIS_PARALLEL_HERMES", "1".to_string()),
        ("IRIS_BRIDGE_LINE", "0".to_string()),
        // The music line would run extra `soloist ctl` calls the scripted shim does not expect.
        ("IRIS_MUSIC_LINE", "0".to_string()),
        ("IRIS_BRIDGE_AFTER_S", "1".to_string()),
        ("IRIS_STOP_HOLD", "1".to_string()),
        ("IRIS_HOLD_RESUME_S", "20".to_string()),
        ("IRIS_BARGE_SETTLE_S", "1.5".to_string()),
        ("IRIS_VOICE_REASONING", "low".to_string()),
        ("IRIS_MEMORY_URL", String::new()),
        ("IRIS_MEMORY_MIN_SCORE", "0.75".to_string()),
        ("IRIS_MEMORY_AGENTS", "hermes".to_string()),
        ("IRIS_CONTEXT_S", "120".to_string()),
        ("IRIS_MUSIC_CONTEXT_S", "900".to_string()),
        ("IRIS_PLAYLIST_CACHE_S", "600".to_string()),
        ("IRIS_BUSY_WAKE_MIN", "2".to_string()),
        ("IRIS_FOLLOW_CHAIN", "2".to_string()),
        ("IRIS_QUESTION_CHAIN", "4".to_string()),
        ("IRIS_CALL_MAX_MIN", "30".to_string()),
        (
            "IRIS_VOICEPRINT_SOCKET",
            if gate_on {
                path(&p.run.join("iris-voiceprint.sock"))
            } else {
                "off".to_string()
            },
        ),
        ("IRIS_VOICEPRINT_MIN", "0.12".to_string()),
        ("IRIS_VOICEPRINT_NAME", "1".to_string()),
        ("IRIS_VOICEPRINT_BUSY", "3".to_string()),
        ("IRIS_VOICEPRINT_HOLD_S", "600".to_string()),
        ("IRIS_OWNER_ONLY", "0".to_string()),
        // no room directory: no room note, so a recording's text never depends on the host
        ("IRIS_ROOM_DIR", String::new()),
        ("IRIS_ROOM_CONTEXT_S", "180".to_string()),
        ("IRIS_ROOM_CONTEXT_MAX", "12".to_string()),
        ("IRIS_JUDGE_DIR", path(&p.root.join("judge"))),
        ("IRIS_PHONE_PORT", plan.phone_port.to_string()),
        (
            "IRIS_PHONE_TOKENS",
            path(&p.home.join(".config/iris/phone-tokens")),
        ),
        ("IRIS_PHONE_RUN_S", "120".to_string()),
        ("IRIS_PHONE_IDLE_S", "600".to_string()),
        ("IRIS_LISTEN_BIN", bin("iris-listen")),
        ("IRIS_PHONE_PARAKEET", String::new()),
        ("IRIS_LISTEN_UNIT", path(&p.data.join(crate::phone::UNIT))),
    ]
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn exe() -> PathBuf {
        PathBuf::from("/bin/true")
    }

    /// The value the sandbox gives the relay for `key`.
    fn env_of(sandbox: &Sandbox, key: &str) -> Option<String> {
        let found = sandbox.env().iter().find(|(name, _)| name == key);
        found.map(|(_, value)| value.clone())
    }

    #[test]
    fn a_sandbox_has_its_directories_and_is_removed_when_dropped() {
        let sandbox = Sandbox::new(&Setup::default(), &exe()).unwrap();
        let root = sandbox.root().to_path_buf();
        assert!(root.join("data/voice-spool").is_dir());
        assert!(root.join("data/voice-notes-room").is_file());
        assert!(root.join("bin/pw-play").is_file());
        drop(sandbox);
        assert!(!root.exists());
    }

    #[test]
    fn the_environment_points_only_into_the_sandbox_and_local_ports() {
        let sandbox = Sandbox::new(&Setup::default(), &exe()).unwrap();
        let root = sandbox.root().to_string_lossy().into_owned();
        for (key, value) in sandbox.env() {
            let outside_path = value.starts_with('/') && !value.starts_with(&root);
            assert!(!outside_path, "{key}={value} points outside the sandbox");
            if value.starts_with("http") {
                assert!(value.starts_with("http://127.0.0.1:"), "{key}={value}");
            }
        }
        let get = |k: &str| env_of(&sandbox, k);
        assert_eq!(get("IRIS_PHONE_PORT").as_deref(), Some("0"));
        assert_eq!(get("IRIS_FAST").as_deref(), Some("0"));
        assert_eq!(get("IRIS_VOICEPRINT_SOCKET").as_deref(), Some("off"));
        assert_eq!(get("PATH").as_deref(), Some(&*format!("{root}/bin")));
    }

    #[test]
    fn a_scenario_can_override_a_variable_and_turn_the_fast_tier_on() {
        let o = json!({"env": {"IRIS_WAIT_CLIPS": "1"}, "fast": {"replies": []}});
        let setup = Setup::parse(o.as_object().unwrap()).unwrap();
        let sandbox = Sandbox::new(&setup, &exe()).unwrap();
        let get = |k: &str| env_of(&sandbox, k);
        assert_eq!(get("IRIS_WAIT_CLIPS").as_deref(), Some("1"));
        assert_eq!(get("IRIS_FAST").as_deref(), Some("1"));
    }

    #[test]
    fn seed_files_are_written_under_the_data_directory() {
        let o = json!({"files": {"work-room": "!w:test\n", "working/on-it.wav": {"wav": true}, "context/t.json": {"json": {"a": 1}}}});
        let setup = Setup::parse(o.as_object().unwrap()).unwrap();
        let sandbox = Sandbox::new(&setup, &exe()).unwrap();
        let data = &sandbox.paths.data;
        assert_eq!(
            std::fs::read_to_string(data.join("work-room")).unwrap(),
            "!w:test\n"
        );
        assert!(std::fs::read(data.join("working/on-it.wav"))
            .unwrap()
            .starts_with(b"RIFF"));
        assert_eq!(
            std::fs::read_to_string(data.join("context/t.json")).unwrap(),
            "{\"a\":1}\n"
        );
    }
}
