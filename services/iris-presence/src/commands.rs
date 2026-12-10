//! The commands: `tick`, `status`, `away`, `home` and `auto`, and the text they print.

use crate::cli::{parse, Command, Parsed};
use crate::clock::{fmt_age, fmt_hm, fmt_ts, local, midnight};
use crate::config::Config;
use crate::decide::{live_override, tries, DUSK_TRIES, STALE_AFTER_S};
use crate::isodate::timestamp;
use crate::pytext::repr;
use crate::state::{self, num, num_truthy, set_null, State};
use crate::sun::is_dark;
use crate::system::System;
use crate::tick::tick;
use iris_core::text::trim;
use serde_json::{json, Value};
use std::io::Write;

const WEEKDAYS: [&str; 7] = [
    "monday",
    "tuesday",
    "wednesday",
    "thursday",
    "friday",
    "saturday",
    "sunday",
];

/// A failure of a command: a value the user gave (exit 2) or the machine (exit 1).
#[derive(Debug)]
pub enum Fail {
    Value(String),
    Io(std::io::Error),
}

impl From<std::io::Error> for Fail {
    fn from(err: std::io::Error) -> Fail {
        Fail::Io(err)
    }
}

/// `YYYY-MM-DD`, `YYYY-MM-DD HH:MM`, a weekday name (the next one) or `tomorrow`, as epoch
/// seconds. A bare date is the start of that day, local time.
pub fn parse_until(text: &str, now: f64) -> Result<f64, String> {
    let word = trim(text).to_lowercase();
    let today = local(now);
    let day = if word == "tomorrow" {
        today.days() + 1
    } else if let Some(target) = WEEKDAYS.iter().position(|d| *d == word || d[..3] == word) {
        today.days() + (target as i64 - i64::from(today.weekday) - 1).rem_euclid(7) + 1
    } else {
        return timestamp(&trim(text).replace('T', " "))
            .ok_or_else(|| format!("cannot read a date from {}", repr(text)));
    };
    Ok(midnight(day))
}

/// The end of an `away` override as epoch seconds from `--until` or `--for`, `None` for none.
fn override_end(
    until: &Option<String>,
    for_days: Option<i64>,
    now: f64,
) -> Result<Option<f64>, String> {
    let until_text = until.as_deref().filter(|u| !u.is_empty());
    if until_text.is_some() && for_days.is_some() {
        return Err("give --until or --for, not both".to_owned());
    }
    let mut end = until_text.map(|u| parse_until(u, now)).transpose()?;
    if let Some(days) = for_days {
        end = Some(now + (days as f64) * 86_400.0);
    }
    if end.is_some_and(|e| e <= now) {
        return Err("that time has passed".to_owned());
    }
    Ok(end)
}

/// Why the evening lamp is not in play, when it is not: a setting, no place, or daylight.
fn dusk_idle(now: f64, cfg: &Config) -> Option<&'static str> {
    if !cfg.use_lamp {
        return Some("off (IRIS_PRESENCE_LAMP=0)");
    }
    if !cfg.use_dusk {
        return Some("off (IRIS_PRESENCE_DUSK=0)");
    }
    if cfg.latlon.is_none() {
        return Some("off (no place set)");
    }
    (!is_dark(now, cfg.latlon)).then_some("waiting for sunset")
}

/// One line about the evening lamp.
fn dusk_line(st: &State, now: f64, cfg: &Config) -> String {
    if let Some(idle) = dusk_idle(now, cfg) {
        return format!("evening lamp: {idle}");
    }
    let text = match st.get("dusk_lit").and_then(Value::as_f64) {
        Some(lit) => format!("lit at {}", fmt_hm(lit)),
        None if tries(st) >= DUSK_TRIES => {
            "gave up for this evening (the lamp did not take the command)".to_owned()
        }
        None => "waiting for the phone on the home network".to_owned(),
    };
    format!("evening lamp: {text}")
}

