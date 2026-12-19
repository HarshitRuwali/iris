//! One decision: read the signals, decide, write `presence.json`, run the actions of a change
//! (the lamp, a Matrix line, the greeting, the corpus pause) and the evening lamp.

use crate::clock::{fmt_ts, local};
use crate::config::Config;
use crate::decide::{
    dusk_wants, effective, returned, step, tries, Decision, AWAY_AFTER_S, DUSK_TRIES,
};
use crate::net::Signal;
use crate::state::{self, set_int, set_null, set_num, set_text, text, State};
use crate::sun::is_dark;
use crate::system::System;
use serde_json::Value;
use std::io;

/// The phone signal for this tick: the ping's, upgraded to `Neigh` when the ping does not show
/// the phone on the LAN but its learned Wi-Fi address is. Records the LAN address and MAC in
/// `st` (`phone_lan_ip`, `phone_lan_mac`) whenever the ping shows the phone on the LAN, and the
/// address the MAC is found at. This only ever adds evidence for home.
pub fn phone_signal(system: &mut dyn System, st: &mut State) -> Signal {
    let signal = system.phone();
    if signal == Signal::Lan {
        let mac = system
            .phone_lan_ip()
            .filter(|ip| !ip.is_empty())
            .and_then(|ip| {
                let mac = system.neighbour_mac(&ip)?;
                Some((ip, mac))
            });
        if let Some((ip, mac)) = mac.filter(|(_, mac)| !mac.is_empty()) {
            set_text(st, "phone_lan_ip", &ip);
            set_text(st, "phone_lan_mac", &mac);
        }
        return signal;
    }
    let mac = text(st, "phone_lan_mac")
        .filter(|m| !m.is_empty())
        .map(str::to_owned);
    let learned = text(st, "phone_lan_ip").map(str::to_owned);
    let found = mac.and_then(|mac| system.mac_on_lan(&mac, learned.as_deref()));
    match found {
        Some((ip, _)) => {
            set_text(st, "phone_lan_ip", &ip);
            Signal::Neigh
        }
        None => signal,
    }
}

/// The line posted when away mode starts.
fn away_line(cfg: &Config, st: &State) -> String {
    let quiet = if cfg.use_lamp {
        "no spoken briefs, lamp off"
    } else {
        "no spoken briefs"
    };
    let end = "say 'I'm back' or come home to end it.";
    let until = crate::decide::live_override(st)
        .and_then(|ov| ov.get("until"))
        .and_then(Value::as_f64)
        .filter(|u| *u != 0.0);
    match until {
        Some(until) => format!("Away mode on until {}: {quiet}; {end}", fmt_ts(Some(until))),
        None => format!("Away mode on: {quiet}; {end}"),
    }
}

fn on_away(cfg: &Config, system: &mut dyn System, st: &mut State) {
    if cfg.use_lamp {
        system.lamp(&["off"]);
    }
    if cfg.use_matrix {
        system.matrix(&away_line(cfg, st));
    }
    if cfg.pause_corpus && !system.corpus_paused() {
        system.set_corpus_pause(true);
        st.insert("corpus_paused_by_us".to_owned(), Value::Bool(true));
    }
}

/// `lamp_on`: the evening lamp rule switched the lamp in this same tick.
fn on_home(cfg: &Config, system: &mut dyn System, lamp_on: bool) {
    if cfg.use_matrix {
        let tail = if lamp_on { ", lamp on." } else { "." };
        system.matrix(&format!("Welcome back: spoken briefs are on again{tail}"));
    }
    if cfg.greet {
        system.announce("Welcome back.");
    }
}

/// The actions for `prev` -> `new`. Away fires from home or unknown; home only from away.
fn transition(
    cfg: &Config,
    system: &mut dyn System,
    st: &mut State,
    prev: &str,
    new: &str,
    lamp_on: bool,
) {
    if new == "away" && prev != "away" {
        on_away(cfg, system, st);
    } else if new == "home" && prev == "away" {
        on_home(cfg, system, lamp_on);
    }
    if prev == "away"
        && new != "away"
        && st
            .remove("corpus_paused_by_us")
            .is_some_and(|v| iris_pyjson::truthy(&v))
    {
        system.set_corpus_pause(false);
    }
}

