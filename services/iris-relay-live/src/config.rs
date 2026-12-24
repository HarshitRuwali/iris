//! Every setting, read once from the environment at start: the same variables, defaults and
//! readings as the Python relay's (a value that is no number gets the default; empty and unset
//! differ where they differ there). The table of the variables is in
//! `docs/voice/config/iris-voice-relay.md`.

use std::ffi::OsStr;
use std::path::{Path, PathBuf};

use iris_core::envfile::{EnvFile, Secret};
use iris_core::paths::{self, Env, PathError};
use iris_core::text::{python_int, trim};

/// The files under the data directory.
#[derive(Clone, Debug)]
pub struct Files {
    pub data: PathBuf,
    pub spool: PathBuf,
    pub notes: PathBuf,
    pub arm: PathBuf,
    pub speaking: PathBuf,
    pub barge: PathBuf,
    pub follow: PathBuf,
    pub duck: PathBuf,
    pub pending: PathBuf,
    pub mic_silent: PathBuf,
    pub call: PathBuf,
    pub call_wake: PathBuf,
    pub notes_room: PathBuf,
    pub work_room: PathBuf,
    pub work_terms: PathBuf,
    pub work_runs: PathBuf,
}

impl Files {
    /// The files of the data directory `data`.
    pub fn under(data: PathBuf) -> Files {
        let spool = data.join("voice-spool");
        Files {
            notes: data.join("voice-notes"),
            arm: spool.join(".arm"),
            speaking: spool.join(".speaking"),
            barge: spool.join(".barge"),
            follow: spool.join(".follow"),
            duck: spool.join(".duck"),
            pending: spool.join(".pending"),
            mic_silent: spool.join(".mic-silent"),
            call: spool.join(".call"),
            call_wake: spool.join(".call-wake"),
            notes_room: data.join("voice-notes-room"),
            work_room: data.join("work-room"),
            work_terms: data.join("context").join("work-terms.json"),
            work_runs: data.join("work-runs"),
            spool,
            data,
        }
    }
}

/// Who the relay answers (`IRIS_OWNER_ONLY`).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum OwnerOnly {
    Always,
    Never,
    /// Only while presence says he is away.
    WhenAway,
}

/// The settings of the voiceprint gate.
#[derive(Clone, Debug)]
pub struct Voiceprint {
    /// The scorer's socket, `None` when the gate is off.
    pub socket: Option<PathBuf>,
    pub min: f64,
    pub name_rule: bool,
    pub busy: u64,
    pub hold_s: f64,
    pub owner_only: OwnerOnly,
}

/// The settings of the fast tier.
#[derive(Clone, Debug)]
pub struct Fast {
    /// The endpoint, `""` when the tier is off.
    pub url: String,
    pub model: String,
    /// The model is a Claude model, asked at the Messages API with the key in `key_file`.
    pub claude: bool,
    pub key_file: PathBuf,
    /// The prompt asks for the route header.
    pub routed: bool,
    pub keepalive_s: f64,
    pub lookup_model: String,
    pub lookup_provider: String,
    pub repair_context: bool,
    pub repair_music: bool,
    pub latlon: Option<(f64, f64)>,
    /// `IRIS_PLACE` as set, `None` when it is not.
    pub place: Option<String>,
}

/// The settings of the agent gateway and its sessions.
#[derive(Clone, Debug)]
pub struct Agent {
    pub api: String,
    pub key: Secret,
    pub warm: bool,
    pub warm_turns: u64,
    pub warm_chars: u64,
    pub parallel: bool,
    pub reasoning: String,
    pub memory_url: String,
    pub memory_min_score: f64,
    pub memory_agents: Vec<String>,
}

/// The settings of speech and the players.
#[derive(Clone, Debug)]
pub struct Sound {
    pub tts_bin: String,
    pub tts_model: String,
    pub tts_socket: PathBuf,
    pub sink: String,
    pub matrix_send: String,
    pub soloist: String,
    pub lamp: String,
    pub device_id: PathBuf,
    pub daylist: String,
    pub lamp_state: PathBuf,
    pub music_line: bool,
    pub search_python: Option<String>,
    pub search_helper: PathBuf,
    pub hermes_home: PathBuf,
    pub playlist_cache_s: f64,
}

