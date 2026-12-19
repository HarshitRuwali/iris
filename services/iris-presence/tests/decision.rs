//! The hysteresis, the override, the actions of a change, the corpus pause, the state file and
//! the Wi-Fi signal, driven through `tick` with the fake system.

mod common;

use common::{s, states, utc, Call, Rig, Voice, H, PHONE_IP, PHONE_MAC};
use iris_presence::clock::mktime;
use iris_presence::commands::render_status;
use iris_presence::net::Signal::{Error, Lan, Off, Unseen};
use iris_presence::state;
use iris_presence::tick::tick;
use std::os::unix::fs::PermissionsExt;

fn state_of(st: &state::State) -> &str {
    s(st, "state")
}

// ---- hysteresis ------------------------------------------------------------------------------

#[test]
fn lan_is_home_at_once() {
    let mut rig = Rig::new(&[]);
    let st = rig.run(Lan, 2);
    assert_eq!(state_of(&st), "home");
    assert_eq!(st["last_seen_lan"].as_f64(), Some(rig.fake.t));
}

#[test]
fn a_recent_voice_is_home_at_once_even_off_the_lan() {
    let mut rig = Rig::new(&[]);
    let st = rig.run_with(Off, 2, Voice::Ago(300.0), 2);
    assert_eq!(state_of(&st), "home");
    assert!(s(&st, "reason").contains("voice"));
}

#[test]
fn an_old_voice_is_not_home() {
    let mut rig = Rig::new(&[]);
    assert_eq!(
        state_of(&rig.run_with(Off, 2, Voice::Ago(660.0), 2)),
        "unknown"
    );
}

#[test]
fn off_the_lan_is_not_away_before_three_hours_and_is_away_at_three() {
    let mut rig = Rig::new(&[]);
    let st = rig.run(Off, 179);
    assert_ne!(state_of(&st), "away");
    assert!(s(&st, "reason").contains("away after 3h00m"));
    assert_eq!(state_of(&Rig::new(&[]).run(Off, 182)), "away");
}

#[test]
fn unseen_counts_like_off_the_lan_and_mixing_them_is_one_stretch() {
    let st = Rig::new(&[]).run(Unseen, 182);
    assert_eq!(state_of(&st), "away");
    assert!(s(&st, "reason").contains("not answering"));
    let mut rig = Rig::new(&[]);
    rig.run(Off, 90);
    assert_eq!(state_of(&rig.run(Unseen, 92)), "away");
}

#[test]
fn a_voice_inside_three_hours_blocks_away_then_releases_it() {
    let mut rig = Rig::new(&[]);
    rig.run(Lan, 2);
    rig.run(Off, 170);
    let voice_at = rig.fake.t - 30.0 * 60.0; // a voice the ticks never saw as it happened
    let st = rig.run_with(Off, 60, Voice::At(voice_at), 2);
    assert_eq!(state_of(&st), "home"); // off for over 3h, but the voice is under 3h old
    let st = rig.run_with(Off, 100, Voice::At(voice_at), 2);
    assert_eq!(state_of(&st), "away"); // now 3h without voice
}

#[test]
fn an_unreadable_signal_never_flips_the_state() {
    let mut rig = Rig::new(&[]);
    rig.run(Lan, 2);
    let st = rig.run(Error, 8 * 60);
    assert_eq!(state_of(&st), "home");
    assert!(s(&st, "reason").contains("unreadable"));
    assert_eq!(state_of(&Rig::new(&[]).run(Error, 6 * 60)), "unknown");
}

#[test]
fn an_unreadable_stretch_and_a_gap_do_not_count_toward_away() {
    let mut rig = Rig::new(&[]);
    rig.run(Off, 60);
    rig.run(Error, 5 * 60);
    assert_ne!(state_of(&rig.run(Off, 100)), "away"); // 2h40m counted
    assert_eq!(state_of(&rig.run(Off, 30)), "away");
    let mut gap = Rig::new(&[]);
    gap.run(Off, 60);
    gap.fake.t += 5.0 * H; // the box was off
    assert_ne!(state_of(&gap.run(Off, 100)), "away");
}

