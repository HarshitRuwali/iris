//! The commands through `run_with`: what they print, what they write, and their exit codes.

mod common;

use common::{s, t0, Rig, H};
use iris_presence::clock::mktime;
use iris_presence::commands::{parse_until, run_with};
use iris_presence::net::Signal::{Lan, Off};
use iris_presence::state;

/// Run `line` as the command line; returns (exit code, stdout, stderr).
fn main(rig: &mut Rig, line: &str) -> (i32, String, String) {
    let args: Vec<String> = line.split_whitespace().map(str::to_owned).collect();
    let (mut out, mut err) = (Vec::new(), Vec::new());
    let code = run_with(&args, &rig.cfg, &mut rig.fake, &mut out, &mut err);
    let text = |bytes: Vec<u8>| String::from_utf8(bytes).unwrap();
    (code, text(out), text(err))
}

#[test]
fn away_for_n_days_sets_an_override() {
    let mut rig = Rig::new(&[]);
    assert_eq!(main(&mut rig, "away --for 7 days").0, 0);
    let st = rig.stored();
    assert_eq!(st["override"]["state"], "away");
    assert_eq!(
        st["override"]["until"].as_f64(),
        Some(t0() + 7.0 * 86_400.0)
    );
    assert_eq!(st["override"]["set"].as_f64(), Some(t0()));
    assert_eq!(s(&st, "state"), "away");
}

#[test]
fn away_until_a_weekday_is_the_start_of_that_day() {
    let mut rig = Rig::new(&[]);
    assert_eq!(main(&mut rig, "away --until tuesday").0, 0); // t0 is a Friday
    assert_eq!(
        rig.stored()["override"]["until"].as_f64(),
        Some(mktime(2026, 12, 1, 0, 0, 0))
    );
}

#[test]
fn away_without_an_end_then_home() {
    let mut rig = Rig::new(&[]);
    main(&mut rig, "away");
    assert!(rig.stored()["override"]["until"].is_null());
    assert_eq!(main(&mut rig, "home").0, 0);
    let st = rig.stored();
    assert_eq!((s(&st, "state"), st["override"].is_null()), ("home", true));
}

#[test]
fn auto_goes_back_to_the_signals() {
    let mut rig = Rig::new(&[]);
    rig.set_override(None);
    rig.run(Lan, 2);
    assert_eq!(main(&mut rig, "auto").0, 0);
    assert_eq!(s(&rig.stored(), "state"), "home");
}

#[test]
fn bad_arguments_exit_2_and_write_nothing() {
    let rows = [
        (
            "away --until someday",
            "iris-presence: cannot read a date from 'someday'\n",
        ),
        (
            "away --until 2020-01-01",
            "iris-presence: that time has passed\n",
        ),
        (
            "away --for 2 --until tuesday",
            "iris-presence: give --until or --for, not both\n",
        ),
        ("away --for 0", "iris-presence: that time has passed\n"),
    ];
    let mut rig = Rig::new(&[]);
    for (line, want) in rows {
        assert_eq!(
            main(&mut rig, line),
            (2, String::new(), want.to_owned()),
            "{line}"
        );
    }
    assert!(!rig.cfg.state_file().exists());
}

#[test]
fn no_phone_setting_does_nothing_and_exits_0() {
    for value in ["", "  "] {
        for line in ["tick", "home", "auto", "away --for 2 days"] {
            let mut rig = Rig::new(&[("IRIS_PRESENCE_PHONE", value)]);
            assert_eq!(
                main(&mut rig, line),
                (0, String::new(), String::new()),
                "{line} {value:?}"
            );
            assert_eq!(
                rig.fake.logs,
                ["IRIS_PRESENCE_PHONE is not set (the phone's tailnet name); doing nothing"]
            );
            assert_eq!(rig.fake.calls, []); // no lamp, no Matrix line, no greeting
            assert!(!rig.cfg.state_file().exists());
        }
    }
}

#[test]
fn status_still_prints_the_saved_state_without_a_phone() {
    let mut rig = Rig::new(&[("IRIS_PRESENCE_PHONE", "")]);
    let (code, out, _) = main(&mut rig, "status");
    assert_eq!(
        (code, out.as_str()),
        (0, "unknown (no decision yet; the timer has not run)\n")
    );
}

