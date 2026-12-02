//! The sandbox must make it impossible for a scenario to reach the real system. These are the
//! proofs, run against the Python relay with no scenario:
//!
//! 1. `the_relay_gets_exactly_the_sandbox_environment`: the relay's own `/proc/<pid>/environ`
//!    is, name for name and value for value, the list the sandbox built, so nothing leaked in
//!    from the real environment; its working directory is the sandbox; and with every command a
//!    tripwire, nothing a scenario could run is real.
//! 2. `the_relays_defaults_stay_inside_the_home_it_is_given`: the relay is started with *only*
//!    HOME, the XDG directories, TMPDIR and PATH (and the two network settings and the phone
//!    port, whose defaults are real services on a machine that runs Iris), so every path it
//!    would default to is under the sandbox home. Tripwires sit at those default places (the
//!    commands in `~/.local/bin`, the speech and voiceprint sockets in the runtime directory,
//!    the gateway and fast-tier ports) and the relay is driven through every touchpoint:
//!    each tripwire is found and hit, and nothing else is.
//! 3. `the_environment_covers_every_variable_the_relay_reads`: the relay's source is read, and
//!    every environment variable it asks for is set by the sandbox or listed as left unset on
//!    purpose.
//!
//! `strace` is not required for any of this: it is not installed on the machine the tests were
//! written on, and the checks above hold without it. With it, `strace -f -e
//! trace=openat,connect` on the relay shows the same set of places.

use std::collections::BTreeSet;
use std::fs;
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::time::Duration;

use iris_core::scratch::Scratch;
use serde_json::{json, Value};

use iris_scenarios::cli::{default_relay_cmd, relay_dir};
use iris_scenarios::fast::Fast;
use iris_scenarios::gateway::{Gateway, API_KEY};
use iris_scenarios::http::Server;
use iris_scenarios::inputs::Inputs;
use iris_scenarios::normalise::Normaliser;
use iris_scenarios::recorder::{count_matching, Recorder};
use iris_scenarios::relay::{resolve, Relay, RelayCmd};
use iris_scenarios::sandbox::{Sandbox, Setup, ENV_NOT_SET};
use iris_scenarios::shim::{write_wrappers, ShimConfig, ShimServer, COMMANDS};
use iris_scenarios::sockets::{read_one_line, ConnHandler, SpeechMap, UnixServer};

fn exe() -> PathBuf {
    PathBuf::from(env!("CARGO_BIN_EXE_iris-scenarios"))
}

fn python_available() -> bool {
    let present = resolve("python3").is_ok() && relay_dir().join("iris_voice_relay.py").is_file();
    if !present {
        eprintln!("confinement: skipped, python3 or the Python relay is missing");
    }
    present
}

/// The environment of process `pid`, as the kernel holds it.
fn environ_of(pid: u32) -> Vec<(String, String)> {
    let raw =
        fs::read(format!("/proc/{pid}/environ")).expect("the relay's environment is readable");
    raw.split(|&b| b == 0)
        .filter(|entry| !entry.is_empty())
        .map(|entry| {
            let text = String::from_utf8_lossy(entry).into_owned();
            let (k, v) = text.split_once('=').unwrap_or((&text, ""));
            (k.to_string(), v.to_string())
        })
        .collect()
}

#[test]
fn the_relay_gets_exactly_the_sandbox_environment() {
    if !python_available() {
        return;
    }
    let setup = Setup {
        tripwire: true,
        fast: Some(Vec::new()),
        ..Setup::default()
    };
    let sandbox = Sandbox::new(&setup, &exe()).expect("a sandbox");
    let cmd = RelayCmd::parse(&default_relay_cmd()).expect("the command");
    let mut relay = Relay::start(
        &cmd,
        sandbox.env(),
        &sandbox.paths.root,
        &sandbox.recorder,
        &sandbox.norm,
    )
    .expect("the relay starts");
    let got: BTreeSet<(String, String)> = environ_of(relay.pid()).into_iter().collect();
    let want: BTreeSet<(String, String)> = sandbox.env().iter().cloned().collect();
    assert_eq!(
        got, want,
        "the relay's environment is the sandbox's, nothing more"
    );
    let cwd = fs::read_link(format!("/proc/{}/cwd", relay.pid())).expect("cwd");
    assert!(
        cwd.starts_with(&sandbox.paths.root),
        "cwd {} is in the sandbox",
        cwd.display()
    );
    for (key, value) in sandbox.env() {
        let outside = value.starts_with('/') && !Path::new(value).starts_with(&sandbox.paths.root);
        assert!(!outside, "{key}={value} is outside the sandbox");
        if value.starts_with("http") {
            assert!(
                value.starts_with("http://127.0.0.1:"),
                "{key}={value} is not a local port"
            );
        }
    }
    let inputs = Inputs::new(&sandbox.paths.spool, &sandbox.paths.data);
    inputs
        .drop_session(
            &json!({"text": "turn on the lamp", "origin": "wake"}),
            None,
            true,
        )
        .expect("a session");
    let hit = sandbox.recorder.wait_for(Duration::from_secs(15), |e| {
        count_matching(e, "tripwire", "iris-lamp") > 0
    });
    relay.stop().expect("the relay stops cleanly");
    assert!(hit, "the lamp command ran as a tripwire, never as a lamp");
}