#[test]
fn seeing_the_phone_at_home_restarts_the_clock_and_returning_from_away_is_home() {
    let mut rig = Rig::new(&[]);
    rig.run(Off, 150);
    rig.run(Lan, 2);
    assert_ne!(state_of(&rig.run(Off, 150)), "away");
    let mut back = Rig::new(&[]);
    back.run(Off, 182);
    assert_eq!(state_of(&back.run(Lan, 2)), "home");
}

// ---- override --------------------------------------------------------------------------------

#[test]
fn the_override_wins_over_a_phone_on_the_lan_and_over_a_voice() {
    let mut rig = Rig::new(&[]);
    rig.run(Lan, 2);
    rig.set_override(Some(rig.fake.t + 7.0 * 24.0 * H));
    let st = rig.run(Lan, 4);
    assert_eq!(states(&st), ("away", "home"));
    assert!(s(&st, "reason").contains("manual override"));
    let mut voiced = Rig::new(&[]);
    voiced.set_override(Some(voiced.fake.t + 24.0 * H));
    assert_eq!(
        state_of(&voiced.run_with(Off, 2, Voice::Ago(60.0), 2)),
        "away"
    );
}

#[test]
fn an_override_expires_to_what_the_signals_say_and_one_without_an_end_lasts() {
    let mut rig = Rig::new(&[]);
    rig.set_override(Some(rig.fake.t + 3600.0));
    assert_eq!(state_of(&rig.run(Lan, 30)), "away");
    let st = rig.run(Lan, 40);
    assert_eq!(state_of(&st), "home");
    assert!(st["override"].is_null());
    assert_eq!(rig.fake.logged("override expired"), 1);
    let mut lasting = Rig::new(&[]);
    lasting.set_override(None);
    assert_eq!(
        state_of(&lasting.run_with(Lan, 10 * 24 * 60, Voice::Keep, 60)),
        "away"
    );
}

#[test]
fn a_return_after_an_absence_ends_the_override_with_or_without_a_date() {
    for until in [None, Some(30.0 * 24.0 * H)] {
        let mut rig = Rig::new(&[]);
        rig.run(Lan, 4);
        rig.set_override(until.map(|d| rig.fake.t + d));
        assert_eq!(state_of(&rig.run(Lan, 30)), "away"); // still packing
        let st = rig.run(Off, 3 * 60 + 4);
        assert_eq!(states(&st), ("away", "away"));
        assert_eq!(st["override"]["left"], true);
        let st = rig.run(Lan, 2);
        assert_eq!((state_of(&st), st["override"].is_null()), ("home", true));
        assert!(!s(&st, "reason").contains("manual override"));
        let welcomes = rig
            .fake
            .matrix_lines()
            .iter()
            .filter(|l| l.contains("Welcome back"))
            .count();
        assert_eq!(welcomes, 1);
    }
}

#[test]
fn a_return_seen_only_by_the_wifi_address_ends_the_override() {
    let mut rig = Rig::new(&[]);
    rig.set_override(None);
    rig.run(Off, 3 * 60 + 4);
    let mut st = rig.stored();
    state::set_text(&mut st, "phone_lan_ip", PHONE_IP);
    state::set_text(&mut st, "phone_lan_mac", PHONE_MAC);
    state::write(&rig.cfg, &st).unwrap();
    rig.fake.on_lan = Some((PHONE_IP.into(), "REACHABLE".into()));
    let st = rig.run(Unseen, 2);
    assert_eq!((state_of(&st), st["override"].is_null()), ("home", true));
}

#[test]
fn an_unverified_voice_does_not_bring_away_home() {
    let mut rig = Rig::new(&[]);
    rig.run(Off, 3 * 60 + 4);
    rig.forget();
    let st = rig.run_with(Off, 10, Voice::Ago(60.0), 2);
    assert_eq!(states(&st), ("away", "away"));
    assert!(rig.fake.announces().is_empty());
    let st = rig.run_with(Off, 2, Voice::VerifiedAgo(60.0), 2);
    assert_eq!(state_of(&st), "home");
    assert!(s(&st, "reason").contains("speaker-verified"), "{st:?}");
}

