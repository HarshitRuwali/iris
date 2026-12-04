//! The shadow must never act and never touch what the live relay uses. These tests run the real
//! binary and read the real sources; each is built so that it can be seen to fail (the tripwires
//! are fired once by the test itself, the read-only barrier is tried, the scans are given a
//! forbidden call to find).
//!
//! - **Read-only.** A temporary data directory holds a spool with a waiting session and every
//!   control file, `voice-notes/` with sessions and a quarantined file, the lamp state and learned
//!   aliases. Every directory is made read-only and every file too, the shadow runs over it, and a
//!   recursive listing with sizes, modes, change times, modification times and content hashes is
//!   identical before and after, with nothing created.
//! - **Tripwires.** Executables named `pw-play`, `soloist`, `playerctl`, `iris-lamp`,
//!   `iris-matrix-send` and `hermes` are first on `PATH`, and sockets stand where the speech
//!   server, the voiceprint scorer and the Matrix outbox would be. None is run or connected to.
//! - **No network code.** The dependency closure of the crate in `Cargo.lock` is checked against an
//!   allowlist, and the sources are scanned for sockets, processes and anything that writes a file
//!   outside the state module.
//! - **No acting mode.** The binary without `--shadow` or a subcommand prints usage and exits 2.

use iris_core::probe::repo_root;
use iris_relay::line::ShadowLine;
use std::collections::{BTreeMap, BTreeSet};
use std::os::unix::fs::{MetadataExt, PermissionsExt};
use std::os::unix::net::{UnixListener, UnixStream};
use std::path::{Path, PathBuf};
use std::process::{Command, Output};

const BINARY: &str = env!("CARGO_BIN_EXE_iris-relay");

fn root() -> PathBuf {
    repo_root(env!("CARGO_MANIFEST_DIR"))
}

/// FNV-1a over `bytes`: enough to tell two files apart.
fn fnv(bytes: &[u8]) -> u64 {
    bytes.iter().fold(0xcbf2_9ce4_8422_2325, |hash, byte| {
        (hash ^ u64::from(*byte)).wrapping_mul(0x0100_0000_01b3)
    })
}

/// Every path under `dir`, with what a change to it would alter: kind, size, mode, owner, the
/// modification and change times to the nanosecond, link count and a hash of the content. A
/// directory's modification time moves when an entry is made or removed in it.
fn snapshot(dir: &Path) -> BTreeMap<String, String> {
    let mut found = BTreeMap::new();
    let mut stack = vec![dir.to_path_buf()];
    while let Some(path) = stack.pop() {
        let meta = std::fs::symlink_metadata(&path).expect("stat");
        let name = path
            .strip_prefix(dir)
            .unwrap_or(&path)
            .display()
            .to_string();
        let kind = if meta.is_dir() { "dir" } else { "file" };
        let hash = if meta.is_file() {
            fnv(&std::fs::read(&path).expect("read"))
        } else {
            0
        };
        found.insert(
            name,
            format!(
                "{kind} size={} mode={:o} uid={} mtime={}.{} ctime={}.{} nlink={} hash={hash:x}",
                meta.len(),
                meta.mode(),
                meta.uid(),
                meta.mtime(),
                meta.mtime_nsec(),
                meta.ctime(),
                meta.ctime_nsec(),
                meta.nlink()
            ),
        );
        if meta.is_dir() {
            for entry in std::fs::read_dir(&path).expect("list") {
                stack.push(entry.expect("entry").path());
            }
        }
    }
    found
}

/// Set the mode of every directory and file under `dir`, children before parents.
fn set_modes(dir: &Path, dir_mode: u32, file_mode: u32) {
    let mut all = Vec::new();
    let mut stack = vec![dir.to_path_buf()];
    while let Some(path) = stack.pop() {
        if path.is_dir() {
            // a directory that is not readable cannot be listed: open it up first
            let _ = std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o755));
            for entry in std::fs::read_dir(&path).expect("list") {
                stack.push(entry.expect("entry").path());
            }
        }
        all.push(path);
    }
    for path in all.iter().rev() {
        let mode = if path.is_dir() { dir_mode } else { file_mode };
        std::fs::set_permissions(path, std::fs::Permissions::from_mode(mode)).expect("chmod");
    }
}

