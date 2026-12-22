//! `iris-relay-live --serve`: the voice relay. See the crate documentation and the README.

use std::process::ExitCode;
use std::sync::{Arc, Weak};
use std::time::{Duration, Instant};

use iris_core::paths::Env;
use iris_intents::LearnedAliases;
use iris_relay_live::clock::log;
use iris_relay_live::config::Config;
use iris_relay_live::effects::Effects;
use iris_relay_live::files::SpoolLock;
use iris_relay_live::relay::Relay;
use iris_relay_live::shared::Shared;
use iris_relay_live::voice::{Desk, Voice};

const USAGE: &str = "usage: iris-relay-live --serve

Serves the voice spool: takes the listener's sessions, answers them, speaks and posts. It is the
Rust version of iris-voice-relay and reads the same settings. Only one relay can serve a spool: it
does not start while another one holds it.

  --serve      act on the sessions; without it nothing is started
  -h, --help   this text
";

/// How long a relay that is being stopped may still hold the spool.
const HANDOVER: Duration = Duration::from_secs(10);

fn main() -> ExitCode {
    let args: Vec<String> = std::env::args_os()
        .skip(1)
        .map(|a| a.to_string_lossy().into_owned())
        .collect();
    match args.iter().map(String::as_str).collect::<Vec<_>>()[..] {
        ["--serve"] => {}
        ["-h" | "--help"] => {
            print!("{USAGE}");
            return ExitCode::SUCCESS;
        }
        _ => {
            eprint!("{USAGE}");
            return ExitCode::from(2);
        }
    }
    match serve() {
        Ok(()) => ExitCode::SUCCESS,
        Err(why) => {
            eprintln!("iris-relay-live: {why}");
            ExitCode::FAILURE
        }
    }
}

/// The spool for this process alone.
fn hold_spool(config: &Config) -> Result<SpoolLock, String> {
    let files = &config.files;
    for dir in [&files.spool, &files.notes] {
        std::fs::create_dir_all(dir).map_err(|e| format!("cannot make {}: {e}", dir.display()))?;
    }
    let deadline = Instant::now() + HANDOVER;
    loop {
        let taken = SpoolLock::take(&files.spool);
        if let Some(held) = taken.map_err(|e| format!("cannot lock the spool: {e}"))? {
            return Ok(held);
        }
        if Instant::now() >= deadline {
            return Err("another relay serves this spool: stop it first".to_string());
        }
        std::thread::sleep(Duration::from_millis(100));
    }
}

fn serve() -> Result<(), String> {
    let env = Env::process();
    let config = Config::from_env(&env).map_err(|e| e.to_string())?;
    let _spool = hold_spool(&config)?;
    if let Some(name) = &config.unknown_agent {
        log(&format!(
            "IRIS_AGENT='{name}' is not a backend (hermes, claude); using hermes"
        ));
    }
    let learned = LearnedAliases::standard(&env).with_note(|note| log(&format!("aliases: {note}")));
    let effects = Effects::real(&config);
    let relay = Relay::new(Shared::new(config, effects, learned));
    relay.prepare()?;
    let desk: Weak<dyn Desk> = Arc::downgrade(&relay) as Weak<dyn Desk>;
    relay.voice.start(desk);
    relay.start_keepalive();
    if let Some(until) = relay.voice.call_until() {
        log(&format!(
            "call mode still on until {}",
            Voice::clock_time(until)
        ));
    }
    let config = &relay.shared.config;
    if config.phone_port == "0" {
        log("phone endpoint off");
    } else {
        log("phone endpoint not served: only the Python relay has it");
    }
    let found = if relay.device_id().is_some() {
        "found"
    } else {
        "missing, playing on the device named Iris"
    };
    let spool = config.files.spool.display();
    log(&format!(
        "relay up, spool {spool}, speaker device id {found}"
    ));
    relay.serve();
    Ok(())
}
