//! The real `iris-lamp` binary against a stub `busctl` (a shell script that logs its arguments)
//! in a scratch directory: the help, the exit statuses, a direct command, and the daemon with its
//! socket, a command handed to it, a second daemon refused and a clean stop on SIGTERM. No
//! Bluetooth: `bluetoothctl` is never reached, and the state and socket are in the scratch dir.

use iris_core::scratch::Scratch;
use std::os::unix::fs::PermissionsExt;
use std::path::Path;
use std::process::{Child, Command, Output, Stdio};
use std::time::{Duration, Instant};

const BIN: &str = env!("CARGO_BIN_EXE_iris-lamp");

/// A `busctl` that logs `busctl|arg|arg...` per call and says yes to everything.
const STUB: &str = r#"#!/bin/sh
{ printf 'busctl'; for a in "$@"; do printf '|%s' "$a"; done; echo; } >> "$STUB_LOG"
case "$*" in
  *get-property*Address*) echo 's "AA:BB:CC:00:00:01"' ;;
  *get-property*) echo "b true" ;;
  *tree*) printf '/org/bluez/hci0/dev_AA_BB_CC_00_00_01/service0004/char0005\n' ;;
esac
"#;

struct Rig {
    dir: Scratch,
}

fn rig() -> Rig {
    let dir = Scratch::new("lamp-cli-bin").unwrap();
    let stub = dir.join("busctl");
    std::fs::write(&stub, STUB).unwrap();
    std::fs::set_permissions(&stub, std::fs::Permissions::from_mode(0o755)).unwrap();
    std::fs::write(dir.join("log"), "").unwrap();
    Rig { dir }
}

impl Rig {
    fn command(&self, args: &[&str]) -> Command {
        let mut cmd = Command::new(BIN);
        cmd.args(args)
            .env_clear()
            .env("HOME", self.dir.path())
            .env("IRIS_LAMP_MAC", "AA:BB:CC:00:00:01")
            .env("IRIS_LAMP_BUSCTL", self.dir.join("busctl"))
            .env("IRIS_LAMP_BLUETOOTHCTL", self.dir.join("no-bluetoothctl"))
            .env("IRIS_LAMP_SOCKET", self.dir.join("s.sock"))
            .env("IRIS_LAMP_STATE", self.dir.join("data/state.json"))
            .env("STUB_LOG", self.dir.join("log"))
            .stdin(Stdio::null());
        cmd
    }

    fn run(&self, args: &[&str]) -> Output {
        self.command(args).output().unwrap()
    }

    fn log(&self) -> Vec<String> {
        std::fs::read_to_string(self.dir.join("log"))
            .unwrap()
            .lines()
            .map(String::from)
            .collect()
    }

    fn writes(&self) -> Vec<String> {
        let writes = self
            .log()
            .into_iter()
            .filter(|l| l.contains("|WriteValue|"));
        let words = |l: String| -> Vec<String> { l.split('|').skip(8).map(String::from).collect() };
        writes
            .map(words)
            .map(|w| w[..w.len() - 4].join(" "))
            .collect()
    }
}

fn text(bytes: &[u8]) -> String {
    String::from_utf8_lossy(bytes).into_owned()
}

#[test]
fn help_and_usage_errors_have_the_statuses_and_streams_of_the_python_command() {
    let r = rig();
    let help = r.run(&["help"]);
    assert_eq!(help.status.code(), Some(0));
    assert!(text(&help.stdout)
        .starts_with("iris-lamp: voice and shell control of the desk RGB floor lamp"));
    assert_eq!(text(&help.stderr), "");
    let none = r.run(&[]);
    assert_eq!((none.status.code(), none.stdout), (Some(0), help.stdout));
    let bad = r.run(&["fly"]);
    assert_eq!(bad.status.code(), Some(2));
    assert!(text(&bad.stderr).starts_with("unknown command 'fly'\niris-lamp: voice and shell"));
    assert_eq!(text(&bad.stdout), "");
    assert!(r.log().is_empty(), "no Bluetooth tool started");
}

