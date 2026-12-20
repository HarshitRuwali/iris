//! The decision: hysteresis over the phone signal and his voice, the override that wins over it,
//! and the evening lamp's bookkeeping. Pure apart from the state they are handed.

use crate::clock::{fmt_age, fmt_ts};
use crate::net::Signal;
use crate::state::{num, num_truthy, set_int, set_null, set_num, set_opt, text, State};
use iris_pyjson::truthy;
use serde_json::Value;

/// His voice this recently is HOME at once.
pub const HOME_VOICE_S: f64 = 600.0;
/// Off the LAN or unseen, and no voice, this long: AWAY.
pub const AWAY_AFTER_S: f64 = 3.0 * 3600.0;
/// Between two ticks; a longer gap (box off) is not counted.
pub const MAX_GAP_S: f64 = 600.0;
/// Readers ignore an "away" this old (the timer is dead).
pub const STALE_AFTER_S: f64 = 6.0 * 3600.0;
/// Off the LAN this long in a row after the evening lamp: he has left.
pub const LEFT_S: f64 = 1800.0;
/// Failed lamp switches in a row per evening before giving up.
pub const DUSK_TRIES: i64 = 5;

/// A decision: the new bookkeeping, the automatic state and why.
pub type Decision = (State, String, String);

/// Record this tick in a copy of the stored state: the tick time, the newest voice, the newest
/// speaker-verified voice and the last LAN sighting. A stretch nobody could see (an unreadable
/// signal, or more than [`MAX_GAP_S`] since the last tick) is added to the away clock's start so
/// it does not count.
pub fn observe(
    st: &State,
    signal: Signal,
    voice_ts: Option<f64>,
    verified_ts: Option<f64>,
    now: f64,
) -> State {
    let mut st = st.clone();
    let gap = num_truthy(&st, "last_tick").map_or(0.0, |last| now - last);
    if let Some(since) = num(&st, "not_home_since") {
        if signal == Signal::Error || gap > MAX_GAP_S {
            set_num(&mut st, "not_home_since", (since + gap).min(now));
        }
    }
    set_num(&mut st, "last_tick", now);
    let voice = voice_ts
        .filter(|v| *v != 0.0)
        .or_else(|| num_truthy(&st, "last_voice"));
    set_opt(&mut st, "last_voice", voice);
    let verified = verified_ts
        .filter(|v| *v != 0.0)
        .or_else(|| num_truthy(&st, "last_verified_voice"));
    set_opt(&mut st, "last_verified_voice", verified);
    let seen = if signal.is_lan() {
        Some(now)
    } else {
        num_truthy(&st, "last_seen_lan")
    };
    set_opt(&mut st, "last_seen_lan", seen);
    st
}

/// The age of his last kept voice, when there is one (a voice at time zero is none).
fn voice_age(st: &State, now: f64) -> Option<f64> {
    num_truthy(st, "last_voice").map(|v| now - v)
}

/// Why he is home right now (the phone on the LAN, or a voice kept in the last
/// [`HOME_VOICE_S`]), or `None`. While the last automatic state is away, only his
/// speaker-verified voice counts: an unscored session or local command in a quiet room may be a
/// TV at an empty home.
pub fn home_evidence(st: &State, signal: Signal, now: f64) -> Option<String> {
    match signal {
        Signal::Lan => return Some("phone answered on the home LAN".to_owned()),
        Signal::Neigh => return Some("phone's Wi-Fi address answered on the home LAN".to_owned()),
        _ => {}
    }
    let away = text(st, "auto_state") == Some("away");
    let key = if away {
        "last_verified_voice"
    } else {
        "last_voice"
    };
    let age = num_truthy(st, key).map(|v| now - v)?;
    (age <= HOME_VOICE_S).then(|| {
        let verified = if away { " (speaker-verified)" } else { "" };
        format!("his voice was kept {} ago{verified}", fmt_age(age))
    })
}

/// The automatic state kept from the last tick.
fn kept_state(st: &State) -> String {
    text(st, "auto_state").unwrap_or("unknown").to_owned()
}

/// (state, reason) for a phone that is off the LAN or unseen: away once it has been for
/// `away_s` without a break and no voice was kept for `away_s`, else the last state. Starts the
/// away clock when it is not running.
fn away_verdict(st: &mut State, signal: Signal, now: f64, away_s: f64) -> (String, String) {
    let since = num_truthy(st, "not_home_since").unwrap_or(now);
    set_num(st, "not_home_since", since);
    let seen = if signal == Signal::Off {
        "off the LAN"
    } else {
        "not answering"
    };
    let quiet = now - since;
    let age = voice_age(st, now);
    if quiet >= away_s && age.is_none_or(|a| a >= away_s) {
        let heard = match age.filter(|a| *a != 0.0) {
            Some(a) => format!("no voice for {}", fmt_age(a)),
            None => "no voice kept".to_owned(),
        };
        return (
            "away".to_owned(),
            format!("phone {seen} for {}, {heard}", fmt_age(quiet)),
        );
    }
    (
        kept_state(st),
        format!(
            "phone {seen} for {}, away after {}",
            fmt_age(quiet),
            fmt_age(away_s)
        ),
    )
}