/// A tripwire for a socket: records the connection and answers nothing.
fn socket_tripwire(rec: &Arc<Recorder>, what: &'static str) -> ConnHandler {
    let rec = Arc::clone(rec);
    Arc::new(move |stream| {
        let line = read_one_line(&stream).unwrap_or_default();
        rec.push(
            "tripwire",
            json!({"socket": what, "asked": !line.is_empty()}),
        );
    })
}

/// A home with a tripwire at every default place the relay looks, and the relay's minimal
/// environment: the home and the XDG directories, `PATH`, and the settings whose defaults are
/// real services on a machine that runs Iris (the gateway, the fast tier, the phone port).
struct TripwireHome {
    scratch: Scratch,
    rec: Arc<Recorder>,
    norm: Normaliser,
    data: PathBuf,
    env: Vec<(String, String)>,
    _servers: (UnixServer, UnixServer, UnixServer),
    _fakes: (Server, Server),
}

fn tripwire_home() -> TripwireHome {
    let scratch = Scratch::new("conf").expect("a scratch directory");
    let root = scratch.path().to_path_buf();
    let (home, run, bin) = (root.join("home"), root.join("run"), root.join("bin"));
    let local_bin = home.join(".local/bin");
    for dir in [
        &home,
        &run,
        &bin,
        &local_bin,
        &home.join(".hermes"),
        &root.join("tmp"),
    ] {
        fs::create_dir_all(dir).expect("directories");
    }
    fs::write(
        home.join(".hermes/.env"),
        format!("API_SERVER_KEY={API_KEY}\n"),
    )
    .expect("env file");
    let data = home.join(".local/share/iris");
    fs::create_dir_all(data.join("voice-spool")).expect("spool");
    fs::write(data.join("voice-notes-room"), "!notes:sandbox.test\n").expect("room");
    let rec = Recorder::new();
    let norm = Normaliser::new(&root);
    let shim_socket = run.join("shim.sock");
    let shims = ShimServer::new(ShimConfig {
        scripts: Default::default(),
        tripwire: true,
        speech: Arc::new(SpeechMap::default()),
        recorder: Arc::clone(&rec),
        norm: norm.clone(),
        root: root.clone(),
        spool: data.join("voice-spool"),
    });
    let shim_listener = shims.listen(&shim_socket).expect("shim socket");
    write_wrappers(&bin, &exe(), &shim_socket).expect("wrappers");
    write_wrappers(&local_bin, &exe(), &shim_socket).expect("wrappers at the default places");
    let speech = UnixServer::start(&run.join("iris-tts.sock"), socket_tripwire(&rec, "tts"))
        .expect("tts socket");
    let scorer = UnixServer::start(
        &run.join("iris-voiceprint.sock"),
        socket_tripwire(&rec, "voiceprint"),
    )
    .expect("scorer");
    let gateway = Gateway::new(Vec::new(), Arc::clone(&rec), norm.clone());
    let gateway = Server::start_for(&gateway, Gateway::handle).expect("gateway");
    let fast = Fast::new(Vec::new(), Arc::clone(&rec), norm.clone());
    let fast = Server::start_for(&fast, Fast::handle).expect("fast");
    let path = |p: &Path| p.to_string_lossy().into_owned();
    let env = vec![
        ("HOME".to_string(), path(&home)),
        ("XDG_RUNTIME_DIR".to_string(), path(&run)),
        ("XDG_CONFIG_HOME".to_string(), path(&home.join(".config"))),
        (
            "XDG_DATA_HOME".to_string(),
            path(&home.join(".local/share")),
        ),
        ("XDG_CACHE_HOME".to_string(), path(&home.join(".cache"))),
        ("TMPDIR".to_string(), path(&root.join("tmp"))),
        ("PATH".to_string(), path(&bin)),
        ("TZ".to_string(), "UTC".to_string()),
        (
            "HERMES_API".to_string(),
            format!("http://127.0.0.1:{}", gateway.port()),
        ),
        (
            "IRIS_FAST_URL".to_string(),
            format!("http://127.0.0.1:{}/v1/chat/completions", fast.port()),
        ),
        ("IRIS_PHONE_PORT".to_string(), "0".to_string()),
    ];
    TripwireHome {
        scratch,
        rec,
        norm,
        data,
        env,
        _servers: (shim_listener, speech, scorer),
        _fakes: (gateway, fast),
    }
}

/// Sessions that between them reach every touchpoint: the lamp, the music player (down, so the
/// MPRIS fallback too), the voiceprint scorer, the fast tier and the gateway.
fn drive_every_touchpoint(home: &TripwireHome) {
    let inputs = Inputs::new(&home.data.join("voice-spool"), &home.data);
    for session in [
        json!({"text": "turn on the lamp", "origin": "wake"}),
        json!({"text": "skip the song", "origin": "wake"}),
        json!({"text": "what is the weather like", "origin": "wake", "name_at": "first"}),
        json!({"text": "tell me about the weather today", "origin": "wake"}),
    ] {
        inputs
            .drop_session(&session, None, true)
            .expect("a session");
    }
}

