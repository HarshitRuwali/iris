//! The end-of-day wrap, once a day at WRAP_AT, Matrix only. Counts only.

use super::summary::{journal, text, when, Config, Counts, Deps, Notice, State};
use super::today;
use serde_json::Value;

/// A wrap that is more than this late is skipped, not sent at midnight.
const WINDOW_S: f64 = 3.0 * 3600.0;

/// True from the minute `hm` for three hours, on this local day.
pub(super) fn due_at(now: f64, (hour, minute): (u32, u32)) -> bool {
    let late = when::of_day(now) - f64::from(hour * 3600 + minute * 60);
    (0.0..WINDOW_S).contains(&late)
}

fn plural(n: usize, word: &str) -> String {
    let s = if n == 1 { "" } else { "s" };
    format!("{n} {word}{s}")
}

fn compose(counts: Option<&Counts>, finished: Option<&Value>) -> String {
    let count = |key| {
        finished
            .and_then(|f| f.get(key))
            .and_then(Value::as_i64)
            .unwrap_or(0)
    };
    let (done, failed) = (count("done"), count("error"));
    let t3 = if done != 0 || failed != 0 {
        format!(" T3: {done} finished, {failed} failed.")
    } else {
        String::new()
    };
    let Some(counts) = counts else {
        return format!("Iris today: the journals could not be read, so no counts.{t3}");
    };
    let split: Vec<String> = counts
        .answers
        .iter()
        .map(|(path, n)| format!("{n} {path}"))
        .collect();
    let mut commands = plural(counts.answers.values().sum(), "command");
    if !split.is_empty() {
        commands.push_str(&format!(" ({})", split.join(", ")));
    }
    format!(
        "Iris today: {}, {commands}, {}, {}.{t3}",
        plural(counts.wakes.len(), "wake"),
        plural(counts.runs, "Hermes run"),
        plural(counts.run_failed, "failure"),
    )
}

/// The wrap as it reads now, due or not.
pub fn build(deps: &dyn Deps, state: &mut State) -> String {
    let day = today(deps);
    let counts = journal::collect(deps, &format!("{day} 00:00:00"));
    let finished = state
        .section("t3")
        .get("finished")
        .and_then(|f| f.get(&day));
    compose(counts.as_ref(), finished)
}

pub(super) fn collect(cfg: &Config, deps: &dyn Deps, state: &mut State) -> Vec<Notice> {
    let day = today(deps);
    let sent = text(state.section("wrap"), "last_day") == day;
    if sent || !due_at(deps.now(), cfg.wrap_at) {
        return Vec::new();
    }
    state
        .section("wrap")
        .insert("last_day".into(), day.clone().into());
    vec![Notice::keyed("wrap", build(deps, state), &day)]
}

/// When the next wrap is due, as `%a %H:%M`.
pub fn next_due(cfg: &Config, now: f64) -> String {
    let (hour, minute) = cfg.wrap_at;
    let t = when::at(now);
    let ahead = i64::from(f64::from(hour * 3600 + minute * 60) <= when::of_day(now));
    format!("{} {hour:02}:{minute:02}", when::name_of(t.days() + ahead))
}
