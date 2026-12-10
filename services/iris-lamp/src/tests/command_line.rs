//! The command line: through the daemon when one runs, direct when none does, the help text,
//! the exit statuses and the missing address.

use super::fakes::{config, config_with, quick, words, FakeTools, Lamps, WARM};
use crate::app::{run, App};
use crate::bluez::Link;
use crate::daemon::{client_call, Daemon};
use crate::state;
use crate::usage::USAGE;
use iris_core::scratch::Scratch;
use std::sync::atomic::Ordering;
use std::sync::Arc;
use std::time::Duration;

fn say(app: &App, line: &str) -> (u8, String) {
    run(&words(&line.split_whitespace().collect::<Vec<_>>()), app)
}

/// An app whose links are the fake lamp's.
fn app_over(dir: &Scratch, lamps: &Arc<Lamps>) -> App {
    App {
        config: Arc::new(config(dir.path())),
        timing: quick(),
        factory: lamps.factory(),
    }
}

#[test]
fn the_help_is_the_usage_and_needs_no_settings() {
    let dir = Scratch::new("lamp-cli").unwrap();
    let app = app_over(&dir, &Lamps::new());
    for line in ["", "help", "-h", "--help"] {
        assert_eq!(say(&app, line), (0, USAGE.to_string()), "{line:?}");
    }
    assert!(USAGE.starts_with("iris-lamp: voice and shell control of the desk RGB floor lamp over Bluetooth LE.\n\nUsage: iris-lamp <command> [args]"));
    assert!(USAGE.ends_with(
        "daemon                 hold the connection and serve the unix socket (the systemd unit)"
    ));
}

#[test]
fn the_cli_goes_through_the_daemon_when_one_runs() {
    let dir = Scratch::new("lamp-cli").unwrap();
    let lamps = Lamps::new();
    let app = app_over(&dir, &lamps);
    let daemon = Arc::new(Daemon::new(
        lamps.factory(),
        dir.join("state.json"),
        quick(),
    ));
    let link = super::fakes::FakeLink::connected();
    daemon.adopt(Arc::new(link.clone()));
    let sock = dir.join("d.sock");
    let (served, path) = (daemon.clone(), sock.clone());
    let thread = std::thread::spawn(move || served.listen(&path));
    let up = || client_call(&words(&["list"]), &sock, Duration::from_secs(1)).is_some();
    let end = std::time::Instant::now() + Duration::from_secs(5);
    while !up() {
        assert!(std::time::Instant::now() < end, "the daemon never answered");
        std::thread::sleep(Duration::from_millis(2));
    }
    assert_eq!(say(&app, "preset warm"), (0, "warm".to_string()));
    assert_eq!(link.written(), WARM, "the daemon wrote it");
    daemon.set_failures(2, None);
    link.close();
    assert_eq!(
        say(&app, "preset red"),
        (1, "The lamp didn't answer".to_string())
    );
    let (code, text) = say(&app, "bogus");
    assert!(
        code == 1 && text.contains("unknown command"),
        "the daemon's refusal is status 1: {text}"
    );
    assert!(
        lamps.made().is_empty(),
        "the daemon answered all: no direct connection"
    );
    daemon.stop.set();
    thread.join().unwrap().unwrap();
}

#[test]
fn without_a_daemon_the_command_connects_by_itself() {
    let dir = Scratch::new("lamp-cli").unwrap();
    let lamps = Lamps::new();
    let app = app_over(&dir, &lamps);
    assert_eq!(say(&app, "preset cozy"), (0, "cozy".to_string()));
    let made = lamps.made();
    assert_eq!(made.len(), 1, "one connection");
    assert_eq!(made[0].written(), ["0101", "021e", "03ff5a0f000000"]);
    assert!(!made[0].alive(), "it disconnected");
    assert_eq!(
        state::read(&dir.join("state.json")).preset.as_deref(),
        Some("cozy"),
        "the state was saved"
    );
    let (code, text) = say(&app, "status");
    assert!(
        code == 0
            && text.ends_with(
                "\nlamp link: no daemon running (a command connects by itself, about 25 s)"
            ),
        "{text}"
    );
    let (code, text) = say(&app, "list");
    assert!(code == 0 && text.starts_with("looks:"), "list is local");
    assert_eq!(lamps.made().len(), 1, "status and list connect to nothing");
    lamps.fail.store(true, Ordering::SeqCst);
    assert_eq!(say(&app, "off"), (1, "The lamp didn't answer".to_string()));
    assert!(
        state::read(&dir.join("state.json")).power,
        "a failed send does not change the state"
    );
    lamps.fail.store(false, Ordering::SeqCst);
    let (code, text) = say(&app, "fly");
    assert!(
        code == 2 && text.starts_with("unknown command 'fly'\niris-lamp: voice"),
        "{text}"
    );
    assert_eq!(say(&app, "on now").0, 2);
}