#[test]
fn the_newest_verified_voice_is_kept_after_the_signal_stops_reporting_it() {
    let mut rig = Rig::new(&[]);
    let st = rig.run_with(Lan, 2, Voice::VerifiedAgo(60.0), 2);
    let seen = st["last_verified_voice"]
        .as_f64()
        .expect("a verified voice");
    rig.fake.verified = None;
    let st = rig.run(Lan, 2);
    assert_eq!(st["last_verified_voice"].as_f64(), Some(seen));
}

#[test]
fn an_unverified_voice_still_keeps_home() {
    let mut rig = Rig::new(&[]);
    rig.run(Lan, 4);
    let st = rig.run_with(Off, 3 * 60 + 20, Voice::Ago(60.0), 2);
    assert_eq!(state_of(&st), "home");
    assert!(s(&st, "reason").starts_with("his voice was kept"), "{st:?}");
}

#[test]
fn a_voice_or_a_short_absence_does_not_end_the_override() {
    let mut rig = Rig::new(&[]);
    rig.set_override(None);
    rig.run(Off, 3 * 60 + 4);
    let st = rig.run_with(Off, 4, Voice::VerifiedAgo(60.0), 2);
    assert_eq!(states(&st), ("away", "home"));
    assert!(!st["override"].is_null());
    let mut short = Rig::new(&[]);
    short.run(Lan, 4);
    short.set_override(None);
    short.run(Unseen, 60);
    let st = short.run(Lan, 4);
    assert_eq!(state_of(&st), "away");
    assert!(st["override"].get("left").is_none());
}

#[test]
fn the_signals_keep_running_under_the_override() {
    let mut rig = Rig::new(&[]);
    rig.set_override(Some(rig.fake.t + 5.0 * 24.0 * H));
    assert_eq!(s(&rig.run(Off, 3 * 60 + 2), "auto_state"), "away");
}

#[test]
fn home_by_hand_clears_the_override_and_the_rules_apply_again() {
    let mut rig = Rig::new(&[]);
    rig.set_override(None);
    rig.run(Off, 4);
    let st = rig.home();
    assert_eq!(
        (state_of(&st), s(&st, "reason"), st["override"].is_null()),
        ("home", "set home by hand", true)
    );
    assert_eq!(state_of(&rig.run(Off, 60)), "home"); // the phone off the LAN does not flip it
}

// ---- actions ---------------------------------------------------------------------------------

fn go_away(rig: &mut Rig) {
    rig.run(Lan, 2);
    rig.run(Off, 3 * 60 + 2);
}

#[test]
fn going_away_fires_once() {
    let mut rig = Rig::new(&[]);
    go_away(&mut rig);
    rig.run(Off, 120);
    assert_eq!(rig.fake.lamps(), ["off"]);
    let lines = rig.fake.matrix_lines();
    assert_eq!(lines.len(), 1);
    assert!(lines[0].contains("Away mode on") && lines[0].contains("come home"));
    assert!(rig.fake.announces().is_empty());
}

#[test]
fn coming_home_fires_once_and_says_nothing_aloud() {
    let mut rig = Rig::new(&[]);
    go_away(&mut rig);
    rig.forget();
    rig.run(Lan, 20);
    assert_eq!(rig.fake.matrix_lines().len(), 1);
    assert!(rig.fake.matrix_lines()[0].contains("Welcome back"));
    assert!(rig.fake.announces().is_empty());
}

#[test]
fn the_first_decision_of_home_does_nothing_and_unknown_to_away_fires() {
    let mut rig = Rig::new(&[]);
    rig.run(Lan, 10);
    assert_eq!(rig.fake.calls, []);
    let mut off = Rig::new(&[]);
    off.run(Off, 3 * 60 + 2);
    assert_eq!(off.fake.lamps(), ["off"]);
}