/// One tick of the hysteresis. `st` is the stored state, `signal` the phone signal and
/// `voice_ts` the newest kept voice (epoch seconds), `verified_ts` the newest speaker-verified
/// one. Nothing is read or written here.
pub fn step(
    st: &State,
    signal: Signal,
    voices: (Option<f64>, Option<f64>),
    now: f64,
    away_s: f64,
) -> Decision {
    let mut st = observe(st, signal, voices.0, voices.1, now);
    if let Some(why) = home_evidence(&st, signal, now) {
        set_null(&mut st, "not_home_since");
        return (st, "home".to_owned(), why);
    }
    if signal == Signal::Error {
        let kept = kept_state(&st);
        let reason = format!("phone signal unreadable, keeping {kept}");
        return (st, kept, reason);
    }
    let (state, reason) = away_verdict(&mut st, signal, now, away_s);
    (st, state, reason)
}

/// The override object of a state, when there is a live (non-empty) one.
pub fn live_override(st: &State) -> Option<&serde_json::Map<String, Value>> {
    st.get("override")
        .and_then(Value::as_object)
        .filter(|o| !o.is_empty())
}

/// Whether an away override has just ended by his return: the signals said away under it at
/// some point (recorded as the override's `left`), and now the phone answers on the LAN. A phone
/// that stayed on the LAN the whole time never left, so the override holds; a voice alone is
/// not a return (it may not be his). Marks `left` on the override in `st`; the caller clears it.
pub fn returned(st: &mut State, signal: Option<Signal>, auto_state: &str) -> bool {
    let Some(Value::Object(ov)) = st
        .get_mut("override")
        .filter(|o| o.as_object().is_some_and(|m| !m.is_empty()))
    else {
        return false;
    };
    if ov.get("state").and_then(Value::as_str) != Some("away") {
        return false;
    }
    if auto_state == "away" {
        ov.insert("left".to_owned(), Value::Bool(true));
        return false;
    }
    ov.get("left").is_some_and(truthy) && signal.is_some_and(Signal::is_lan)
}

/// The override while it lasts, else the automatic decision. Clears an expired override and
/// returns the line to log for it.
pub fn effective(
    st: &mut State,
    auto_state: &str,
    auto_reason: &str,
    now: f64,
) -> (String, String, Option<String>) {
    let Some(ov) = live_override(st) else {
        return (auto_state.to_owned(), auto_reason.to_owned(), None);
    };
    let until = ov.get("until").and_then(Value::as_f64);
    let state = ov
        .get("state")
        .and_then(Value::as_str)
        .unwrap_or("away")
        .to_owned();
    if until.is_none_or(|u| now < u) {
        let ends = match until.filter(|u| *u != 0.0) {
            Some(u) => format!("until {}", fmt_ts(Some(u))),
            None => "until cleared".to_owned(),
        };
        let reason = format!("manual override {ends} (signals say {auto_state}: {auto_reason})");
        return (state, reason, None);
    }
    let note = format!("override expired ({state} until {})", fmt_ts(until));
    set_null(st, "override");
    (auto_state.to_owned(), auto_reason.to_owned(), Some(note))
}

/// Whether the evening lamp should be tried now. Keeps its bookkeeping in `st`: `dusk_lit` (epoch
/// when the lamp was lit or found on, null when not yet this evening), `dusk_tries` (failed
/// switches in a row) and `dusk_off_since` (start of the phone's current run of `off`, kept only
/// once the evening is done). `signal` is `None` for `iris-presence home`, which is `arrived`.
pub fn dusk_wants(
    st: &mut State,
    signal: Option<Signal>,
    state: &str,
    dark: bool,
    now: f64,
    arrived: bool,
) -> bool {
    if !dark || arrived {
        reset_evening(st);
        set_null(st, "dusk_off_since");
        return dark && state != "away";
    }
    let mut since = num(st, "dusk_off_since");
    if since.is_some_and(|s| now - s >= LEFT_S) {
        reset_evening(st);
        since = None;
    }
    let done = !st.get("dusk_lit").is_none_or(Value::is_null) || tries(st) >= DUSK_TRIES;
    if signal == Some(Signal::Off) && done {
        since = since.filter(|s| *s != 0.0).or(Some(now));
    } else if signal != Some(Signal::Error) {
        since = None; // `unseen` and `error` never count as having left
    }
    set_opt(st, "dusk_off_since", since);
    signal.is_some_and(Signal::is_lan)
        && state != "away"
        && st.get("dusk_lit").is_none_or(Value::is_null)
        && tries(st) < DUSK_TRIES
}

/// The evening starts fresh: not lit, no failed tries.
fn reset_evening(st: &mut State) {
    set_null(st, "dusk_lit");
    set_int(st, "dusk_tries", 0);
}

/// The failed lamp switches in a row.
pub fn tries(st: &State) -> i64 {
    st.get("dusk_tries").and_then(Value::as_i64).unwrap_or(0)
}

#[cfg(test)]
mod tests {
    use super::{dusk_wants, observe};
    use crate::net::Signal;
    use crate::state::{num, set_num, State};

    #[test]
    fn a_stretch_longer_than_ten_minutes_between_ticks_is_not_counted() {
        for (gap, moved) in [(600.0, false), (601.0, true)] {
            let mut st = State::new();
            set_num(&mut st, "last_tick", 1000.0);
            set_num(&mut st, "not_home_since", 500.0);
            let seen = observe(&st, Signal::Off, None, None, 1000.0 + gap);
            assert_eq!(
                num(&seen, "not_home_since") == Some(500.0 + gap),
                moved,
                "{gap}"
            );
        }
    }

    #[test]
    fn home_by_hand_after_dark_wants_the_lamp_unless_the_state_is_away() {
        for (state, want) in [("home", true), ("away", false)] {
            assert_eq!(
                dusk_wants(&mut State::new(), None, state, true, 5.0, true),
                want,
                "{state}"
            );
        }
    }
}