/// The settings of the conversation: windows, limits, waits.
#[derive(Clone, Debug)]
pub struct Talk {
    pub wait_clips: bool,
    pub bridge: bool,
    pub bridge_after_s: f64,
    pub stop_hold: bool,
    pub barge_settle_s: f64,
    pub hold_resume_s: f64,
    pub context_s: f64,
    pub music_context_s: f64,
    pub busy_wake_min: u64,
    pub ask_ttl_s: f64,
    pub yesno_lapse_s: f64,
    pub pending_max_s: f64,
    pub late_speak_s: f64,
    pub call_min: u64,
    /// `IRIS_CALL_MAX_MIN` is set to something that is no length.
    pub call_min_ignored: bool,
    pub follow_chain: u64,
    pub question_chain: u64,
    pub undo_s: f64,
}

/// Where the relay leaves things for other programs, and the room directory it reads.
#[derive(Clone, Debug)]
pub struct Stores {
    pub room_dir: Option<PathBuf>,
    pub room_context_s: f64,
    pub room_context_max: usize,
    pub judge_dir: PathBuf,
    pub dialog_file: PathBuf,
    pub repairs: PathBuf,
    pub repairs_max_bytes: u64,
    pub corpus_pause: PathBuf,
    pub background: PathBuf,
    /// The background-job skill's script.
    pub bg_task: PathBuf,
    pub site_work_terms: PathBuf,
}

/// Where the phone endpoint listens.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum PhonePort {
    Off,
    At(u16),
    /// The setting is no port number.
    Bad,
}

/// The default of `IRIS_PHONE_IDLE_S`.
const PHONE_IDLE_S: f64 = 600.0;

/// The settings of the phone endpoint.
#[derive(Clone, Debug)]
pub struct Phone {
    pub port: PhonePort,
    pub tokens: PathBuf,
    /// How long a request waits for Hermes.
    pub run_wait: std::time::Duration,
    /// The recogniser is unloaded after so long without a recording, `None` for never.
    pub idle: Option<std::time::Duration>,
    pub listen_bin: String,
    /// The recogniser's model directory, `""` for the one the desk listener runs.
    pub model: String,
    /// The listener's unit files, the first that can be read counts.
    pub units: Vec<PathBuf>,
    /// The recogniser's settings the relay's own environment gives, which win over the unit's.
    pub given: Vec<&'static str>,
    pub home: PathBuf,
    /// Where her voice is synthesised.
    pub runtime: PathBuf,
}

/// The settings the recogniser shares with the desk listener.
pub const LISTEN_KEYS: [&str; 3] = ["HOTWORDS_FILE", "BPE_VOCAB", "HOTWORDS_SCORE"];

/// The relay's settings.
#[derive(Clone, Debug)]
pub struct Config {
    pub files: Files,
    pub sound: Sound,
    pub voiceprint: Voiceprint,
    pub fast: Fast,
    pub agent: Agent,
    pub talk: Talk,
    pub stores: Stores,
    pub phone: Phone,
    /// `IRIS_AGENT` names no backend.
    pub unknown_agent: Option<String>,
}

/// Why the relay does not start.
#[derive(Debug, PartialEq, Eq)]
pub enum StartError {
    Paths(PathError),
    /// A file the relay cannot run without is unreadable or lacks what it needs.
    Missing(String),
    /// A setting asks for something only the Python relay does.
    NotPorted(&'static str),
}

impl std::fmt::Display for StartError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            StartError::Paths(e) => write!(f, "{e}"),
            StartError::Missing(what) => f.write_str(what),
            StartError::NotPorted(what) => write!(f, "{what} is only in the Python relay"),
        }
    }
}

impl std::error::Error for StartError {}

impl From<PathError> for StartError {
    fn from(e: PathError) -> StartError {
        StartError::Paths(e)
    }
}

/// Reads variables the way `os.environ.get` is used in the Python relay.
struct Reader<'a>(&'a Env);