#[test]
fn an_override_away_names_its_end_and_both_ways_to_end_it() {
    let mut rig = Rig::new(&[]);
    rig.run(Lan, 2);
    rig.set_override(Some(rig.fake.t + 3.0 * 24.0 * H));
    rig.run(Lan, 2);
    let line = &rig.fake.matrix_lines()[0];
    assert!(line.contains("until") && line.contains("say 'I'm back' or come home"));
}

#[test]
fn the_welcome_line_follows_the_lamp_rule() {
    // the lamp itself is the evening lamp rule's (see dusk.rs); a day arrival sends none
    for (hour, lamp, tail) in [
        (20, vec!["preset default"], ", lamp on."),
        (12, vec![], "."),
    ] {
        let mut rig = Rig::greenwich(utc(2026, 11, 27, hour, 0), &[]);
        rig.run(Off, 3 * 60 + 2);
        rig.forget();
        rig.run(Lan, 4);
        assert_eq!(rig.fake.lamps(), lamp, "{hour}");
        assert_eq!(rig.fake.matrix_lines().len(), 1);
        assert!(rig.fake.matrix_lines()[0].ends_with(tail));
    }
}

#[test]
fn the_lamp_follows_the_sun_at_the_configured_place() {
    // Nairobi, UTC+3: sunset about 18:26 local on 28 November
    for (hour, lamp) in [(18, vec![]), (19, vec!["preset default"])] {
        let mut rig = Rig::new(&[("IRIS_WEATHER_LATLON", "-1.29,36.82")]);
        rig.run(Off, 3 * 60 + 2);
        rig.forget();
        rig.fake.t = utc(2026, 11, 28, hour - 3, 0);
        rig.fake.signal = Lan;
        rig.tick();
        assert_eq!(rig.fake.lamps(), lamp, "{hour}");
    }
}

#[test]
fn the_lamp_and_the_matrix_line_can_be_switched_off_and_the_greeting_switched_on() {
    let mut off = Rig::new(&[("IRIS_PRESENCE_LAMP", "0"), ("IRIS_PRESENCE_MATRIX", "0")]);
    off.run(Off, 3 * 60 + 2);
    assert_eq!(off.fake.calls, []);
    let mut greet = Rig::new(&[("IRIS_PRESENCE_GREET", "1")]);
    greet.run(Off, 3 * 60 + 2);
    greet.run(Lan, 4);
    assert_eq!(greet.fake.announces(), ["Welcome back."]);
}

#[test]
fn a_dry_run_changes_nothing() {
    let mut rig = Rig::new(&[]);
    rig.run(Lan, 2);
    let before = std::fs::read_to_string(rig.cfg.state_file()).unwrap();
    rig.forget();
    rig.fake.signal = Off;
    rig.fake.t += 4.0 * H;
    tick(&rig.cfg, &mut rig.fake, false, true).unwrap();
    assert_eq!(
        std::fs::read_to_string(rig.cfg.state_file()).unwrap(),
        before
    );
    assert_eq!(rig.fake.calls, []);
}

// ---- the speech collector's pause ------------------------------------------------------------

#[test]
fn the_pause_is_off_by_default() {
    let mut rig = Rig::new(&[]);
    rig.run(Off, 3 * 60 + 2);
    assert!(!rig.fake.paused);
    assert_eq!(rig.fake.pauses(), 0);
}

#[test]
fn paused_while_away_and_resumed_on_return() {
    let mut rig = Rig::new(&[("IRIS_PRESENCE_PAUSE_CORPUS", "1")]);
    rig.run(Off, 3 * 60 + 2);
    assert!(rig.fake.paused);
    assert_eq!(rig.stored()["corpus_paused_by_us"], true);
    rig.run(Lan, 4);
    assert!(!rig.fake.paused);
    assert!(rig.stored().get("corpus_paused_by_us").is_none());
}

#[test]
fn a_pause_he_set_is_never_removed() {
    let mut rig = Rig::new(&[("IRIS_PRESENCE_PAUSE_CORPUS", "1")]);
    rig.fake.paused = true;
    rig.run(Off, 3 * 60 + 2);
    rig.run(Lan, 4);
    assert!(rig.fake.paused);
    assert_eq!(rig.fake.pauses(), 0);
}

