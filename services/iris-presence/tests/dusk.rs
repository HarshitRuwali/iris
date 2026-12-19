//! The evening lamp: dark at the place, the phone on the home LAN, the lamp not yet lit this
//! evening. Times are UTC and the place is the Greenwich placeholder (sunset 15:5x UTC on 27
//! November), so the tests do not depend on the machine's time zone.

mod common;

use common::{s, states, unset, utc, Call, Rig, Voice, GREENWICH, H};
use iris_presence::clock::fmt_hm;
use iris_presence::commands::render_status;
use iris_presence::net::Signal::{Lan, Off, Unseen};
use iris_presence::sun::{day_of, sun_times};
use iris_presence::tick::tick;

fn sunset() -> f64 {
    sun_times(day_of(2026, 11, 27), 51.48, 0.0).unwrap().1
}

/// A rig 90 minutes before sunset.
fn evening() -> Rig {
    Rig::greenwich(sunset() - 90.0 * 60.0, &[])
}

/// A rig an hour after sunset.
fn dark() -> Rig {
    Rig::greenwich(sunset() + H, &[])
}

const DEFAULT: &str = "preset default";

fn status_line(rig: &Rig) -> String {
    let text = render_status(&rig.stored(), rig.fake.t, Some(&rig.cfg));
    text.lines().last().unwrap().to_owned()
}

#[test]
fn sunset_with_the_phone_home_lights_once() {
    let mut rig = evening();
    rig.run(Lan, 150);
    assert_eq!(rig.fake.lamps(), [DEFAULT]);
    let lit = rig.stored()["dusk_lit"].as_f64().unwrap() - sunset();
    assert!(lit > 0.0 && lit <= 120.0, "{lit}");
}

#[test]
fn before_sunset_nothing() {
    let mut rig = evening();
    rig.fake.t = sunset() - 4.0 * H;
    rig.run(Lan, 120);
    assert_eq!(rig.fake.calls, []);
}

#[test]
fn a_phone_off_at_sunset_then_home_after_dark_lights() {
    let mut rig = evening();
    rig.run(Off, 150);
    assert!(rig.fake.lamps().is_empty());
    rig.run(Lan, 2);
    assert_eq!(rig.fake.lamps(), [DEFAULT]);
}

#[test]
fn a_voice_alone_does_not_light_it() {
    let mut rig = dark();
    let st = rig.run_with(Unseen, 20, Voice::Ago(0.0), 2);
    assert_eq!(s(&st, "state"), "home"); // the voice is home evidence ...
    assert!(rig.fake.lamps().is_empty()); // ... but not for the lamp
}

#[test]
fn an_away_override_blocks_it() {
    let mut rig = dark();
    rig.set_override(None);
    rig.run(Lan, 20);
    assert_eq!(rig.fake.lamps(), ["off"]); // away, never "default"
}

#[test]
fn a_lamp_already_on_gets_nothing_and_counts_as_lit() {
    let mut rig = dark();
    rig.fake.lamp_on = Some(true);
    rig.run(Lan, 20);
    assert!(rig.fake.lamps().is_empty());
    assert_eq!(rig.fake.count(&Call::LampStatus), 1); // then it is done
    assert!(!unset(&rig.stored(), "dusk_lit"));
    assert_eq!(rig.fake.logged("already on"), 1);
}

#[test]
fn an_unreadable_status_tries_the_switch_anyway() {
    let mut rig = dark();
    rig.fake.lamp_on = None;
    rig.run(Lan, 4);
    assert_eq!(rig.fake.lamps(), [DEFAULT]);
}

#[test]
fn a_failed_switch_is_tried_again_on_the_next_tick() {
    let mut rig = dark();
    rig.fake.lamp_ok = false;
    rig.run(Lan, 2);
    assert!(unset(&rig.stored(), "dusk_lit"));
    rig.fake.lamp_ok = true;
    rig.run(Lan, 10);
    assert_eq!(rig.fake.lamps().len(), 2); // the failed one, then the good one
    assert!(!unset(&rig.stored(), "dusk_lit"));
}

#[test]
fn it_gives_up_after_dusk_tries_and_says_so_once() {
    let mut rig = dark();
    rig.fake.lamp_ok = false;
    rig.run(Lan, 40);
    assert_eq!(rig.fake.lamps().len(), 5);
    assert_eq!(rig.fake.logged("gave up"), 1);
}

#[test]
fn giving_up_is_re_armed_by_leaving() {
    let mut rig = dark();
    rig.fake.lamp_ok = false;
    rig.run(Lan, 40);
    rig.fake.lamp_ok = true;
    rig.run(Off, 40);
    rig.run(Lan, 2);
    assert_eq!(rig.fake.lamps().len(), 5 + 1);
}

/// Lit, then `gap` minutes of `away_signal` in the dark, then the phone home: how many switches.
fn switches_after(away_signal: iris_presence::net::Signal, gap: u32) -> usize {
    let mut rig = dark();
    rig.run(Lan, 10);
    rig.run(away_signal, gap);
    rig.run(Lan, 10);
    rig.fake.lamps().len()
}

#[test]
fn half_an_hour_off_the_lan_re_arms_it_a_short_stretch_does_not() {
    assert_eq!(switches_after(Off, 40), 2);
    assert_eq!(switches_after(Off, 20), 1);
}

#[test]
fn a_sleeping_phone_is_not_a_departure() {
    assert_eq!(switches_after(Unseen, 60), 1);
}

#[test]
fn unseen_in_the_middle_breaks_the_stretch_off() {
    let mut rig = dark();
    rig.run(Lan, 10);
    for _ in 0..4 {
        rig.run(Off, 14);
        rig.run(Unseen, 2);
    }
    rig.run(Lan, 4);
    assert_eq!(rig.fake.lamps(), [DEFAULT]);
}