impl Reader<'_> {
    /// The value, `default` only when the variable is unset.
    fn text(&self, name: &str, default: &str) -> String {
        let raw = self.0.get_raw(name);
        raw.map_or_else(|| default.to_string(), |v| v.to_string_lossy().into_owned())
    }

    /// On unless set to `0`.
    fn on(&self, name: &str) -> bool {
        self.0.get_raw(name) != Some(OsStr::new("0"))
    }

    /// A number, `default` when unset or no number.
    fn number(&self, name: &str, default: f64) -> f64 {
        let raw = self.0.get_raw(name).and_then(OsStr::to_str);
        raw.and_then(iris_spool::control::python_float)
            .unwrap_or(default)
    }

    /// A number above zero, else `default`.
    fn seconds(&self, name: &str, default: f64) -> f64 {
        let value = self.number(name, default);
        if value > 0.0 {
            value
        } else {
            default
        }
    }

    /// A whole number above zero, else `default`.
    fn count(&self, name: &str, default: u64) -> u64 {
        let raw = self.0.get_raw(name).and_then(OsStr::to_str);
        raw.and_then(python_int)
            .and_then(|v| u64::try_from(v).ok())
            .filter(|v| *v > 0)
            .unwrap_or(default)
    }

    /// The path a variable names, `default` under the home directory when unset or empty.
    fn path(&self, name: &str, default: &str) -> Result<PathBuf, PathError> {
        match self.0.get(name) {
            Some(raw) => paths::expand_home(raw, self.0),
            None => Ok(paths::home_dir(self.0)?.join(default)),
        }
    }

    /// The path a variable names, `None` when it is unset or empty.
    fn given(&self, name: &str) -> Result<Option<PathBuf>, PathError> {
        let raw = self.0.get(name);
        raw.map(|raw| paths::expand_home(raw, self.0)).transpose()
    }

    /// [`Reader::path`] as text, for a command.
    fn command(&self, name: &str, default: &str) -> Result<String, PathError> {
        Ok(self.path(name, default)?.to_string_lossy().into_owned())
    }

    /// The socket a variable names, else `name` in the runtime directory.
    fn socket(&self, var: &str, name: &str) -> Result<PathBuf, PathError> {
        match self.0.get(var) {
            Some(raw) => Ok(PathBuf::from(raw)),
            None => Ok(paths::runtime_dir(self.0)?.join(name)),
        }
    }
}

/// `IRIS_CALL_MAX_MIN`: whole minutes from 1 to 1440 in plain digits, and whether it was set to
/// something else.
fn call_minutes(env: &Reader<'_>) -> (u64, bool) {
    const DEFAULT: u64 = 30;
    let Some(raw) = env.0.get_raw("IRIS_CALL_MAX_MIN").and_then(OsStr::to_str) else {
        return (DEFAULT, false);
    };
    let text = trim(raw);
    let digits = !text.is_empty() && text.bytes().all(|b| b.is_ascii_digit());
    let minutes = text.parse::<u64>().ok().filter(|_| digits);
    match minutes.filter(|m| (1..=1440).contains(m)) {
        Some(minutes) => (minutes, false),
        None => (DEFAULT, true),
    }
}

/// `IRIS_WEATHER_LATLON`, two numbers and a comma.
fn latlon(raw: &str) -> Option<(f64, f64)> {
    let (lat, lon) = raw.split_once(',')?;
    let read = |t: &str| iris_spool::control::python_float(t);
    Some((read(lat)?, read(lon)?))
}

impl Config {
    /// The settings of `env`, and the gateway's key from its env file.
    pub fn from_env(env: &Env) -> Result<Config, StartError> {
        let r = Reader(env);
        if r.text("IRIS_BRAIN", "") == "1" {
            return Err(StartError::NotPorted("iris-brain (IRIS_BRAIN=1)"));
        }
        let files = Files::under(paths::data_dir(env)?);
        let (agent, unknown_agent) = agent(&r)?;
        for url in [&agent.api, &agent.memory_url] {
            if !url.is_empty() && !crate::http::is_plain(url) {
                return Err(StartError::NotPorted(
                    "a gateway or memory service at anything but a plain http address",
                ));
            }
        }
        Ok(Config {
            sound: sound(&r)?,
            voiceprint: voiceprint(&r)?,
            fast: fast(&r)?,
            agent,
            talk: talk(&r),
            stores: stores(&r)?,
            phone: phone(&r)?,
            unknown_agent,
            files,
        })
    }
}