// ---- the state file --------------------------------------------------------------------------

#[test]
fn the_state_is_written_private_and_atomically() {
    let mut rig = Rig::new(&[]);
    rig.run(Lan, 2);
    let mode = std::fs::metadata(rig.cfg.state_file())
        .unwrap()
        .permissions()
        .mode()
        & 0o777;
    assert_eq!(mode, 0o600);
    let names: Vec<_> = std::fs::read_dir(&rig.cfg.data)
        .unwrap()
        .map(|e| e.unwrap().file_name().to_string_lossy().into_owned())
        .collect();
    assert!(names.iter().all(|n| !n.ends_with(".tmp")), "{names:?}");
    let data = rig.stored();
    for key in [
        "state",
        "since",
        "reason",
        "last_seen_lan",
        "last_voice",
        "checked",
    ] {
        assert!(data.contains_key(key), "{key}");
    }
}

#[test]
fn since_moves_only_on_a_change() {
    let mut rig = Rig::new(&[]);
    let first = rig.run(Lan, 2)["since"].clone();
    assert_eq!(rig.run(Lan, 10)["since"], first);
}

#[test]
fn a_broken_state_file_is_replaced() {
    let mut rig = Rig::new(&[]);
    std::fs::create_dir_all(&rig.cfg.data).unwrap();
    std::fs::write(rig.cfg.state_file(), "{not json").unwrap();
    assert_eq!(state_of(&rig.run(Lan, 2)), "home");
}

#[test]
fn the_status_text() {
    let mut rig = Rig::new(&[]);
    assert!(render_status(&state::State::new(), rig.fake.t, None).contains("no decision yet"));
    let st = rig.run(Off, 3 * 60 + 2);
    let text = render_status(&st, rig.fake.t, None);
    assert!(text.starts_with("away since"));
    assert!(text.contains("reason: phone off the LAN for 3h"));
    assert!(render_status(&st, rig.fake.t + 7.0 * H, None).contains("STALE"));
}

// ---- the Wi-Fi signal ------------------------------------------------------------------------

fn wifi_rig() -> Rig {
    let mut rig = Rig::new(&[]);
    rig.fake.pong_ip = Some(PHONE_IP.into());
    rig.fake.macs.insert(PHONE_IP.into(), PHONE_MAC.into());
    rig
}

fn learn(rig: &mut Rig) -> state::State {
    let st = rig.run(Lan, 2);
    assert_eq!(s(&st, "phone_lan_mac"), PHONE_MAC);
    rig.forget();
    st
}

fn found(rig: &mut Rig, ip: &str, state: &str) {
    rig.fake.on_lan = Some((ip.into(), state.into()));
}

#[test]
fn a_lan_pong_records_the_address_and_the_mac() {
    let mut rig = wifi_rig();
    let st = learn(&mut rig);
    assert_eq!((s(&st, "phone_lan_ip"), state_of(&st)), (PHONE_IP, "home"));
    assert_eq!(s(&rig.stored(), "phone_lan_mac"), PHONE_MAC);
    // a pong without a MAC learns nothing and keeps the old one; a rotated MAC is learned again
    rig.fake.macs.clear();
    let st = rig.run(Lan, 2);
    assert_eq!(
        (s(&st, "phone_lan_mac"), s(&st, "phone_lan_ip")),
        (PHONE_MAC, PHONE_IP)
    );
    rig.fake
        .macs
        .insert(PHONE_IP.into(), "ba:11:22:33:44:55".into());
    assert_eq!(s(&rig.run(Lan, 2), "phone_lan_mac"), "ba:11:22:33:44:55");
}

#[test]
fn no_learned_mac_means_no_lookup_and_the_old_rules() {
    let mut rig = wifi_rig();
    let st = rig.run(Unseen, 3 * 60 + 2);
    assert!(!st.contains_key("phone_lan_mac"));
    assert_eq!(rig.fake.mac_lookups().len(), 0);
    assert_eq!(state_of(&st), "away");
}

