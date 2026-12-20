//! The packets, the tables and what each command plans, with no lamp: pure functions.

use super::fakes::{hex, words, WARM};
use crate::error::LampError;
use crate::packet;
use crate::plan::{list_text, look_name, plan, static_packets, Plan};
use crate::state::State;
use crate::tables::{ALIASES, COMMANDS, DEFAULT, MUSIC_MODE, PARTY_MODES, PRESETS};
use crate::usage::USAGE;

fn line(text: &str) -> Vec<String> {
    text.split_whitespace().map(String::from).collect()
}

/// Plan the command lines one after another, each from the state the last one left.
fn run_all(lines: &[&str]) -> Vec<Plan> {
    let mut state = State::fresh();
    lines
        .iter()
        .map(|text| {
            let result = plan(&line(text), &state).unwrap();
            state = result.state.clone();
            result
        })
        .collect()
}

fn planned(text: &str, state: &State) -> Plan {
    plan(&line(text), state).unwrap()
}

fn refused(argv: &[&str], state: &State) -> LampError {
    plan(&words(argv), state).unwrap_err()
}

fn with_brightness(level: i64) -> State {
    State {
        brightness: level,
        ..State::fresh()
    }
}

fn last_packet(text: &str, state: &State) -> String {
    hex(&planned(text, state).packets).pop().unwrap()
}

#[test]
fn warm_is_exact() {
    assert_eq!(hex(&run_all(&["preset warm"])[0].packets), WARM);
    assert_eq!(PRESETS[0], ("warm", 100, [255, 90, 15]));
    for first in ["on", "default", "preset default"] {
        assert_eq!(hex(&run_all(&[first])[0].packets), WARM, "{first}");
    }
}

#[test]
fn packet_bytes() {
    assert_eq!(
        hex(&[packet::power(true), packet::power(false)]),
        ["0101", "0100"]
    );
    assert_eq!(hex(&[packet::brightness(40)]), ["0228"]);
    assert_eq!(
        hex(&[packet::brightness(500), packet::brightness(-3)]),
        ["0264", "0200"]
    );
    assert_eq!(
        hex(&[packet::color([1, 2, 3])]),
        ["03010203000000"],
        "six data bytes"
    );
    assert_eq!(
        hex(&[packet::mic(0, 50)]),
        ["040032"],
        "effect, then sensitivity"
    );
    assert_eq!(
        hex(&[packet::mic(9, 250)]),
        ["040364"],
        "the mic is clamped"
    );
    assert_eq!(
        hex(&[packet::palette(&[2, 3, 4])]),
        ["0323400000"],
        "as in vclights"
    );
    let party = planned("party", &State::fresh());
    assert_eq!(hex(&party.packets)[1], "070250640706314250");
    let disco = planned("party disco", &State::fresh());
    assert_eq!(&hex(&disco.packets)[1][..8], "07045f64");
    let chill = planned("party chill", &State::fresh());
    assert_eq!(&hex(&chill.packets)[1][..8], "07010f64");
}

#[test]
fn brightness_is_clamped_to_0_100() {
    let fresh = State::fresh();
    for (word, want) in [
        ("150", 100),
        ("100", 100),
        ("0", 0),
        ("-5", 0),
        ("255", 100),
        ("40%", 40),
    ] {
        let got = last_packet(&format!("brightness {word}"), &fresh);
        assert_eq!(got, format!("02{want:02x}"), "brightness {word}");
        assert_eq!(
            planned(&format!("brightness {word}"), &fresh)
                .state
                .brightness,
            want
        );
    }
    assert_eq!(
        last_packet("brightness up", &with_brightness(90)),
        "0264",
        "up stops at 100"
    );
    assert_eq!(
        last_packet("brightness down", &with_brightness(10)),
        "0200",
        "down stops at 0"
    );
    assert_eq!(
        last_packet("brightness up", &with_brightness(50)),
        "0246",
        "up is 20"
    );
    assert_eq!(
        last_packet("brightness down", &with_brightness(50)),
        "021e",
        "down is 20"
    );
    for bad in ["abc", "", "1.5", "--5"] {
        assert_eq!(refused(&["brightness", bad], &fresh).code, 2, "{bad}");
    }
}

/// Every packet any command can produce: each look, mode, level and colour.
fn all_packets() -> Vec<Vec<u8>> {
    let mut lines: Vec<String> = [
        "on",
        "off",
        "toggle",
        "default",
        "music",
        "party",
        "party off",
    ]
    .map(String::from)
    .to_vec();
    lines.extend(PRESETS.iter().map(|p| format!("preset {}", p.0)));
    lines.extend(ALIASES.iter().map(|a| format!("preset {}", a.0)));
    lines.extend(PARTY_MODES.iter().map(|p| format!("party {}", p.0)));
    lines.extend((-5..300).step_by(7).map(|n| format!("brightness {n}")));
    lines.extend(["brightness up", "brightness down", "music 250"].map(String::from));
    for a in [0, 126, 255] {
        lines.extend([0, 30].map(|b| format!("color {a} {b} 255")));
    }
    let mut state = State::fresh();
    let mut packets = vec![];
    for text in lines {
        let result = plan(&line(&text), &state).unwrap();
        packets.extend(result.packets);
        state = result.state;
    }
    packets
}