/// Put the lamp on its default look unless it is already on. True when it switched it. A failure
/// is counted in `dusk_tries`; the [`DUSK_TRIES`]-th gives up for the evening.
fn dusk_light(system: &mut dyn System, st: &mut State, now: f64) -> bool {
    if system.lamp_status() == Some(true) {
        set_num(st, "dusk_lit", now);
        set_int(st, "dusk_tries", 0);
        system.log("evening lamp: already on, nothing sent");
        return false;
    }
    if system.lamp(&["preset", "default"]) {
        set_num(st, "dusk_lit", now);
        set_int(st, "dusk_tries", 0);
        return true;
    }
    let failed = tries(st) + 1;
    set_int(st, "dusk_tries", failed);
    if failed >= DUSK_TRIES {
        system.log(&format!(
            "evening lamp: gave up for this evening after {DUSK_TRIES} tries"
        ));
    }
    false
}

/// Log once a day that the evening lamp has no place to work from.
fn dusk_no_place(cfg: &Config, system: &mut dyn System, st: &mut State, now: f64) {
    let day = local(now).iso_date();
    if cfg.use_dusk
        && cfg.use_lamp
        && cfg.latlon.is_none()
        && text(st, "dusk_noplace_day") != Some(day.as_str())
    {
        set_text(st, "dusk_noplace_day", &day);
        system.log("no place set (IRIS_WEATHER_LATLON): the lamp is not switched at sunset");
    }
}

/// The phone signal (`None` for `iris-presence home`) and the automatic decision: home by hand,
/// or what the phone and his voice say.
fn automatic(
    system: &mut dyn System,
    st: &mut State,
    force_home: bool,
    now: f64,
) -> (Option<Signal>, Decision) {
    if force_home {
        set_null(st, "override");
        let mut held = st.clone();
        set_null(&mut held, "not_home_since");
        set_num(&mut held, "last_tick", now);
        return (
            None,
            (held, "home".to_owned(), "set home by hand".to_owned()),
        );
    }
    let signal = phone_signal(system, st);
    let voices = (system.last_voice(), system.last_verified_voice());
    (Some(signal), step(st, signal, voices, now, AWAY_AFTER_S))
}

/// Whether the evening lamp should be tried now, with its bookkeeping kept in `st`.
fn evening_wants(
    cfg: &Config,
    st: &mut State,
    signal: Option<Signal>,
    state: &str,
    now: f64,
    arrived: bool,
) -> bool {
    if !(cfg.use_dusk && cfg.use_lamp && cfg.latlon.is_some()) {
        return false;
    }
    dusk_wants(st, signal, state, is_dark(now, cfg.latlon), now, arrived)
}

/// Read the signals, decide, write `presence.json`, run the actions of a change. The caller
/// holds the lock. Returns the new state.
pub fn tick(
    cfg: &Config,
    system: &mut dyn System,
    force_home: bool,
    dry_run: bool,
) -> io::Result<State> {
    let mut st = state::load(cfg);
    let now = system.now();
    let (signal, (mut st, auto_state, auto_reason)) = automatic(system, &mut st, force_home, now);
    if returned(&mut st, signal, &auto_state) {
        set_null(&mut st, "override");
        system.log("override ended: the phone is back on the home LAN after an absence");
    }
    let prev = text(&st, "state").unwrap_or("unknown").to_owned();
    let (new_state, reason, note) = effective(&mut st, &auto_state, &auto_reason, now);
    if let Some(note) = note {
        system.log(&note);
    }
    set_text(&mut st, "state", &new_state);
    set_text(&mut st, "reason", &reason);
    set_text(&mut st, "auto_state", &auto_state);
    set_num(&mut st, "checked", now);
    if new_state != prev || !st.contains_key("since") {
        set_num(&mut st, "since", now);
    }
    let want = evening_wants(cfg, &mut st, signal, &new_state, now, force_home);
    if dry_run {
        return Ok(st);
    }
    dusk_no_place(cfg, system, &mut st, now);
    state::write(cfg, &st)?;
    if new_state != prev {
        system.log(&format!("presence: {prev} -> {new_state} ({reason})"));
    }
    let switched = want && dusk_light(system, &mut st, now);
    if new_state != prev {
        transition(cfg, system, &mut st, &prev, &new_state, switched);
    }
    if new_state != prev || want {
        state::write(cfg, &st)?;
    }
    Ok(st)
}