/// The decision, the reason, and what the signals last saw.
pub fn render_status(st: &State, now: f64, cfg: Option<&Config>) -> String {
    let state = state::text(st, "state").unwrap_or("");
    if state.is_empty() {
        return "unknown (no decision yet; the timer has not run)".to_owned();
    }
    let at = |key: &str| fmt_ts(num_truthy(st, key));
    let mut lines = vec![
        format!("{state} since {}", at("since")),
        format!("reason: {}", state::text(st, "reason").unwrap_or("")),
    ];
    if let Some(ov) = live_override(st) {
        let ends = ov
            .get("until")
            .and_then(Value::as_f64)
            .filter(|u| *u != 0.0)
            .map_or_else(|| "cleared".to_owned(), |u| fmt_ts(Some(u)));
        lines.push(format!(
            "override: {} until {ends}",
            ov.get("state").and_then(Value::as_str).unwrap_or("")
        ));
    }
    lines.push(format!(
        "last seen on the LAN: {}; last voice: {}",
        at("last_seen_lan"),
        at("last_voice")
    ));
    let learned = state::text(st, "phone_lan_ip").filter(|ip| !ip.is_empty());
    let mac = state::text(st, "phone_lan_mac").is_some_and(|m| !m.is_empty());
    lines.push(match learned {
        Some(ip) if mac => format!("phone Wi-Fi address learned at {ip}"),
        _ => "phone Wi-Fi address not learned yet (needs one ping answered on the LAN)".to_owned(),
    });
    let age = now - num(st, "checked").unwrap_or(0.0);
    let note = if age > STALE_AFTER_S {
        " (STALE: the timer is not running)"
    } else {
        ""
    };
    lines.push(format!("checked {} ago{note}", fmt_age(age)));
    if let Some(cfg) = cfg {
        lines.push(dusk_line(st, now, cfg));
    }
    lines.join("\n")
}

/// `status`: print the saved decision, or the file itself with `--json`.
fn show_status(json: bool, cfg: &Config, now: f64, out: &mut dyn Write) -> Result<i32, Fail> {
    let st = state::load(cfg);
    let text = if json {
        state::render(&st)
    } else {
        format!("{}\n", render_status(&st, now, Some(cfg)))
    };
    out.write_all(text.as_bytes())?;
    Ok(0)
}

/// `away` stores its override and `auto` clears it, before the decision is made.
fn store_override(cmd: &Command, cfg: &Config, until: Option<f64>, now: f64) -> Result<(), Fail> {
    if !matches!(cmd, Command::Away { .. } | Command::Auto) {
        return Ok(());
    }
    let mut st = state::load(cfg);
    if matches!(cmd, Command::Away { .. }) {
        let until = until.map_or(Value::Null, state::number);
        st.insert(
            "override".to_owned(),
            json!({"state": "away", "until": until, "set": now}),
        );
    } else {
        set_null(&mut st, "override");
    }
    Ok(state::write(cfg, &st)?)
}

/// Run one command. The text it prints goes to `out`; what it logs goes through `system`.
pub fn run_command(
    cmd: &Command,
    cfg: &Config,
    system: &mut dyn System,
    out: &mut dyn Write,
) -> Result<i32, Fail> {
    let now = system.now();
    if let Command::Status { json } = cmd {
        return show_status(*json, cfg, now, out);
    }
    let until = match cmd {
        Command::Away { until, for_days } => {
            override_end(until, *for_days, now).map_err(Fail::Value)?
        }
        _ => None,
    };
    if cfg.phone.is_empty() {
        system.log("IRIS_PRESENCE_PHONE is not set (the phone's tailnet name); doing nothing");
        return Ok(0);
    }
    let Some(_lock) = state::lock(cfg, !matches!(cmd, Command::Tick { .. }))? else {
        system.log("another iris-presence run holds the lock; skipping this tick");
        return Ok(0);
    };
    store_override(cmd, cfg, until, now)?;
    let dry_run = matches!(cmd, Command::Tick { dry_run: true });
    let done = tick(cfg, system, matches!(cmd, Command::Home), dry_run)?;
    let text = match cmd {
        Command::Tick { .. } => format!(
            "{}: {}",
            state::text(&done, "state").unwrap_or(""),
            state::text(&done, "reason").unwrap_or("")
        ),
        _ => render_status(&done, now, Some(cfg)),
    };
    writeln!(out, "{text}")?;
    Ok(0)
}

/// Read `args`, run the command, print to `out` and `err`, and return the exit code.
pub fn run_with(
    args: &[String],
    cfg: &Config,
    system: &mut dyn System,
    out: &mut dyn Write,
    err: &mut dyn Write,
) -> i32 {
    match parse(args) {
        Parsed::Exit {
            code,
            stdout,
            stderr,
        } => {
            let _ = out.write_all(stdout.as_bytes());
            let _ = err.write_all(stderr.as_bytes());
            code
        }
        Parsed::Run(cmd) => match run_command(&cmd, cfg, system, out) {
            Ok(code) => code,
            Err(Fail::Value(msg)) => {
                let _ = writeln!(err, "iris-presence: {msg}");
                2
            }
            Err(Fail::Io(e)) => {
                let _ = writeln!(err, "iris-presence: {e}");
                1
            }
        },
    }
}
