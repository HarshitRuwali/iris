//! The command line: hand a command to the daemon when one runs, connect by itself when none
//! does, or be the daemon.
//!
//! The lamp takes up to about 25 s to connect, so the daemon keeps one connection open and the
//! CLI hands it a command and returns at once; when no daemon runs, the CLI connects by itself,
//! writes, waits and disconnects.
//!
//! Exit status: 0 done, 1 the lamp did not answer, 2 a bad command or a missing setting.

use crate::bluez::BlueZ;
use crate::config::Config;
use crate::daemon::{ask_daemon, Call, Daemon, Failure, LinkFactory};
use crate::error::LampError;
use crate::plan::plan;
use crate::pyfmt::{secs, strerror};
use crate::state;
use crate::tables::Timing;
use crate::tools::{SystemTools, Tools};
use crate::usage::USAGE;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;
use std::time::Duration;

/// Everything a command line needs: the settings, the waits and how a link is made.
pub struct App {
    pub config: Arc<Config>,
    pub timing: Timing,
    pub factory: LinkFactory,
}

impl App {
    /// The real thing: BlueZ through `busctl`.
    pub fn system(config: Config) -> App {
        App::over(config, Arc::new(SystemTools), Timing::default())
    }

    /// BlueZ reached through `tools`.
    pub fn over(config: Config, tools: Arc<dyn Tools>, timing: Timing) -> App {
        let config = Arc::new(config);
        let made = config.clone();
        let factory: LinkFactory = Arc::new(move || {
            let link = BlueZ::new(&made, tools.clone(), timing)?;
            Ok(Box::new(link))
        });
        App {
            config,
            timing,
            factory,
        }
    }
}

/// The command without a daemon: plan, connect, write, disconnect, save the state.
fn run_direct(argv: &[String], app: &App) -> Result<String, Failure> {
    let path = app.config.state()?;
    let result = plan(argv, &state::read(path))?;
    if !result.packets.is_empty() {
        send_direct(&result.packets, app)?;
        state::write(&result.state, path).map_err(Failure::Io)?;
    }
    Ok(result.message)
}

/// Connect, write the packets, wait for the last one to leave, disconnect.
fn send_direct(packets: &[Vec<u8>], app: &App) -> Result<(), LampError> {
    let mut link = (app.factory)()?;
    link.connect()?;
    let sent = (|| {
        for packet in packets {
            link.write(packet)?;
            std::thread::sleep(app.timing.gap);
        }
        std::thread::sleep(app.timing.settle);
        Ok(())
    })();
    link.close();
    sent
}

/// Set by the signal handler, read by the thread that stops the daemon.
static SIGNALLED: AtomicBool = AtomicBool::new(false);

extern "C" fn on_signal(_: libc::c_int) {
    SIGNALLED.store(true, Ordering::Relaxed);
}

/// Serve until SIGTERM or SIGINT.
fn run_daemon(app: &App) -> Result<(), LampError> {
    // Fail at start-up, not on the first connect, when the address is missing.
    app.config.mac()?;
    let socket = app.config.socket()?.to_path_buf();
    let daemon = Arc::new(Daemon::new(
        app.factory.clone(),
        app.config.state()?.to_path_buf(),
        app.timing,
    ));
    for signal in [libc::SIGTERM, libc::SIGINT] {
        // SAFETY: the handler only stores into an atomic, which is async-signal-safe.
        unsafe {
            libc::signal(
                signal,
                on_signal as extern "C" fn(libc::c_int) as libc::sighandler_t,
            )
        };
    }
    // Bind first: a second daemon is refused before it touches the lamp's link.
    let listener = daemon.bind(&socket)?;
    let keeper = daemon.clone();
    std::thread::spawn(move || keeper.keep_connected());
    let watcher = daemon.clone();
    std::thread::spawn(move || {
        while !watcher.stop.is_set() && !SIGNALLED.load(Ordering::Relaxed) {
            std::thread::sleep(Duration::from_millis(100));
        }
        watcher.stop.set();
    });
    daemon.serve(listener, &socket);
    daemon.shutdown();
    Ok(())
}

/// Run a command line; returns (exit status, text to print).
pub fn run(argv: &[String], app: &App) -> (u8, String) {
    let Some(first) = argv.first() else {
        return (0, USAGE.to_string());
    };
    if matches!(first.as_str(), "-h" | "--help" | "help") {
        return (0, USAGE.to_string());
    }
    if first == "daemon" {
        return match run_daemon(app) {
            Ok(()) => (0, String::new()),
            Err(e) => (e.code, e.text),
        };
    }
    let reply = match (first.as_str(), app.config.socket()) {
        ("list", _) | (_, Err(_)) => Call::NoDaemon,
        (_, Ok(path)) => ask_daemon(argv, path, app.timing.client),
    };
    match reply {
        Call::Answered(ok, text) => return (u8::from(!ok), text),
        // The daemon may have run the command: running it here too would write it twice and
        // take the lamp's link from the daemon.
        Call::Unanswered => {
            return (
                1,
                format!(
                    "the iris-lamp daemon did not answer within {} s",
                    secs(app.timing.client)
                ),
            )
        }
        Call::NoDaemon => {}
    }
    match run_direct(argv, app) {
        Err(Failure::Lamp(e)) => (e.code, e.text),
        Err(Failure::Io(e)) => (1, format!("the state was not saved ({})", strerror(&e))),
        Ok(mut text) => {
            if first == "status" {
                text.push_str(
                    "\nlamp link: no daemon running (a command connects by itself, about 25 s)",
                );
            }
            (0, text)
        }
    }
}