#[test]
fn no_dangerous_opcode_is_ever_built() {
    let packets = all_packets();
    assert!(
        packets.len() > 200,
        "the sweep covered {} packets",
        packets.len()
    );
    assert!(packets.iter().all(|p| packet::OPCODES.contains(&p[0])));
    assert!(!packets.iter().any(|p| packet::DANGEROUS.contains(&p[0])));
    assert!(
        packets.iter().all(|p| p[0] != 0x02 || p[1] <= 100),
        "brightness above 100"
    );
    for op in [0xF0, 0xFE, 0xFF, 0x0E, 0x0F, 0x12] {
        assert!(packet::check(&[op, 1])
            .unwrap_err()
            .text
            .starts_with("refusing"));
    }
    assert_eq!(
        packet::check(&[]).unwrap_err().text,
        "refusing to send opcode (none)"
    );
    assert_eq!(
        packet::check(&[0xFF]).unwrap_err().text,
        "refusing to send opcode ff"
    );
    assert_eq!(packet::check(&[0x01, 1]).unwrap(), [1, 1]);
}

#[test]
fn the_tables_hold_what_the_lamp_can_do() {
    assert_eq!(DEFAULT, "warm");
    assert_eq!(look_name("default"), Some("warm"));
    for (name, level, rgb) in PRESETS {
        assert!((0..=100).contains(&level), "{name} level");
        assert!(rgb.iter().all(|v| (0..=255).contains(v)), "{name} rgb");
    }
    for (alias, target) in ALIASES {
        assert!(
            PRESETS.iter().all(|p| p.0 != alias),
            "{alias} shadows a preset"
        );
        assert!(
            PRESETS.iter().any(|p| p.0 == target),
            "{alias} names no preset"
        );
    }
    let names: Vec<&str> = PRESETS.iter().map(|p| p.0).collect();
    for want in "warm cozy night candle white daylight reading sunset ocean forest rose lavender \
                 red green blue purple pink orange yellow cyan"
        .split_whitespace()
    {
        assert!(names.contains(&want), "{want} is missing");
    }
    assert_eq!(look_name("Cool"), Some("daylight"));
    assert_eq!(look_name(" dim "), Some("cozy"));
    assert_eq!(look_name("focus"), Some("reading"));
    assert_eq!(look_name("neutral"), Some("white"));
    assert_eq!(look_name("nonsense"), None);
    let level = |name| PRESETS.iter().find(|p| p.0 == name).unwrap().1;
    assert!(level("night") < level("cozy") && level("cozy") < level("warm"));
    for (name, mode_id, speed, colors) in PARTY_MODES {
        assert!(
            (1..=4).contains(&mode_id),
            "{name}: only the modes both families share"
        );
        assert!((0..=100).contains(&speed) && colors.len() <= 8, "{name}");
        assert!(colors.iter().all(|c| *c <= 7), "{name} palette index");
        assert!(
            colors.len() > 1,
            "{name}: a one colour palette is ignored by the lamp"
        );
    }
    let modes: Vec<&str> = PARTY_MODES.iter().map(|p| p.0).collect();
    assert_eq!(modes, ["party", "disco", "chill", "rainbow", "breathe"]);
}

#[test]
fn list_shows_every_look_with_its_aliases_and_the_modes() {
    let text = list_text();
    let rows: Vec<&str> = text.lines().collect();
    assert_eq!(rows[0], "looks:");
    assert_eq!(rows[1], "  warm      100%  255  90  15  (default)");
    assert_eq!(rows[2], "  cozy       30%  255  90  15  (dim, cosy)");
    assert_eq!(rows[3], "  night       8%  255  70   0");
    assert_eq!(rows[21], "party modes:");
    assert_eq!(rows[22], "  party     mode 2 speed 80");
    assert_eq!(rows.last(), Some(&"  music (the lamp's microphone)"));
    assert_eq!(rows.len(), 1 + PRESETS.len() + 1 + PARTY_MODES.len() + 1);
}