#[test]
fn a_mac_found_at_a_new_address_is_home_and_the_address_follows() {
    let mut rig = wifi_rig();
    learn(&mut rig);
    found(&mut rig, "192.168.0.31", "REACHABLE"); // the DHCP lease changed
    let st = rig.run(Unseen, 5 * 60);
    assert_eq!(
        (state_of(&st), s(&st, "phone_lan_ip")),
        ("home", "192.168.0.31")
    );
    assert!(s(&st, "reason").contains("Wi-Fi address"));
    let last = rig.fake.mac_lookups().last().map(|c| (*c).clone());
    assert_eq!(
        last,
        Some(Call::MacOnLan(
            PHONE_MAC.into(),
            Some("192.168.0.31".into())
        ))
    ); // next time from the new one
}

#[test]
fn a_sleeping_phone_never_turns_away_overnight() {
    let mut rig = wifi_rig();
    learn(&mut rig);
    found(&mut rig, PHONE_IP, "STALE");
    let st = rig.run(Unseen, 8 * 60);
    assert_eq!(state_of(&st), "home");
    assert_eq!(st["last_seen_lan"].as_f64(), Some(rig.fake.t));
    assert!(st["not_home_since"].is_null());
}

#[test]
fn a_failed_entry_adds_nothing_and_away_comes_on_time() {
    let mut rig = wifi_rig();
    learn(&mut rig);
    assert_eq!(state_of(&rig.run(Unseen, 3 * 60 - 2)), "home");
    assert_eq!(state_of(&rig.run(Unseen, 4)), "away");
}

#[test]
fn a_rotated_mac_with_no_pong_is_not_found_and_away_comes() {
    let mut rig = wifi_rig();
    learn(&mut rig);
    let st = rig.run(Unseen, 3 * 60 + 2);
    assert_eq!(
        (state_of(&st), s(&st, "phone_lan_mac")),
        ("away", PHONE_MAC)
    ); // the old one is kept
}

#[test]
fn the_wifi_signal_restarts_the_away_clock() {
    let mut rig = wifi_rig();
    learn(&mut rig);
    rig.run(Off, 2 * 60);
    found(&mut rig, PHONE_IP, "REACHABLE");
    assert!(rig.run(Off, 2)["not_home_since"].is_null());
    rig.fake.on_lan = None;
    assert_eq!(state_of(&rig.run(Off, 2 * 60)), "home"); // a fresh 3 hours, not the old one
}

#[test]
fn wifi_evidence_beats_an_unreadable_ping_and_without_it_the_state_is_kept() {
    let mut rig = wifi_rig();
    learn(&mut rig);
    found(&mut rig, PHONE_IP, "REACHABLE");
    assert_eq!(state_of(&rig.run(Error, 2)), "home");
    let mut blind = wifi_rig();
    learn(&mut blind);
    let st = blind.run(Error, 4 * 60);
    assert_eq!(state_of(&st), "home");
    assert!(s(&st, "reason").contains("unreadable"));
}

#[test]
fn a_ping_on_the_lan_does_not_look_at_the_table() {
    let mut rig = wifi_rig();
    learn(&mut rig);
    rig.run(Lan, 2);
    assert_eq!(rig.fake.mac_lookups().len(), 0);
}

#[test]
fn the_override_still_wins_over_the_wifi_signal() {
    let mut rig = wifi_rig();
    learn(&mut rig);
    found(&mut rig, PHONE_IP, "REACHABLE");
    rig.set_override(None);
    let st = rig.run(Unseen, 2);
    assert_eq!(states(&st), ("away", "home"));
}

#[test]
fn the_status_says_whether_the_address_was_learned() {
    let mut rig = wifi_rig();
    let at = mktime(2026, 11, 27, 12, 0, 0);
    let mut unlearned = state::State::new();
    unlearned.insert("state".into(), "home".into());
    assert!(render_status(&unlearned, at, None).contains("not learned"));
    let st = learn(&mut rig);
    assert!(render_status(&st, at, None).contains("learned at 192.168.0.14"));
}
