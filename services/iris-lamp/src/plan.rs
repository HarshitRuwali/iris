//! Planning a command: which packets it sends, the state it leaves and the line it prints.
//! Pure: nothing is sent or written here, so every command can be checked without a lamp.

use crate::error::LampError;
use crate::packet;
use crate::pyfmt::{digits_value, is_digits, repr};
use crate::state::State;
use crate::tables::{
    find_look, find_party, ALIASES, DEFAULT, MUSIC_EFFECT, MUSIC_MODE, MUSIC_SENSITIVITY,
    PARTY_BRIGHTNESS, PARTY_MODES, PRESETS, STEP, STOP_WORDS,
};
use crate::usage::USAGE;
use iris_core::text::trim;

/// What a command does: the packets to send (none for a command that only reads), the new
/// state and the line to print.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Plan {
    pub packets: Vec<Vec<u8>>,
    pub state: State,
    pub message: String,
}

fn plan_of(packets: Vec<Vec<u8>>, state: State, message: impl Into<String>) -> Plan {
    Plan {
        packets,
        state,
        message: message.into(),
    }
}

/// The canonical look name for `word` (an alias is resolved), or none.
pub fn look_name(word: &str) -> Option<&'static str> {
    let word = trim(&word.to_lowercase()).to_string();
    let word = ALIASES
        .iter()
        .find(|(alias, _)| *alias == word)
        .map_or(word.as_str(), |(_, target)| target);
    find_look(word).map(|look| look.0)
}

/// Power on, brightness, then the colour (which also cancels a running mode).
pub fn static_packets(level: i64, color: [i64; 3]) -> Vec<Vec<u8>> {
    vec![
        packet::power(true),
        packet::brightness(level),
        packet::color(color),
    ]
}

fn plan_look(state: &State, name: &str) -> Plan {
    let (name, level, color) = find_look(name).copied().unwrap_or(("warm", 100, [0; 3]));
    let new = State {
        power: true,
        mode: None,
        brightness: level,
        color,
        preset: Some(name.to_string()),
        ..state.clone()
    };
    plan_of(static_packets(level, color), new, name)
}

/// On restores the last static look; after a party (or on the first run) it is warm.
fn plan_on(state: &State) -> Plan {
    if state.running().is_some() || state.brightness == 0 {
        return plan_look(state, DEFAULT);
    }
    let new = State {
        power: true,
        ..state.clone()
    };
    let message = state.look().unwrap_or("on");
    plan_of(static_packets(state.brightness, state.color), new, message)
}

fn plan_off(state: &State) -> Plan {
    let new = State {
        power: false,
        ..state.clone()
    };
    plan_of(vec![packet::power(false)], new, "off")
}

/// The brightness a word asks for: a number, "up" or "down".
fn parse_level(state: &State, word: &str) -> Result<i64, LampError> {
    let word = word.to_lowercase();
    let word = word.trim_end_matches('%');
    if word == "up" || word == "down" {
        let step = if word == "up" { STEP } else { -STEP };
        return Ok(packet::clamp(state.brightness + step, 0, 100));
    }
    let digits = word.trim_start_matches('-');
    if is_digits(digits) && word.len() - digits.len() <= 1 {
        let value = digits_value(digits);
        return Ok(packet::clamp(
            if digits.len() < word.len() {
                -value
            } else {
                value
            },
            0,
            100,
        ));
    }
    Err(LampError::usage(format!(
        "brightness wants 0 to 100, up or down, not {}",
        repr(word)
    )))
}

fn plan_brightness(state: &State, args: &[String]) -> Result<Plan, LampError> {
    let [word] = args else {
        return Err(LampError::usage("usage: iris-lamp brightness N|up|down"));
    };
    let level = parse_level(state, word)?;
    let new = State {
        power: true,
        brightness: level,
        ..state.clone()
    };
    let packets = vec![packet::power(true), packet::brightness(level)];
    Ok(plan_of(packets, new, format!("brightness {level}")))
}

fn plan_color(state: &State, args: &[String]) -> Result<Plan, LampError> {
    if let [word] = args {
        return match look_name(word) {
            Some(name) => Ok(plan_look(state, name)),
            None => Err(LampError::usage(format!(
                "unknown colour {}; iris-lamp list shows the names",
                repr(word)
            ))),
        };
    }
    if args.len() != 3 || !args.iter().all(|a| is_digits(a)) {
        return Err(LampError::usage(
            "usage: iris-lamp color R G B | NAME  (0 to 255 each)",
        ));
    }
    let rgb: Vec<i64> = args
        .iter()
        .map(|a| packet::clamp(digits_value(a), 0, 255))
        .collect();
    let color = [rgb[0], rgb[1], rgb[2]];
    let new = State {
        power: true,
        mode: None,
        color,
        preset: None,
        ..state.clone()
    };
    let packets = vec![packet::power(true), packet::color(color)];
    let message = format!("color {} {} {}", rgb[0], rgb[1], rgb[2]);
    Ok(plan_of(packets, new, message))
}