#[test]
fn tick_prints_the_decision_and_status_prints_it_again() {
    let mut rig = Rig::new(&[]);
    rig.fake.signal = Lan;
    let (code, out, _) = main(&mut rig, "tick");
    assert_eq!(
        (code, out.as_str()),
        (0, "home: phone answered on the home LAN\n")
    );
    let (code, out, _) = main(&mut rig, "status");
    assert_eq!(code, 0);
    assert!(
        out.starts_with("home since ")
            && out.contains("\nreason: phone answered on the home LAN\n"),
        "{out}"
    );
    assert!(out.ends_with("evening lamp: off (no place set)\n"), "{out}");
    let (_, json, _) = main(&mut rig, "status --json");
    assert_eq!(json, std::fs::read_to_string(rig.cfg.state_file()).unwrap());
}

#[test]
fn a_dry_run_prints_and_writes_nothing() {
    let mut rig = Rig::new(&[]);
    let (code, out, _) = main(&mut rig, "tick --dry-run");
    assert_eq!(
        (code, out.as_str()),
        (0, "home: phone answered on the home LAN\n")
    );
    assert!(!rig.cfg.state_file().exists());
}

#[test]
fn a_tick_skips_when_another_run_holds_the_lock_but_a_command_waits_for_it() {
    let mut rig = Rig::new(&[]);
    let held = state::lock(&rig.cfg, true).unwrap().unwrap();
    assert_eq!(main(&mut rig, "tick"), (0, String::new(), String::new()));
    assert_eq!(
        rig.fake.logs,
        ["another iris-presence run holds the lock; skipping this tick"]
    );
    assert!(!rig.cfg.state_file().exists());
    assert!(state::lock(&rig.cfg, false).unwrap().is_none());
    drop(held);
    assert!(state::lock(&rig.cfg, false).unwrap().is_some());
}

#[test]
fn going_away_by_command_runs_the_actions_once() {
    let mut rig = Rig::new(&[]);
    rig.run(Lan, 2);
    rig.forget();
    rig.fake.signal = Off;
    main(&mut rig, "away --for 3 days");
    assert_eq!(rig.fake.lamps(), ["off"]);
    assert!(rig.fake.matrix_lines()[0].starts_with("Away mode on until "));
}

#[test]
fn until_is_read_in_every_form() {
    let at = |y, m, d, h, mi| mktime(y, m, d, h, mi, 0);
    let rows = [
        ("2026-12-05", at(2026, 12, 5, 0, 0)),
        ("2026-12-05 18:30", at(2026, 12, 5, 18, 30)),
        ("2026-12-05T18:30", at(2026, 12, 5, 18, 30)),
        ("  2026-12-05  ", at(2026, 12, 5, 0, 0)),
        ("20261205", at(2026, 12, 5, 0, 0)),
        ("2026-12-05 18", at(2026, 12, 5, 18, 0)),
        ("2026-12-05 18:30:15", at(2026, 12, 5, 18, 30) + 15.0),
        ("2026-12-05 18:30Z", 1_796_495_400.0),
        ("2026-12-05 18:30+05:30", 1_796_495_400.0 - 5.5 * H),
        ("tomorrow", at(2026, 11, 28, 0, 0)),
        ("Tomorrow", at(2026, 11, 28, 0, 0)),
        ("fri", at(2026, 12, 4, 0, 0)),
        ("friday", at(2026, 12, 4, 0, 0)),
        ("sat", at(2026, 11, 28, 0, 0)),
        ("tuesday", at(2026, 12, 1, 0, 0)),
    ];
    for (text, want) in rows {
        assert_eq!(parse_until(text, t0()), Ok(want), "{text:?}");
    }
    for bad in [
        "",
        "someday",
        "2026-13-01",
        "2026-02-30",
        "2026-12-05 25:00",
        "2026-12-05 18:3",
        "2026-12-05 18:30+25:00",
        "12-05",
    ] {
        assert_eq!(
            parse_until(bad, t0()),
            Err(format!(
                "cannot read a date from {}",
                iris_presence::pytext::repr(bad)
            )),
            "{bad:?}"
        );
    }
}