fn agent(r: &Reader<'_>) -> Result<(Agent, Option<String>), StartError> {
    let given = trim(&r.text("IRIS_AGENT", "hermes")).to_lowercase();
    let (api, env_file) = match given.as_str() {
        "claude" => ("http://127.0.0.1:8644", ".config/iris/claude-runs.env"),
        _ => ("http://127.0.0.1:8642", ".hermes/.env"),
    };
    let known = matches!(given.as_str(), "" | "hermes" | "claude");
    let env_file = r.path("HERMES_ENV_FILE", env_file)?;
    let agents: Vec<String> = r
        .text("IRIS_MEMORY_AGENTS", "")
        .split(',')
        .map(|a| trim(a).to_string())
        .filter(|a| !a.is_empty())
        .collect();
    let agent = Agent {
        api: r.text("HERMES_API", api).trim_end_matches('/').to_string(),
        key: api_key(&env_file)?,
        warm: r.on("IRIS_WARM_SESSION"),
        warm_turns: r.count("IRIS_WARM_MAX_TURNS", 12),
        warm_chars: r.count("IRIS_WARM_MAX_CHARS", 40_000),
        parallel: r.on("IRIS_PARALLEL_HERMES"),
        reasoning: trim(&r.text("IRIS_VOICE_REASONING", "low")).to_lowercase(),
        memory_url: trim(&r.text("IRIS_MEMORY_URL", "")).to_string(),
        memory_min_score: r.number("IRIS_MEMORY_MIN_SCORE", 0.75),
        memory_agents: if agents.is_empty() {
            vec!["hermes".to_string()]
        } else {
            agents
        },
    };
    Ok((agent, (!known).then_some(given)))
}

/// `API_SERVER_KEY` from the gateway's env file: the relay does not start without it, as ever.
fn api_key(file: &Path) -> Result<Secret, StartError> {
    let read = EnvFile::read(file).map_err(|e| StartError::Missing(e.to_string()))?;
    read.get("API_SERVER_KEY").cloned().ok_or_else(|| {
        StartError::Missing(format!("API_SERVER_KEY missing from {}", file.display()))
    })
}

/// `IRIS_PHONE_IDLE_S`: 0 keeps the recogniser loaded; no number from zero up is the default.
fn phone_idle(r: &Reader<'_>) -> Option<std::time::Duration> {
    let seconds = r.number("IRIS_PHONE_IDLE_S", PHONE_IDLE_S);
    let seconds = if (0.0..f64::INFINITY).contains(&seconds) {
        seconds
    } else {
        PHONE_IDLE_S
    };
    (seconds > 0.0).then(|| crate::clock::span(seconds))
}

fn phone(r: &Reader<'_>) -> Result<Phone, StartError> {
    let home = paths::home_dir(r.0)?;
    let port = r.text("IRIS_PHONE_PORT", "8651");
    let port = match trim(&port) {
        "" | "0" => PhonePort::Off,
        port => python_int(port)
            .and_then(|n| u16::try_from(n).ok())
            .filter(|n| *n > 0)
            .map_or(PhonePort::Bad, PhonePort::At),
    };
    let installed = home.join(".config/systemd/user/iris-listen.service");
    let named = r.given("IRIS_LISTEN_UNIT")?;
    let given = |name: &&str| r.0.get_raw(name).is_some();
    Ok(Phone {
        port,
        tokens: r.path("IRIS_PHONE_TOKENS", ".config/iris/phone-tokens")?,
        run_wait: crate::clock::span(r.seconds("IRIS_PHONE_RUN_S", 120.0)),
        idle: phone_idle(r),
        listen_bin: r.command("IRIS_LISTEN_BIN", ".local/bin/iris-listen")?,
        model: r.text("IRIS_PHONE_PARAKEET", ""),
        units: named.into_iter().chain([installed]).collect(),
        given: LISTEN_KEYS.into_iter().filter(given).collect(),
        runtime: r
            .given("XDG_RUNTIME_DIR")?
            .filter(|d| d.is_dir())
            .unwrap_or_else(std::env::temp_dir),
        home,
    })
}