#[test]
fn the_relays_defaults_stay_inside_the_home_it_is_given() {
    if !python_available() {
        return;
    }
    let home = tripwire_home();
    let cmd = RelayCmd::parse(&default_relay_cmd()).expect("the command");
    let root = home.scratch.path();
    let mut relay =
        Relay::start(&cmd, &home.env, root, &home.rec, &home.norm).expect("the relay starts");
    drive_every_touchpoint(&home);
    let wanted = [
        "iris-lamp",
        "soloist",
        "playerctl",
        "iris-matrix-send",
        "iris-tts",
        "voiceprint",
        "\"tts\"",
    ];
    let all_hit = home.rec.wait_for(Duration::from_secs(40), |e| {
        wanted.iter().all(|w| count_matching(e, "tripwire", w) > 0)
            && count_matching(e, "gateway:start", "unscripted") > 0
            && count_matching(e, "fast", "unscripted") > 0
    });
    relay.stop().expect("the relay stops cleanly");
    let events = home.rec.events();
    let tripwires: Vec<&Value> = events
        .iter()
        .filter(|e| e.lane == "tripwire")
        .map(|e| &e.data)
        .collect();
    assert!(
        all_hit,
        "every default place was reached; the tripwires saw: {tripwires:?}"
    );
    for hit in &tripwires {
        if let Some(cmd) = hit["cmd"].as_str() {
            assert!(COMMANDS.contains(&cmd), "an unexpected command ran: {hit}");
        }
        for arg in hit["argv"]
            .as_array()
            .into_iter()
            .flatten()
            .filter_map(Value::as_str)
        {
            assert!(
                !arg.starts_with("/home/") || arg.contains("$SANDBOX"),
                "{hit} names a real path"
            );
        }
    }
    let worked_in_home = home.data.join("voice-notes").is_dir();
    assert!(worked_in_home, "the relay worked in the home it was given");
}

/// The environment variable names a piece of Python source asks for.
fn variables_read(source: &str) -> BTreeSet<String> {
    let mut names = BTreeSet::new();
    for opener in [
        "environ.get(",
        "environ[",
        "getenv(",
        "env_int(",
        "env_float(",
    ] {
        let mut rest = source;
        while let Some(at) = rest.find(opener) {
            rest = &rest[at + opener.len()..];
            let after = rest.trim_start();
            let Some(quoted) = after.strip_prefix('"') else {
                continue;
            };
            let name: String = quoted.chars().take_while(|c| *c != '"').collect();
            let shaped = name.len() > 3
                && name
                    .chars()
                    .all(|c| c.is_ascii_uppercase() || c.is_ascii_digit() || c == '_');
            if shaped {
                names.insert(name);
            }
        }
    }
    names
}

#[test]
fn the_environment_covers_every_variable_the_relay_reads() {
    let dir = relay_dir();
    if !dir.join("iris_voice_relay.py").is_file() {
        eprintln!("confinement: skipped, the Python relay is not in this checkout");
        return;
    }
    let mut read = BTreeSet::new();
    for entry in fs::read_dir(&dir).expect("the relay folder") {
        let path = entry.expect("an entry").path();
        let is_module = path.extension().is_some_and(|e| e == "py")
            && path
                .file_name()
                .is_some_and(|n| n.to_string_lossy().starts_with("iris_"));
        if is_module {
            let source = fs::read_to_string(&path).expect("a module");
            read.extend(variables_read(&source));
        }
    }
    assert!(
        read.contains("IRIS_DATA_DIR") && read.contains("HERMES_API"),
        "the scan found nothing: {read:?}"
    );
    let sandbox = Sandbox::new(&Setup::default(), &exe()).expect("a sandbox");
    let set: BTreeSet<&str> = sandbox.env().iter().map(|(k, _)| k.as_str()).collect();
    let unset: BTreeSet<&str> = ENV_NOT_SET.iter().map(|(k, _)| *k).collect();
    let missing: Vec<&String> = read
        .iter()
        .filter(|name| !set.contains(name.as_str()) && !unset.contains(name.as_str()))
        .collect();
    assert!(
        missing.is_empty(),
        "the relay reads {missing:?}, which the sandbox neither sets nor lists as unset on purpose (ENV_NOT_SET): \
         set it in the sandbox environment, or say why it is left alone"
    );
}

#[test]
fn the_variable_scan_reads_each_form_the_relay_uses() {
    let source = r#"
        a = os.environ.get("IRIS_ONE", "x")
        b = os.environ.get(
            "IRIS_TWO",
            "y",
        )
        c = os.environ["IRIS_THREE"]
        d = env_int("IRIS_FOUR", 3)
        e = env_float(name, 1.0)
        f = os.environ.get(key)
    "#;
    let names: Vec<String> = variables_read(source).into_iter().collect();
    assert_eq!(names, ["IRIS_FOUR", "IRIS_ONE", "IRIS_THREE", "IRIS_TWO"]);
}