fn plan_party(state: &State, args: &[String]) -> Result<Plan, LampError> {
    let word = args
        .first()
        .map_or("party".to_string(), |a| a.to_lowercase());
    if STOP_WORDS.contains(&word.as_str()) {
        return Ok(plan_party_off(state));
    }
    match find_party(&word) {
        Some(&(name, mode_id, speed, colors)) if args.len() <= 1 => {
            let mode = packet::mode(mode_id, speed, PARTY_BRIGHTNESS, colors);
            let new = State {
                power: true,
                mode: Some(name.to_string()),
                ..state.clone()
            };
            Ok(plan_of(
                vec![packet::power(true), mode],
                new,
                format!("{name} mode"),
            ))
        }
        _ => Err(LampError::usage(format!(
            "unknown party mode {}; iris-lamp list shows them",
            repr(&args.join(" "))
        ))),
    }
}

/// Back to the last static look: a party never touches it, so it is still in the state (warm on
/// the first run). The colour command also cancels the mode.
fn plan_party_off(state: &State) -> Plan {
    if state.running().is_none() {
        return plan_of(vec![], state.clone(), "no party is running");
    }
    let new = State {
        power: true,
        mode: None,
        ..state.clone()
    };
    plan_of(
        static_packets(state.brightness, state.color),
        new,
        "party off",
    )
}

fn plan_music(state: &State, args: &[String]) -> Result<Plan, LampError> {
    if args
        .first()
        .is_some_and(|a| STOP_WORDS.contains(&a.to_lowercase().as_str()))
    {
        return Ok(plan_party_off(state));
    }
    if args.len() > 1 || args.first().is_some_and(|a| !is_digits(a)) {
        return Err(LampError::usage(
            "usage: iris-lamp music [SENSITIVITY 0 to 100]",
        ));
    }
    let sens = args.first().map_or(MUSIC_SENSITIVITY, |a| {
        packet::clamp(digits_value(a), 0, 100)
    });
    let new = State {
        power: true,
        mode: Some(MUSIC_MODE.to_string()),
        ..state.clone()
    };
    let packets = vec![packet::power(true), packet::mic(MUSIC_EFFECT, sens)];
    Ok(plan_of(packets, new, format!("music, sensitivity {sens}")))
}

fn plan_preset(state: &State, args: &[String]) -> Result<Plan, LampError> {
    match args {
        [word] if look_name(word).is_some() => {
            Ok(plan_look(state, look_name(word).unwrap_or(DEFAULT)))
        }
        _ => Err(LampError::usage(format!(
            "unknown preset {}; iris-lamp list shows the names",
            repr(&args.join(" "))
        ))),
    }
}

/// The last commanded state in one line. With `reachable` false the line itself says the lamp
/// cannot be reached: a reader who takes only the first line (a person, a model answering "what
/// is the lamp doing") must not report it as the lamp's look.
pub fn describe(state: &State, reachable: bool) -> String {
    let power = if state.power { "on" } else { "off" };
    let shown = state
        .running()
        .or(state.look())
        .map_or_else(|| format!("color {}", state.color_text()), str::to_string);
    let note = if reachable {
        "last command, not read back"
    } else {
        "last command; the lamp is NOT reachable, so it may not show this"
    };
    format!("{power}, {shown}, brightness {} ({note})", state.brightness)
}

/// The names `iris-lamp list` prints.
pub fn list_text() -> String {
    let mut lines = vec!["looks:".to_string()];
    for (name, level, [r, g, b]) in PRESETS {
        let also: Vec<&str> = ALIASES
            .iter()
            .filter(|a| a.1 == name)
            .map(|a| a.0)
            .collect();
        let tail = if also.is_empty() {
            String::new()
        } else {
            format!("  ({})", also.join(", "))
        };
        lines.push(format!("  {name:9} {level:3}%  {r:3} {g:3} {b:3}{tail}"));
    }
    lines.push("party modes:".to_string());
    for (name, mode_id, speed, _) in PARTY_MODES {
        lines.push(format!("  {name:9} mode {mode_id} speed {speed}"));
    }
    lines.push("  music (the lamp's microphone)".to_string());
    lines.join("\n")
}

/// A command that takes no arguments.
fn bare(name: &str, args: &[String], run: impl FnOnce() -> Plan) -> Result<Plan, LampError> {
    if args.is_empty() {
        Ok(run())
    } else {
        Err(LampError::usage(format!("{name} takes no arguments")))
    }
}

/// The Plan for a command line, or the error to print. Pure: nothing is sent or written.
pub fn plan(argv: &[String], state: &State) -> Result<Plan, LampError> {
    let Some(first) = argv.first() else {
        return Err(LampError::usage(USAGE));
    };
    let args = &argv[1..];
    match first.to_lowercase().as_str() {
        "on" => bare("on", args, || plan_on(state)),
        "off" => bare("off", args, || plan_off(state)),
        "toggle" => bare("toggle", args, || {
            if state.power {
                plan_off(state)
            } else {
                plan_on(state)
            }
        }),
        "default" => bare("default", args, || plan_look(state, DEFAULT)),
        "preset" => plan_preset(state, args),
        "brightness" => plan_brightness(state, args),
        "color" | "colour" => plan_color(state, args),
        "party" => plan_party(state, args),
        "music" => plan_music(state, args),
        "list" => Ok(plan_of(vec![], state.clone(), list_text())),
        "status" => Ok(plan_of(vec![], state.clone(), describe(state, true))),
        _ => Err(LampError::usage(format!(
            "unknown command {}\n{USAGE}",
            repr(first)
        ))),
    }
}