#[test]
fn a_direct_command_reaches_the_lamp_through_busctl_in_order() {
    let dir = Scratch::new("lamp-cli").unwrap();
    let tools = FakeTools::new();
    let app = App::over(config(dir.path()), tools.clone(), quick());
    assert_eq!(say(&app, "preset warm"), (0, "warm".to_string()));
    let writes: Vec<String> = tools
        .busctl_calls()
        .iter()
        .filter(|c| c.contains(&"WriteValue".to_string()))
        .map(|c| c[7..c.len() - 4].join(" "))
        .collect();
    assert_eq!(writes, ["2 1 1", "2 2 100", "7 3 255 90 15 0 0 0"]);
    let calls = tools.busctl_calls();
    assert!(
        calls.last().unwrap().contains(&"Disconnect".to_string()),
        "and it disconnects"
    );
}

#[test]
fn the_address_is_required_and_nothing_starts_without_it() {
    for value in ["", "  "] {
        let dir = Scratch::new("lamp-cli").unwrap();
        let tools = FakeTools::new();
        let config = config_with(dir.path(), &[("IRIS_LAMP_MAC", value)]);
        let app = App::over(config, tools.clone(), quick());
        for line in ["on", "daemon"] {
            let (code, text) = say(&app, line);
            assert!(
                code == 2 && text.starts_with("IRIS_LAMP_MAC is not set"),
                "{line}: {text}"
            );
            assert!(!text.contains('\n'), "one line: {text}");
        }
        assert_eq!(
            say(&app, "status").0,
            0,
            "a command that reaches nothing needs no address"
        );
        assert!(tools.calls().is_empty(), "no Bluetooth tool started");
        assert!(
            !dir.join("d.sock").exists() && !dir.join("state.json").exists(),
            "no socket, no state"
        );
    }
}

/// A stand-in daemon that takes every command, counts it and answers only after `delay`.
fn slow_daemon(
    sock: &std::path::Path,
    delay: Duration,
) -> (
    Arc<std::sync::atomic::AtomicUsize>,
    std::thread::JoinHandle<()>,
) {
    use std::io::{BufRead, Write};
    let listener = std::os::unix::net::UnixListener::bind(sock).unwrap();
    let seen = Arc::new(std::sync::atomic::AtomicUsize::new(0));
    let counted = seen.clone();
    let thread = std::thread::spawn(move || {
        let (conn, _) = listener.accept().unwrap();
        let mut line = String::new();
        std::io::BufReader::new(&conn).read_line(&mut line).unwrap();
        counted.fetch_add(1, Ordering::SeqCst);
        std::thread::sleep(delay);
        let _ = (&conn).write_all(b"{\"ok\": true, \"text\": \"late\"}\n");
    });
    (seen, thread)
}

#[test]
fn a_daemon_that_is_slow_to_answer_is_not_replaced_by_a_direct_write() {
    let dir = Scratch::new("lamp-cli").unwrap();
    let lamps = Lamps::new();
    let mut app = app_over(&dir, &lamps);
    app.timing.client = Duration::from_millis(200);
    let (seen, thread) = slow_daemon(&dir.join("d.sock"), Duration::from_millis(800));
    let (code, text) = say(&app, "preset warm");
    assert_eq!(
        (code, text.as_str()),
        (1, "the iris-lamp daemon did not answer within 0.2 s")
    );
    thread.join().unwrap();
    assert_eq!(seen.load(Ordering::SeqCst), 1, "the daemon got it once");
    assert!(lamps.made().is_empty(), "no link of its own was made");
    assert!(
        !dir.join("state.json").exists(),
        "no state was written beside the daemon"
    );
}

#[test]
fn a_socket_nobody_listens_on_falls_back_to_a_direct_command() {
    let dir = Scratch::new("lamp-cli").unwrap();
    let lamps = Lamps::new();
    let app = app_over(&dir, &lamps);
    drop(std::os::unix::net::UnixListener::bind(dir.join("d.sock")).unwrap());
    assert_eq!(say(&app, "preset warm"), (0, "warm".to_string()));
    assert_eq!(lamps.made().len(), 1, "it connected by itself");
}