fn sound(r: &Reader<'_>) -> Result<Sound, StartError> {
    let home = paths::home_dir(r.0)?;
    let installed = home.join(".local/bin/iris-tts");
    let tts = if installed.exists() {
        installed
    } else {
        home.join("Developer/feasibility/target/release/iris-spike-tts")
    };
    let model = home.join(".local/share/iris/models/kokoro-multi-lang-v1_0");
    let matrix = home.join(".local/bin/iris-matrix-send");
    let beside = |path: &Path| path.to_string_lossy().into_owned();
    Ok(Sound {
        tts_bin: r.text("IRIS_TTS_BIN", &beside(&tts)),
        tts_model: r.text("IRIS_TTS_MODEL", &beside(&model)),
        tts_socket: r.socket("IRIS_TTS_SOCKET", "iris-tts.sock")?,
        sink: trim(&r.text("IRIS_SINK", "")).to_string(),
        matrix_send: r.text("IRIS_MATRIX_SEND", &beside(&matrix)),
        soloist: r.command("SOLOIST_BIN", ".local/bin/soloist")?,
        lamp: r.command("IRIS_LAMP_BIN", ".local/bin/iris-lamp")?,
        device_id: r.path("SOLOIST_DEVICE_ID_FILE", ".local/share/soloist/.device_id")?,
        daylist: trim(&r.text(
            "IRIS_DAYLIST_URI",
            "spotify:playlist:37i9dQZF1EP6YuccBxUcC1",
        ))
        .to_string(),
        lamp_state: r.path("IRIS_LAMP_STATE", ".local/share/iris/lamp-state.json")?,
        music_line: r.on("IRIS_MUSIC_LINE"),
        search_python: Some(r.text("HERMES_PYTHON", "")).filter(|p| !p.is_empty()),
        search_helper: r.path("IRIS_SPOTIFY_SEARCH", ".local/bin/iris_spotify_search.py")?,
        hermes_home: paths::hermes_home(r.0)?,
        playlist_cache_s: r.seconds("IRIS_PLAYLIST_CACHE_S", 600.0),
    })
}

fn voiceprint(r: &Reader<'_>) -> Result<Voiceprint, StartError> {
    let socket = r.socket("IRIS_VOICEPRINT_SOCKET", "iris-voiceprint.sock")?;
    Ok(Voiceprint {
        socket: (socket != Path::new("off")).then_some(socket),
        min: r.number("IRIS_VOICEPRINT_MIN", 0.12),
        name_rule: r.on("IRIS_VOICEPRINT_NAME"),
        busy: r.count("IRIS_VOICEPRINT_BUSY", 3),
        hold_s: r.count("IRIS_VOICEPRINT_HOLD_S", 600) as f64,
        owner_only: match r.text("IRIS_OWNER_ONLY", "away").as_str() {
            "1" => OwnerOnly::Always,
            "0" => OwnerOnly::Never,
            _ => OwnerOnly::WhenAway,
        },
    })
}

/// Where a Claude model is asked, whatever `IRIS_FAST_URL` says. `IRIS_FAST_CLAUDE_URL` names a
/// stand-in for a test.
const CLAUDE_URL: &str = "https://api.anthropic.com/v1/messages";

fn fast(r: &Reader<'_>) -> Result<Fast, StartError> {
    let url = r.text("IRIS_FAST_URL", "http://127.0.0.1:8099/v1/chat/completions");
    let place = r.0.get_raw("IRIS_PLACE");
    let model = r.text("IRIS_FAST_MODEL", "qwen3.8-27b");
    let claude = model.starts_with("claude-");
    let url = match (r.on("IRIS_FAST") && !url.is_empty(), claude) {
        (false, _) => String::new(),
        (true, true) => match r.text("IRIS_FAST_CLAUDE_URL", "") {
            url if url.is_empty() => CLAUDE_URL.to_string(),
            url => url,
        },
        (true, false) => url,
    };
    // there is nothing to keep loaded for a hosted model, and every request is paid for
    let keepalive_s = if claude {
        0.0
    } else {
        r.number("FAST_KEEPALIVE_S", 240.0).max(0.0)
    };
    Ok(Fast {
        url,
        model,
        claude,
        key_file: r.path("IRIS_FAST_KEY_FILE", ".config/iris/anthropic.key")?,
        routed: r.on("IRIS_ROUTE"),
        keepalive_s,
        lookup_model: trim(&r.text("IRIS_LOOKUP_MODEL", "claude-haiku-5-5")).to_string(),
        lookup_provider: trim(&r.text("IRIS_LOOKUP_PROVIDER", "anthropic")).to_string(),
        repair_context: r.on("IRIS_REPAIR_CONTEXT"),
        repair_music: r.on("IRIS_REPAIR_MUSIC"),
        latlon: latlon(&r.text("IRIS_WEATHER_LATLON", "")),
        place: place.map(|p| p.to_string_lossy().into_owned()),
    })
}

