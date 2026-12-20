//! The built `iris-presence` binary against stub executables: the settings it reads, what it
//! prints and the files it leaves, as the timer's unit would run it.

mod common;

use common::stub;
use iris_core::scratch::Scratch;
use std::process::{Command, Output};

/// A home directory with `~/.config/iris/env` holding `env_file`, stubs for every tool and an
/// empty data directory.
struct Home {
    dir: Scratch,
}

impl Home {
    fn new(env_file: &str) -> Home {
        let dir = Scratch::new("presence-bin").unwrap();
        std::fs::create_dir_all(dir.join("home/.config/iris")).unwrap();
        std::fs::write(dir.join("home/.config/iris/env"), env_file).unwrap();
        let log = dir.join("calls.log").display().to_string();
        stub(&dir, "tailscale", "case \"$1\" in ping) echo 'pong from my-phone (100.64.0.6) via 192.168.0.14:41641 in 8ms';; esac\n");
        stub(&dir, "ip", "exit 1\n");
        stub(&dir, "journalctl", "exit 0\n");
        stub(&dir, "iris-lamp", &format!("echo \"lamp $*\" >> {log}\n"));
        stub(
            &dir,
            "iris-matrix-send",
            &format!("echo \"matrix $*\" >> {log}; cat >> {log}; echo >> {log}\n"),
        );
        Home { dir }
    }

    fn run(&self, args: &[&str]) -> Output {
        let bin = |name: &str| self.dir.join(name).display().to_string();
        Command::new(env!("CARGO_BIN_EXE_iris-presence"))
            .args(args)
            .env_clear()
            .env("HOME", self.dir.join("home"))
            .env("IRIS_DATA_DIR", self.dir.join("data"))
            .env("IRIS_PRESENCE_TAILSCALE", bin("tailscale"))
            .env("IRIS_PRESENCE_IP", bin("ip"))
            .env("IRIS_PRESENCE_JOURNALCTL", bin("journalctl"))
            .env("IRIS_PRESENCE_LAMP_BIN", bin("iris-lamp"))
            .env("IRIS_MATRIX_SEND", bin("iris-matrix-send"))
            .output()
            .unwrap()
    }
}

fn text(bytes: &[u8]) -> String {
    String::from_utf8_lossy(bytes).into_owned()
}

#[test]
fn a_tick_reads_the_phone_from_the_env_file_and_writes_the_state() {
    let home = Home::new("IRIS_PRESENCE_PHONE='my-phone'\n");
    let out = home.run(&["tick"]);
    assert_eq!(
        (out.status.code(), text(&out.stdout).as_str()),
        (Some(0), "home: phone answered on the home LAN\n")
    );
    let state = std::fs::read_to_string(home.dir.join("data/presence.json")).unwrap();
    assert!(
        state.contains("\"state\": \"home\"") && state.ends_with("}\n"),
        "{state}"
    );
    let status = home.run(&["status"]);
    assert!(text(&status.stdout).starts_with("home since "));
}

#[test]
fn without_a_phone_a_tick_logs_once_and_changes_nothing() {
    let home = Home::new("# nothing\n");
    let out = home.run(&["tick"]);
    assert_eq!(
        (out.status.code(), text(&out.stdout)),
        (Some(0), String::new())
    );
    assert!(text(&out.stderr)
        .ends_with("IRIS_PRESENCE_PHONE is not set (the phone's tailnet name); doing nothing\n"));
    assert!(!home.dir.join("data/presence.json").exists());
}

#[test]
fn usage_mistakes_are_exit_2_on_stderr_and_help_is_exit_0_on_stdout() {
    let home = Home::new("");
    let bad = home.run(&["away", "--for", "x"]);
    assert_eq!(
        (bad.status.code(), text(&bad.stdout)),
        (Some(2), String::new())
    );
    assert!(text(&bad.stderr)
        .ends_with("iris-presence away: error: argument --for: invalid int value: 'x'\n"));
    let help = home.run(&["--help"]);
    assert_eq!(help.status.code(), Some(0));
    assert!(text(&help.stdout)
        .starts_with("usage: iris-presence [-h] {tick,status,away,home,auto} ...\n"));
    let late = home.run(&["away", "--until", "2020-01-01"]);
    assert_eq!(
        (late.status.code(), text(&late.stderr).as_str()),
        (Some(2), "iris-presence: that time has passed\n")
    );
}

#[test]
fn a_bad_network_setting_is_a_one_line_error() {
    let home = Home::new("IRIS_PRESENCE_LAN=192.168.0.1/24\n");
    let out = home.run(&["status"]);
    assert_eq!(out.status.code(), Some(1));
    assert_eq!(
        text(&out.stderr),
        "iris-presence: IRIS_PRESENCE_LAN: 192.168.0.1/24 has host bits set\n"
    );
}