#[test]
fn daylight_starts_the_next_evening_fresh() {
    let mut rig = dark();
    rig.run(Lan, 10);
    rig.fake.t = utc(2026, 11, 28, 12, 0);
    rig.run(Lan, 4);
    assert_eq!(rig.fake.lamps(), [DEFAULT]); // daylight: nothing
    assert!(unset(&rig.stored(), "dusk_lit"));
    rig.fake.t = utc(2026, 11, 28, 18, 0);
    rig.run(Lan, 4);
    assert_eq!(rig.fake.lamps(), [DEFAULT, DEFAULT]);
}

#[test]
fn without_a_place_it_never_lights_and_logs_once_a_day() {
    let mut rig = Rig::at(sunset() + H, &[]);
    rig.run(Lan, 20);
    assert_eq!(rig.fake.logged("no place set"), 1);
    rig.fake.t += 24.0 * H;
    rig.run(Lan, 4);
    assert!(rig.fake.calls.is_empty());
    assert_eq!(rig.fake.logged("no place set"), 2);
    assert_eq!(
        rig.fake.logs[0],
        "no place set (IRIS_WEATHER_LATLON): the lamp is not switched at sunset"
    );
}

#[test]
fn the_settings_turn_it_off() {
    for setting in ["IRIS_PRESENCE_DUSK", "IRIS_PRESENCE_LAMP"] {
        let mut rig = Rig::greenwich(sunset() + H, &[(setting, "0")]);
        rig.run(Lan, 20);
        tick(&rig.cfg, &mut rig.fake, true, false).unwrap();
        assert_eq!(rig.fake.calls, [], "{setting}");
    }
}

#[test]
fn home_by_hand_after_dark_counts_as_an_arrival_in_daylight_it_lights_nothing() {
    let mut rig = dark();
    rig.home();
    assert_eq!(rig.fake.lamps(), [DEFAULT]);
    let mut day = evening();
    day.fake.t = sunset() - 4.0 * H;
    day.home();
    assert!(day.fake.lamps().is_empty());
}

#[test]
fn home_by_hand_re_arms_an_evening_already_lit() {
    let mut rig = dark();
    rig.run(Lan, 10);
    rig.home();
    assert_eq!(rig.fake.lamps(), [DEFAULT, DEFAULT]);
}

#[test]
fn a_voice_only_return_after_dark_sends_no_lamp_command() {
    let mut rig = dark();
    rig.run(Off, 3 * 60 + 2); // unknown, then away
    rig.forget();
    let st = rig.run_with(Unseen, 4, Voice::VerifiedAgo(0.0), 2);
    assert_eq!(s(&st, "state"), "home");
    assert!(rig.fake.lamps().is_empty());
    assert!(rig.fake.matrix_lines()[0].ends_with("again."));
}

#[test]
fn an_arrival_after_dark_sends_the_lamp_command_once_and_says_so() {
    let mut rig = dark();
    rig.run(Lan, 4);
    rig.run(Off, 3 * 60 + 2);
    rig.forget();
    rig.run(Lan, 10);
    assert_eq!(rig.fake.lamps(), [DEFAULT]);
    let lines = rig.fake.matrix_lines();
    assert_eq!(lines.len(), 1);
    assert!(lines[0].ends_with(", lamp on."));
}

#[test]
fn an_arrival_with_the_lamp_already_on_does_not_say_lamp_on() {
    let mut rig = dark();
    rig.run(Lan, 4);
    rig.run(Off, 3 * 60 + 2);
    rig.forget();
    rig.fake.lamp_on = Some(true);
    rig.run(Lan, 4);
    assert!(rig.fake.lamps().is_empty());
    assert!(!rig.fake.matrix_lines()[0].ends_with("lamp on."));
}

#[test]
fn a_dry_run_never_switches_it() {
    let mut rig = dark();
    rig.fake.signal = Lan;
    tick(&rig.cfg, &mut rig.fake, false, true).unwrap();
    tick(&rig.cfg, &mut rig.fake, true, true).unwrap();
    assert_eq!(rig.fake.calls, []);
    assert!(!rig.cfg.state_file().exists());
    assert_eq!(states(&rig.stored()), ("", ""));
}

#[test]
fn the_status_line() {
    let mut rig = evening();
    rig.fake.t = sunset() - 4.0 * H;
    rig.run(Lan, 4);
    assert_eq!(status_line(&rig), "evening lamp: waiting for sunset");
    rig.fake.t = sunset() + H;
    rig.run(Off, 4);
    assert_eq!(
        status_line(&rig),
        "evening lamp: waiting for the phone on the home network"
    );
    rig.run(Lan, 2);
    assert_eq!(
        status_line(&rig),
        format!("evening lamp: lit at {}", fmt_hm(rig.fake.t))
    );
    let off = [
        (None, "off (no place set)"),
        (
            Some(("IRIS_PRESENCE_DUSK", "0")),
            "off (IRIS_PRESENCE_DUSK=0)",
        ),
        (
            Some(("IRIS_PRESENCE_LAMP", "0")),
            "off (IRIS_PRESENCE_LAMP=0)",
        ),
    ];
    for (setting, text) in off {
        let mut other = match setting {
            Some(pair) => Rig::at(sunset() + H, &[("IRIS_WEATHER_LATLON", GREENWICH), pair]),
            None => Rig::at(sunset() + H, &[]),
        };
        other.run(Lan, 4);
        assert_eq!(status_line(&other), format!("evening lamp: {text}"));
    }
    let mut failing = dark();
    failing.fake.lamp_ok = false;
    failing.run(Lan, 40);
    assert!(status_line(&failing).contains("gave up for this evening"));
}