fn talk(r: &Reader<'_>) -> Talk {
    let (call_min, call_min_ignored) = call_minutes(r);
    Talk {
        wait_clips: r.text("IRIS_WAIT_CLIPS", "") == "1",
        bridge: r.on("IRIS_BRIDGE_LINE"),
        bridge_after_s: r.seconds("IRIS_BRIDGE_AFTER_S", 1.0),
        stop_hold: r.on("IRIS_STOP_HOLD"),
        barge_settle_s: r.seconds("IRIS_BARGE_SETTLE_S", 1.5),
        hold_resume_s: r.seconds("IRIS_HOLD_RESUME_S", 20.0),
        context_s: r.count("IRIS_CONTEXT_S", 120) as f64,
        music_context_s: r.count("IRIS_MUSIC_CONTEXT_S", 900) as f64,
        busy_wake_min: r.count("IRIS_BUSY_WAKE_MIN", 2),
        ask_ttl_s: r.seconds("IRIS_ASK_TTL_S", 12.0),
        yesno_lapse_s: r.seconds("IRIS_YESNO_LAPSE_S", 120.0),
        pending_max_s: r.seconds("IRIS_PENDING_MAX_S", 120.0),
        late_speak_s: r.seconds("IRIS_LATE_SPEAK_S", 120.0),
        call_min,
        call_min_ignored,
        follow_chain: r.count("IRIS_FOLLOW_CHAIN", 2),
        question_chain: r.count("IRIS_QUESTION_CHAIN", 4),
        undo_s: r.seconds("IRIS_UNDO_S", 8.0),
    }
}

fn stores(r: &Reader<'_>) -> Result<Stores, StartError> {
    let judge_dir = r.path("IRIS_JUDGE_DIR", ".local/share/iris/judge")?;
    let dialog_file = r.given("IRIS_DIALOG_FILE")?;
    let site_work_terms = match r.given("IRIS_SITE_WORK_TERMS")? {
        Some(file) => file,
        None => r
            .path("XDG_CONFIG_HOME", ".config")?
            .join("iris/work-terms"),
    };
    Ok(Stores {
        room_dir: r.given("IRIS_ROOM_DIR")?,
        room_context_s: r.seconds("IRIS_ROOM_CONTEXT_S", 180.0),
        room_context_max: usize::try_from(r.count("IRIS_ROOM_CONTEXT_MAX", 12)).unwrap_or(12),
        dialog_file: dialog_file.unwrap_or_else(|| judge_dir.join("dialog.json")),
        judge_dir,
        repairs: r.path("IRIS_REPAIR_LOG_DIR", ".local/share/iris/corpus/repairs")?,
        repairs_max_bytes: (r.seconds("IRIS_REPAIR_LOG_MAX_GB", 5.0) * 1e9) as u64,
        corpus_pause: r.path("CORPUS_PAUSE_FILE", ".config/iris/corpus-paused")?,
        background: r.path("IRIS_BG_DIR", ".hermes/background")?,
        bg_task: paths::home_dir(r.0)?.join(".hermes/skills/iris-background/bg_task.py"),
        site_work_terms,
    })
}

#[cfg(test)]
pub mod tests {
    use super::*;
    use iris_core::scratch::Scratch;

    /// The settings of a sandboxed home in `dir` with `pairs` set over the defaults.
    pub fn config(dir: &Scratch, pairs: &[(&str, &str)]) -> Config {
        try_config(dir, pairs).expect("config")
    }