/// Opens every directory and file again when dropped, so a failed assertion does not leave a
/// scratch directory that cannot be removed.
struct Unlock<'a>(&'a Path);

impl Drop for Unlock<'_> {
    fn drop(&mut self) {
        set_modes(self.0, 0o755, 0o644);
    }
}

/// A temporary directory, removed with everything in it when dropped.
fn scratch(tag: &str) -> iris_core::scratch::Scratch {
    iris_core::scratch::Scratch::new(tag).expect("scratch")
}

fn put(path: &Path, content: &str) {
    std::fs::create_dir_all(path.parent().expect("a parent")).expect("mkdir");
    std::fs::write(path, content).expect("write");
}

/// A data directory with a live-looking spool and kept sessions.
fn populate(data: &Path) {
    let notes = data.join("voice-notes");
    let spool = data.join("voice-spool");
    let session = |ms: u64, body: &str| put(&notes.join(format!("{ms}.json")), body);
    session(
        1_700_000_000_001,
        r#"{"text":"what time is it","audio":"1.wav","origin":"wake","wake":"name","busy":0,"heard_ms":1700000000000,"spooled_ms":1700000000001}"#,
    );
    session(
        1_700_000_000_002,
        r#"{"text":"what is the weather tomorrow","audio":"2.wav","origin":"follow"}"#,
    );
    session(
        1_700_000_000_003,
        r#"{"text":"stop the song","audio":"3.wav","origin":"heard","early":true,"intent":{"name":"pause","args":{}}}"#,
    );
    session(
        1_700_000_000_004,
        r#"{"text":"turn on the lamp and skip the song","audio":"4.wav","origin":"wake","wake":"weak","name_at":"last"}"#,
    );
    session(
        1_700_000_000_005,
        r#"{"text":"yes","audio":"5.wav","origin":"armed"}"#,
    );
    session(
        1_700_000_000_006,
        r#"{"text":"hello there","audio":"6.wav","origin":"heard"}"#,
    );
    session(
        1_700_000_000_007,
        r#"{"text":"lamp on","origin":"wake","test":true}"#,
    );
    session(1_700_000_000_008, r#"{"text":5}"#);
    put(&notes.join("1700000000009.json.bad"), "{not json");
    put(
        &notes.join("1700000000010.json"),
        r#"{"announce":"your tea is ready"}"#,
    );
    for n in 1..=6 {
        put(&notes.join(format!("{n}.wav")), "RIFF");
    }
    put(
        &spool.join("1700000001000.json"),
        r#"{"text":"pause the music","audio":"1700000001000.wav","origin":"wake"}"#,
    );
    put(&spool.join("1700000001000.wav"), "RIFF");
    // an old call: the file is read and found stale (the relay would delete it)
    put(&spool.join(".call"), "1000000000\n");
    for control in [".arm", ".follow", ".pending", ".call-wake"] {
        put(&spool.join(control), "");
    }
    put(&spool.join(".duck"), "40\n");
    put(&spool.join(".mic-silent"), "silent\n");
    put(
        &data.join("aliases.learned.json"),
        r#"{"learned":[{"heard":"lights please now","to":"louder"}]}"#,
    );
    put(
        &data.join("lamp-state.json"),
        r#"{"mode":"party","power":true}"#,
    );
    put(&data.join("voice-notes-room"), "!room:example");
}

/// The programs and sockets the shadow must never reach.
struct Tripwires {
    bin: PathBuf,
    log: PathBuf,
    run_dir: PathBuf,
    listeners: Vec<(String, UnixListener)>,
}

const TRIPWIRE_COMMANDS: [&str; 6] = [
    "pw-play",
    "soloist",
    "playerctl",
    "iris-lamp",
    "iris-matrix-send",
    "hermes",
];
const TRIPWIRE_SOCKETS: [&str; 3] = [
    "iris-tts.sock",
    "iris-voiceprint.sock",
    "hermes-matrix-outbox.sock",
];

impl Tripwires {
    fn set(base: &Path) -> Tripwires {
        let bin = base.join("bin");
        let run_dir = base.join("run");
        let log = base.join("tripwire.log");
        std::fs::create_dir_all(&bin).expect("bin");
        std::fs::create_dir_all(&run_dir).expect("run");
        for name in TRIPWIRE_COMMANDS {
            let script = format!(
                "#!/bin/sh\necho \"{name} $*\" >> \"{}\"\nexit 0\n",
                log.display()
            );
            put(&bin.join(name), &script);
            std::fs::set_permissions(bin.join(name), std::fs::Permissions::from_mode(0o755))
                .expect("chmod");
        }
        let listeners = TRIPWIRE_SOCKETS
            .iter()
            .map(|name| {
                let listener = UnixListener::bind(run_dir.join(name)).expect("bind");
                listener.set_nonblocking(true).expect("nonblocking");
                ((*name).to_string(), listener)
            })
            .collect();
        Tripwires {
            bin,
            log,
            run_dir,
            listeners,
        }
    }

    /// Fire every tripwire once, as a program that acted would, and check each one noticed.
    /// Each script is run by `sh`, not executed itself: a file that has just been written can
    /// still be open for writing in a process another test forked, and executing it then fails
    /// with "Text file busy".
    fn prove_they_trip(&self) {
        for name in TRIPWIRE_COMMANDS {
            let status = Command::new("/bin/sh")
                .arg(self.bin.join(name))
                .arg("probe")
                .status()
                .expect("run");
            assert!(status.success());
        }
        let hits = std::fs::read_to_string(&self.log).unwrap_or_default();
        for name in TRIPWIRE_COMMANDS {
            assert!(
                hits.contains(&format!("{name} probe")),
                "the {name} tripwire did not record a run"
            );
        }
        std::fs::remove_file(&self.log).expect("reset the log");
        for (name, listener) in &self.listeners {
            let _client = UnixStream::connect(self.run_dir.join(name)).expect("connect");
            assert!(
                listener.accept().is_ok(),
                "the {name} tripwire did not see a connection"
            );
        }
    }

    /// What was touched since: the commands run and the sockets connected to.
    fn touched(&self) -> Vec<String> {
        let mut found: Vec<String> = std::fs::read_to_string(&self.log)
            .unwrap_or_default()
            .lines()
            .map(str::to_string)
            .collect();
        for (name, listener) in &self.listeners {
            if listener.accept().is_ok() {
                found.push(format!("connected to {name}"));
            }
        }
        found
    }
}

/// Run `iris-relay --shadow --once` over `data` with a clean environment that points every
/// program and socket at the tripwires.
fn shadow(data: &Path, state: &Path, trip: &Tripwires, extra: &[&str]) -> Output {
    let path = format!("{}:/usr/bin:/bin", trip.bin.display());
    let socket = |name: &str| trip.run_dir.join(name).display().to_string();
    Command::new(BINARY)
        .arg("--shadow")
        .arg("--once")
        .args(extra)
        .env_clear()
        .env("PATH", path)
        .env("HOME", data.display().to_string())
        .env("IRIS_DATA_DIR", data.display().to_string())
        .env("XDG_STATE_HOME", state.display().to_string())
        .env("XDG_RUNTIME_DIR", trip.run_dir.display().to_string())
        .env(
            "IRIS_LAMP_STATE",
            data.join("lamp-state.json").display().to_string(),
        )
        .env("IRIS_TTS_SOCKET", socket("iris-tts.sock"))
        .env("IRIS_VOICEPRINT_SOCKET", socket("iris-voiceprint.sock"))
        .env("HERMES_MATRIX_OUTBOX", socket("hermes-matrix-outbox.sock"))
        .env(
            "IRIS_MATRIX_SEND",
            trip.bin.join("iris-matrix-send").display().to_string(),
        )
        .env("HERMES_API", "http://127.0.0.1:9")
        .output()
        .expect("run the shadow")
}

fn lines_of(output: &Output) -> Vec<ShadowLine> {
    String::from_utf8_lossy(&output.stdout)
        .lines()
        .filter_map(ShadowLine::parse)
        .collect()
}

#[test]
fn the_shadow_changes_nothing_in_a_read_only_spool_and_data_directory() {
    let base = scratch("relay-readonly");
    let data = base.join("data");
    let state = base.join("state");
    populate(&data);
    let trip = Tripwires::set(&base.join("trip"));
    trip.prove_they_trip();

    set_modes(&data, 0o555, 0o444);
    let _unlock = Unlock(&data);
    let before = snapshot(&data);
    assert!(before.len() > 25, "{} entries", before.len());

    // the barrier is real: nothing can be made in the spool now (unless the tests run as root,
    // which no mode bit stops; then the identical listing below is the whole proof)
    let root_user = iris_core::paths::Env::process().uid() == Some(0);
    let probe = data.join("voice-spool").join("probe");
    assert_eq!(
        std::fs::write(&probe, "x").is_err(),
        !root_user,
        "the read-only barrier"
    );
    if root_user {
        std::fs::remove_file(&probe).expect("remove the probe");
    }
    let before = if root_user { snapshot(&data) } else { before };

    let output = shadow(&data, &state, &trip, &[]);
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    let after = snapshot(&data);
    assert_eq!(before, after, "the shadow changed the data directory");

    // and it did its job: one line per kept session, and its state went to its own directory
    let lines = lines_of(&output);
    assert_eq!(
        lines.len(),
        10,
        "{}",
        String::from_utf8_lossy(&output.stdout)
    );
    assert!(state.join("iris-relay-shadow").join("state.json").is_file());
    let in_state: Vec<_> = std::fs::read_dir(state.join("iris-relay-shadow"))
        .expect("state dir")
        .filter_map(Result::ok)
        .map(|e| e.file_name().to_string_lossy().into_owned())
        .collect();
    assert_eq!(in_state, ["state.json"]);

    // the sessions were decided as the relay would
    let by_session: BTreeMap<u64, &ShadowLine> = lines.iter().map(|l| (l.session, l)).collect();
    let route = |n: u64| by_session[&(1_700_000_000_000 + n)].route.as_str();
    assert_eq!(route(1), "local");
    assert_eq!(route(2), "fast");
    assert_eq!(route(3), "local");
    assert_eq!(route(4), "compound");
    assert_eq!(route(5), "dropped:no-command");
    assert_eq!(route(6), "dropped:no-command");
    assert_eq!(route(7), "test:local");
    assert_eq!(route(8), "unreadable:text-not-a-string");
    assert_eq!(route(9), "unreadable:not-json");
    assert_eq!(route(10), "announce");
    // the pending session in the spool is the live relay's, not the shadow's
    assert!(!by_session.contains_key(&1_700_000_001_000));
}

#[test]
fn no_player_lamp_matrix_hermes_or_socket_is_touched() {
    let base = scratch("relay-tripwire");
    let data = base.join("data");
    populate(&data);
    let trip = Tripwires::set(&base.join("trip"));
    trip.prove_they_trip();
    for round in 0..2 {
        let state = base.join(format!("state{round}"));
        let output = shadow(
            &data,
            &state,
            &trip,
            if round == 0 { &[] } else { &["--from", "0"] },
        );
        assert!(
            output.status.success(),
            "{}",
            String::from_utf8_lossy(&output.stderr)
        );
        assert!(!lines_of(&output).is_empty());
        assert_eq!(trip.touched(), Vec::<String>::new(), "round {round}");
    }
}

#[test]
fn a_second_run_continues_after_the_last_session_and_the_output_never_holds_the_words() {
    let base = scratch("relay-resume");
    let data = base.join("data");
    let state = base.join("state");
    populate(&data);
    let trip = Tripwires::set(&base.join("trip"));
    let first = shadow(&data, &state, &trip, &[]);
    assert_eq!(lines_of(&first).len(), 10);
    let again = shadow(&data, &state, &trip, &[]);
    assert!(
        lines_of(&again).is_empty(),
        "nothing new: {}",
        String::from_utf8_lossy(&again.stdout)
    );
    assert!(String::from_utf8_lossy(&again.stdout).contains("done processed=0 last=1700000000010"));
    // a replay from the start gives the same lines again
    let replay = shadow(&data, &state, &trip, &["--from", "0"]);
    assert_eq!(lines_of(&replay), lines_of(&first));
    // a session added since is the only one processed
    put(
        &data.join("voice-notes").join("1700000000020.json"),
        r#"{"text":"what is the date","origin":"wake"}"#,
    );
    let next = shadow(&data, &state, &trip, &[]);
    let added = lines_of(&next);
    assert_eq!(added.len(), 1);
    assert_eq!(added[0].route, "local");
    // nothing the sessions said is in anything the program printed
    for output in [&first, &again, &replay, &next] {
        let shown = format!(
            "{}{}",
            String::from_utf8_lossy(&output.stdout),
            String::from_utf8_lossy(&output.stderr)
        );
        for secret in [
            "what time",
            "weather",
            "tomorrow",
            "stop the song",
            "skip the",
            "tea is ready",
            "hello there",
        ] {
            assert!(!shown.contains(secret), "{secret:?} in {shown}");
        }
    }
}

#[test]
fn without_a_mode_it_prints_usage_and_exits_2() {
    for args in [
        vec![],
        vec!["--once"],
        vec!["--from", "5"],
        vec!["run"],
        vec!["--act"],
    ] {
        let output = Command::new(BINARY)
            .args(&args)
            .env_clear()
            .output()
            .expect("run");
        assert_eq!(output.status.code(), Some(2), "{args:?}");
        let shown = String::from_utf8_lossy(&output.stderr);
        assert!(
            shown.contains("usage: iris-relay --shadow"),
            "{args:?}: {shown}"
        );
        assert!(output.stdout.is_empty(), "{args:?}");
    }
    let help = Command::new(BINARY)
        .arg("--help")
        .env_clear()
        .output()
        .expect("run");
    assert_eq!(help.status.code(), Some(0));
    assert!(String::from_utf8_lossy(&help.stdout).contains("only watches"));
}

/// The packages `package` depends on, directly or not, from `Cargo.lock`.
fn closure(lock: &str, package: &str) -> BTreeSet<String> {
    let mut deps: BTreeMap<String, Vec<String>> = BTreeMap::new();
    for block in lock.split("[[package]]").skip(1) {
        let name = block
            .lines()
            .find_map(|l| l.strip_prefix("name = \""))
            .and_then(|l| l.strip_suffix('"'))
            .unwrap_or_default()
            .to_string();
        let listed = block
            .split("dependencies = [")
            .nth(1)
            .and_then(|rest| rest.split(']').next())
            .unwrap_or_default();
        let names = listed
            .lines()
            .filter_map(|l| {
                l.trim()
                    .trim_matches(|c| c == ',' || c == '"')
                    .split(' ')
                    .next()
                    .map(str::to_string)
            })
            .filter(|n| !n.is_empty())
            .collect();
        deps.insert(name, names);
    }
    let mut seen = BTreeSet::new();
    let mut stack = vec![package.to_string()];
    while let Some(name) = stack.pop() {
        if seen.insert(name.clone()) {
            stack.extend(deps.get(&name).cloned().unwrap_or_default());
        }
    }
    seen
}

/// The crates `cargo tree` lists for `package`, normal dependencies only.
fn tree(package: &str) -> Option<BTreeSet<String>> {
    let cargo = std::env::var("CARGO").unwrap_or_else(|_| "cargo".to_string());
    let output = Command::new(cargo)
        .args([
            "tree",
            "-p",
            package,
            "--locked",
            "--offline",
            "-e",
            "normal",
            "--prefix",
            "none",
        ])
        .current_dir(root())
        .output()
        .ok()?;
    output.status.success().then(|| {
        String::from_utf8_lossy(&output.stdout)
            .lines()
            .filter_map(|line| line.split(' ').next())
            .map(str::to_string)
            .collect()
    })
}

#[test]
fn the_dependency_closure_holds_no_network_crate() {
    let allowed: BTreeSet<String> = [
        "iris-relay",
        "iris-core",
        "iris-intents",
        "iris-pyjson", // Python's truth value of a JSON value: a pure function
        "iris-spool",
        "serde_json",
        "serde_core",
        "itoa",
        "memchr",
        "zmij",
    ]
    .iter()
    .map(|s| (*s).to_string())
    .collect();
    match tree("iris-relay") {
        Some(found) => {
            let extra: Vec<_> = found.difference(&allowed).collect();
            assert!(
                extra.is_empty(),
                "dependencies beyond the allowlist: {extra:?}"
            );
            assert!(
                found.contains("serde_json") && found.contains("iris-intents"),
                "{found:?}"
            );
        }
        None => println!("skipped the cargo tree check: cargo tree cannot run here"),
    }
    // Cargo.lock lists every crate any member could use, a superset of what this crate compiles,
    // and not even that holds a network crate
    let lock = std::fs::read_to_string(root().join("Cargo.lock")).expect("Cargo.lock");
    let found = closure(&lock, "iris-relay");
    let denied = [
        "hyper",
        "reqwest",
        "ureq",
        "tokio",
        "curl",
        "openssl",
        "native-tls",
        "rustls",
        "h2",
        "mio",
        "socket2",
        "http",
        "attohttpc",
        "minreq",
        "isahc",
        "async-std",
        "smol",
    ];
    for name in denied {
        assert!(!found.contains(name), "{name} is in the closure");
    }
    // the check can see one: a lock that does name a network crate is caught
    let fake = "[[package]]\nname = \"iris-relay\"\ndependencies = [\n \"reqwest 0.12.0\",\n]\n\n[[package]]\nname = \"reqwest\"\ndependencies = [\n \"hyper\",\n]\n";
    let seen = closure(fake, "iris-relay");
    assert!(
        seen.contains("reqwest") && seen.contains("hyper"),
        "{seen:?}"
    );
    assert!(seen.contains("hyper") && denied.contains(&"hyper"));
}

/// Whether `tail` (what follows a file's `#[cfg(test)]`) is only the test module: rustfmt indents
/// everything inside it, so a line at column 0 that is not the module's own header or closing
/// brace is an item outside the module, which the scan would otherwise never read.
fn only_the_test_module(tail: &str) -> bool {
    tail.lines().all(|line| {
        line.is_empty()
            || line.starts_with(char::is_whitespace)
            || line == "}"
            || line == "mod tests;"
            || line == "mod tests {"
            || line == "#[cfg(test)]"
    })
}

/// Every `.rs` file under `dir`, `tests.rs` files left out.
fn rust_files(dir: &Path) -> Vec<PathBuf> {
    let mut found = Vec::new();
    let mut stack = vec![dir.to_path_buf()];
    while let Some(next) = stack.pop() {
        for path in std::fs::read_dir(&next)
            .expect("list")
            .filter_map(Result::ok)
            .map(|entry| entry.path())
        {
            if path.is_dir() {
                stack.push(path);
            } else {
                found.push(path);
            }
        }
    }
    found.retain(|path| {
        path.extension().is_some_and(|e| e == "rs")
            && path.file_name().is_some_and(|n| n != "tests.rs")
    });
    found
}

/// The code of one source file: the part before its test module (all of it when something else
/// follows the marker), with comments removed (a doc line may say "truncated").
fn code_of(text: &str) -> String {
    let (head, tail) = text.split_once("#[cfg(test)]").unwrap_or((text, ""));
    let code = if only_the_test_module(tail) {
        head
    } else {
        text
    };
    code.lines()
        .map(|line| line.split("//").next().unwrap_or_default())
        .collect::<Vec<_>>()
        .join("\n")
}

/// The non-test source of a crate: each `.rs` file under `src`, cut at its first `#[cfg(test)]`,
/// with files named `tests.rs` left out. A file with anything but the test module after that
/// marker is returned whole, so the scans read it.
fn sources(crate_dir: &Path) -> Vec<(String, String)> {
    rust_files(&crate_dir.join("src"))
        .into_iter()
        .map(|path| {
            let text = std::fs::read_to_string(&path).expect("read");
            let name = path.strip_prefix(crate_dir).unwrap_or(&path);
            (name.display().to_string(), code_of(&text))
        })
        .collect()
}

const NEVER: [&str; 15] = [
    "std::net",
    "TcpStream",
    "TcpListener",
    "UdpSocket",
    "UnixStream",
    "UnixListener",
    "UnixDatagram",
    "process::Command",
    "Command::new",
    "unsafe",
    "libc::",
    "reqwest",
    "hyper",
    "ureq",
    "tokio",
];
const WRITES: [&str; 14] = [
    "fs::write",
    "File::create",
    "create_dir",
    "remove_file",
    "remove_dir",
    "fs::rename",
    "hard_link",
    "fs::copy",
    "set_permissions",
    "OpenOptions",
    "symlink",
    "atomic::",
    "set_len",
    "truncate",
];

/// Words of `forbidden` found in the sources, as `file: word`.
fn hits(files: &[(String, String)], forbidden: &[&str], except: &str) -> Vec<String> {
    let mut found = Vec::new();
    for (name, code) in files {
        if name.ends_with(except) {
            continue;
        }
        for word in forbidden {
            if code.contains(word) {
                found.push(format!("{name}: {word}"));
            }
        }
    }
    found
}

#[test]
fn code_hidden_after_a_test_module_is_read_by_the_scan() {
    assert!(only_the_test_module(
        "\nmod tests {\n    use super::*;\n    fn x() {}\n}\n"
    ));
    assert!(only_the_test_module("\nmod tests;\n"));
    assert!(!only_the_test_module(
        "\nmod tests {\n    fn x() {}\n}\nfn sneaky() {}\n"
    ));
    assert!(!only_the_test_module("\nmod tests {\n}\nimpl X {}\n"));
    assert!(!only_the_test_module("\n#[derive(Debug)]\nstruct Late;\n"));
}

#[test]
fn the_sources_open_no_socket_start_no_process_and_write_only_in_the_state_module() {
    let relay = sources(&root().join("services").join("iris-relay"));
    let spool = sources(&root().join("libs").join("iris-spool"));
    assert!(
        relay.len() >= 10 && spool.len() >= 4,
        "{} {}",
        relay.len(),
        spool.len()
    );
    for (what, files) in [("iris-relay", &relay), ("iris-spool", &spool)] {
        assert_eq!(
            hits(files, &NEVER, "<none>"),
            Vec::<String>::new(),
            "{what}"
        );
    }
    assert_eq!(
        hits(&relay, &WRITES, "state.rs"),
        Vec::<String>::new(),
        "iris-relay writes outside state.rs"
    );
    assert_eq!(
        hits(&spool, &WRITES, "<none>"),
        Vec::<String>::new(),
        "iris-spool writes"
    );
    // state.rs is the one place that writes, and it uses the atomic writer and one directory
    let state = relay
        .iter()
        .find(|(n, _)| n.ends_with("state.rs"))
        .expect("state.rs");
    assert!(state.1.contains("atomic::write") && state.1.contains("create_dir_all"));
    // the scan sees what it is meant to: a forbidden call in a copy of observe.rs is found
    let observe = relay
        .iter()
        .find(|(n, _)| n.ends_with("observe.rs"))
        .expect("observe.rs");
    let tampered = vec![(
        observe.0.clone(),
        format!(
            "{}\nfn x() {{ std::fs::write(p, b\"\"); std::net::TcpStream::connect(a); }}",
            observe.1
        ),
    )];
    assert_eq!(hits(&tampered, &WRITES, "state.rs").len(), 1);
    assert_eq!(
        hits(&tampered, &NEVER, "<none>").len(),
        2,
        "{:?}",
        hits(&tampered, &NEVER, "<none>")
    );
}