#[test]
fn a_missing_address_stops_before_any_tool_starts() {
    let r = rig();
    let out = r
        .command(&["on"])
        .env_remove("IRIS_LAMP_MAC")
        .output()
        .unwrap();
    assert_eq!(out.status.code(), Some(2));
    assert_eq!(
        text(&out.stderr),
        "IRIS_LAMP_MAC is not set (the lamp's Bluetooth address)\n"
    );
    assert!(r.log().is_empty() && !r.dir.join("data").exists());
}

#[test]
fn a_command_without_a_daemon_connects_writes_and_saves_the_state() {
    let r = rig();
    let out = r.run(&["preset", "warm"]);
    assert_eq!(
        (out.status.code(), text(&out.stdout)),
        (Some(0), "warm\n".to_string())
    );
    assert_eq!(r.writes(), ["2 1 1", "2 2 100", "7 3 255 90 15 0 0 0"]);
    let log = r.log();
    assert!(
        log.last()
            .unwrap()
            .ends_with("|org.bluez.Bearer.LE1|Disconnect"),
        "{log:?}"
    );
    let saved = std::fs::read_to_string(r.dir.join("data/state.json")).unwrap();
    assert!(saved.starts_with("{\n  \"power\": true,\n  \"mode\": null,\n  \"brightness\": 100,\n  \"color\": [\n    255,\n    90,\n    15\n  ],\n  \"preset\": \"warm\",\n  \"updated\": \""));
    let status = r.run(&["status"]);
    assert_eq!(
        text(&status.stdout),
        "on, warm, brightness 100 (last command, not read back)\nlamp link: no daemon running (a command connects by itself, about 25 s)\n"
    );
}

fn wait_until(what: &str, cond: impl Fn() -> bool) {
    let end = Instant::now() + Duration::from_secs(10);
    while Instant::now() < end {
        if cond() {
            return;
        }
        std::thread::sleep(Duration::from_millis(20));
    }
    panic!("timed out waiting for {what}");
}

/// A daemon that is killed when the test ends, however it ends.
struct Daemon(Child);

impl Drop for Daemon {
    fn drop(&mut self) {
        let _ = self.0.kill();
        let _ = self.0.wait();
    }
}

fn stop(daemon: &mut Daemon) -> Option<i32> {
    Command::new("kill")
        .args(["-TERM", &daemon.0.id().to_string()])
        .status()
        .unwrap();
    daemon.0.wait().unwrap().code()
}

#[test]
fn the_daemon_holds_the_link_serves_the_socket_and_stops_on_sigterm() {
    let r = rig();
    let mut daemon = Daemon(
        r.command(&["daemon"])
            .stderr(Stdio::piped())
            .spawn()
            .unwrap(),
    );
    let sock = r.dir.join("s.sock");
    let up = || text(&r.run(&["status"]).stdout).contains("lamp link: connected");
    wait_until("the daemon to connect", up);
    assert_eq!(
        std::fs::metadata(&sock).unwrap().permissions().mode() & 0o777,
        0o600
    );
    let out = r.run(&["preset", "cozy"]);
    assert_eq!(
        (out.status.code(), text(&out.stdout)),
        (Some(0), "cozy\n".to_string())
    );
    wait_until("the write", || r.writes().len() == 3);
    assert_eq!(r.writes(), ["2 1 1", "2 2 30", "7 3 255 90 15 0 0 0"]);
    let second = r.run(&["daemon"]);
    assert_eq!(second.status.code(), Some(1));
    assert_eq!(
        text(&second.stderr),
        "another iris-lamp daemon is running\n"
    );
    assert_eq!(stop(&mut daemon), Some(0));
    assert!(!Path::new(&sock).exists(), "the socket is removed on stop");
    let mut log = String::new();
    std::io::Read::read_to_string(daemon.0.stderr.as_mut().unwrap(), &mut log).unwrap();
    assert!(
        log.contains("iris-lamp: connected\n") && log.contains("iris-lamp: connection dropped\n"),
        "{log}"
    );
    assert!(
        r.log().last().unwrap().ends_with("|Disconnect"),
        "the link is closed on the way out"
    );
}