    fn try_config(dir: &Scratch, pairs: &[(&str, &str)]) -> Result<Config, StartError> {
        let home = dir.path().to_string_lossy().into_owned();
        let key = dir.join(".env");
        std::fs::write(&key, "API_SERVER_KEY=k\n").expect("key file");
        let mut all = vec![
            ("HOME".to_string(), home.clone()),
            ("XDG_RUNTIME_DIR".to_string(), format!("{home}/run")),
            ("HERMES_ENV_FILE".to_string(), format!("{home}/.env")),
            ("HERMES_API".to_string(), "http://127.0.0.1:9".to_string()),
        ];
        all.extend(pairs.iter().map(|(k, v)| (k.to_string(), v.to_string())));
        Config::from_env(&Env::from_pairs(all, Some(1000)))
    }

    #[test]
    fn unset_empty_and_impossible_values_read_as_they_do_in_python() {
        let dir = Scratch::new("config").expect("scratch");
        let c = config(&dir, &[]);
        assert_eq!(c.fast.lookup_model, "claude-haiku-5-5");
        assert_eq!(c.fast.keepalive_s, 240.0);
        assert!(c.agent.warm && c.agent.parallel && c.talk.bridge && c.talk.stop_hold);
        assert_eq!(c.voiceprint.owner_only, OwnerOnly::WhenAway);
        assert_eq!(
            c.voiceprint.socket,
            Some(dir.join("run/iris-voiceprint.sock"))
        );
        let c = config(
            &dir,
            &[
                ("IRIS_LOOKUP_MODEL", ""),
                ("IRIS_FAST", "0"),
                ("FAST_KEEPALIVE_S", "-3"),
                ("IRIS_VOICEPRINT_SOCKET", "off"),
                ("IRIS_ASK_TTL_S", "nope"),
                ("IRIS_CALL_MAX_MIN", "045"),
                ("IRIS_FOLLOW_CHAIN", "0"),
                ("IRIS_WEATHER_LATLON", "1.5, -2"),
            ],
        );
        assert_eq!(
            (c.fast.lookup_model.as_str(), c.fast.url.as_str()),
            ("", "")
        );
        assert_eq!(c.fast.keepalive_s, 0.0);
        assert_eq!(c.voiceprint.socket, None);
        assert_eq!(c.talk.ask_ttl_s, 12.0);
        assert_eq!((c.talk.call_min, c.talk.call_min_ignored), (45, false));
        assert_eq!(c.talk.follow_chain, 2);
        assert_eq!(c.fast.latlon, Some((1.5, -2.0)));
        for (raw, want) in [
            ("", Some(600)),
            ("90", Some(90)),
            ("0", None),
            ("-5", Some(600)),
            ("nan", Some(600)),
            ("inf", Some(600)),
            ("soon", Some(600)),
        ] {
            let c = config(&dir, &[("IRIS_PHONE_IDLE_S", raw)]);
            let want = want.map(std::time::Duration::from_secs);
            assert_eq!(c.phone.idle, want, "{raw:?}");
        }
        assert!(config(&dir, &[]).phone.idle.is_some());
        let claude = ("IRIS_FAST_MODEL", "claude-haiku-5-5");
        let c = config(&dir, &[claude, ("IRIS_FAST_URL", "http://x/")]);
        assert_eq!((c.fast.url.as_str(), c.fast.keepalive_s), (CLAUDE_URL, 0.0));
        assert_eq!(config(&dir, &[claude, ("IRIS_FAST", "0")]).fast.url, "");
        assert_eq!(config(&dir, &[claude, ("IRIS_FAST_URL", "")]).fast.url, "");
        let c = config(&dir, &[("IRIS_CALL_MAX_MIN", "2000")]);
        assert_eq!((c.talk.call_min, c.talk.call_min_ignored), (30, true));
    }

    #[test]
    fn it_does_not_start_without_a_key_or_with_a_part_that_is_not_ported() {
        let dir = Scratch::new("config-no").expect("scratch");
        let brain = try_config(&dir, &[("IRIS_BRAIN", "1")]).unwrap_err();
        assert!(
            brain.to_string().contains("only in the Python relay"),
            "{brain}"
        );
        let gone = dir.join("none").to_string_lossy().into_owned();
        assert!(try_config(&dir, &[("HERMES_ENV_FILE", &gone)]).is_err());
        assert!(try_config(&dir, &[("HERMES_API", "https://x")]).is_err());
    }
}