#[test]
fn the_state_machine_follows_the_last_look() {
    let plans = run_all(&["preset cozy", "off", "on"]);
    assert_eq!(
        hex(&plans[2].packets)[1..],
        ["021e", "03ff5a0f000000"],
        "on restores cozy"
    );
    assert!(plans[2].state.power && plans[2].state.look() == Some("cozy"));
    let plans = run_all(&["preset ocean", "party", "on"]);
    assert_eq!(hex(&plans[2].packets), WARM, "on after a party is warm");
    assert_eq!(plans[2].state.mode, None);
    let plans = run_all(&["preset ocean", "party disco", "party off"]);
    assert_eq!(
        plans[2].packets[1..],
        static_packets(80, [0, 120, 255])[1..]
    );
    assert!(plans[2].state.mode.is_none() && plans[2].state.look() == Some("ocean"));
    let plans = run_all(&["party", "party stop"]);
    assert_eq!(
        hex(&plans[1].packets),
        WARM,
        "party stop with no look chosen is warm"
    );
    let plans = run_all(&["music", "party off"]);
    assert_eq!(plans[0].state.mode.as_deref(), Some(MUSIC_MODE));
    assert_eq!(plans[1].state.mode, None);
    assert!(
        hex(&plans[0].packets).contains(&"04005a".to_string()),
        "music defaults to 90"
    );
    assert!(
        run_all(&["party off"])[0].packets.is_empty(),
        "no party: nothing to send"
    );
    let plans = run_all(&["on", "toggle", "toggle"]);
    assert_eq!(hex(&plans[1].packets), ["0100"]);
    assert_eq!(hex(&plans[2].packets), WARM);
    let plans = run_all(&["color 10 20 30", "off", "on"]);
    assert_eq!(
        hex(&plans[2].packets).pop().unwrap(),
        "030a141e000000",
        "a raw colour is restored"
    );
    assert_eq!(
        hex(&run_all(&["color red"])[0].packets).pop().unwrap(),
        "03ff0000000000"
    );
    assert_eq!(
        hex(&run_all(&["color 300 0 0"])[0].packets).pop().unwrap(),
        "03ff0000000000"
    );
    let state = run_all(&["brightness 30"]).remove(0).state;
    assert!(
        state.power && state.brightness == 30,
        "brightness turns the lamp on"
    );
}

#[test]
fn the_messages_are_what_the_voice_relay_and_the_shell_print() {
    let say = |text: &str| run_all(&[text]).remove(0).message;
    assert_eq!(say("preset Cozy"), "cozy");
    assert_eq!(say("brightness up"), "brightness 100");
    assert_eq!(say("color 1 2 3"), "color 1 2 3");
    assert_eq!(say("party disco"), "disco mode");
    assert_eq!(say("music"), "music, sensitivity 90");
    assert_eq!(say("music 250"), "music, sensitivity 100");
    assert_eq!(say("party off"), "no party is running");
    assert_eq!(say("off"), "off");
    assert_eq!(
        say("status"),
        "off, warm, brightness 100 (last command, not read back)"
    );
    let raw = run_all(&["color 1 2 3", "status"]);
    assert_eq!(
        raw[1].message,
        "on, color [1, 2, 3], brightness 100 (last command, not read back)"
    );
}

#[test]
fn commands_that_only_read_send_nothing() {
    for text in ["status", "list"] {
        assert!(planned(text, &State::fresh()).packets.is_empty(), "{text}");
    }
    assert!(planned("status", &State::fresh()).message.contains("off"));
}

#[test]
fn usage_errors_are_status_2() {
    let fresh = State::fresh();
    for argv in [
        &[][..],
        &["fly"],
        &["preset"],
        &["preset", "nothing"],
        &["color", "1", "2"],
        &["color", "red", "blue"],
        &["color", "nothing"],
        &["party", "nothing"],
        &["party", "disco", "extra"],
        &["music", "loud"],
        &["on", "now"],
        &["brightness"],
    ] {
        assert_eq!(refused(argv, &fresh).code, 2, "{argv:?}");
    }
    assert_eq!(refused(&[], &fresh).text, USAGE);
    assert_eq!(
        refused(&["FLY"], &fresh).text,
        format!("unknown command 'FLY'\n{USAGE}")
    );
    assert_eq!(
        refused(&["preset", "a b"], &fresh).text,
        "unknown preset 'a b'; iris-lamp list shows the names"
    );
    assert_eq!(
        refused(&["color", "it's"], &fresh).text,
        "unknown colour \"it's\"; iris-lamp list shows the names"
    );
    assert_eq!(
        refused(&["on", "now"], &fresh).text,
        "on takes no arguments"
    );
    assert_eq!(
        refused(&["brightness", "7%%x"], &fresh).text,
        "brightness wants 0 to 100, up or down, not '7%%x'"
    );
}

#[test]
fn the_command_list_is_what_plan_accepts() {
    let fresh = State::fresh();
    for name in COMMANDS {
        for spelled in [name.to_string(), name.to_uppercase()] {
            let said = plan(std::slice::from_ref(&spelled), &fresh);
            let known = said
                .as_ref()
                .map_or_else(|e| !e.text.starts_with("unknown command"), |_| true);
            assert!(known, "{spelled} is in COMMANDS but plan does not know it");
        }
    }
    for name in ["help", "daemon", "fly", ""] {
        let e = plan(&[name.to_string()], &fresh).unwrap_err();
        assert!(
            e.text.starts_with("unknown command"),
            "{name} is not a planned command"
        );
    }
}

#[test]
fn the_mode_name_survives_a_voice_alias() {
    // The relay says "colour" and "dim"; both reach the same plans.
    let fresh = State::fresh();
    assert_eq!(planned("colour dim", &fresh), planned("color cozy", &fresh));
    assert_eq!(
        planned("PRESET Dim", &fresh),
        planned("preset cozy", &fresh)
    );
}
