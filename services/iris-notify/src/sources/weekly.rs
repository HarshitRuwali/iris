//! "Iris this week", once a week at WEEKLY_AT, Matrix only. Counts and latencies only.

use super::summary::{due_at, journal, text, when, Config, Counts, Deps, Notice, State};
use iris_host::latency::first_audio_by_path;
use std::collections::BTreeMap;

const PATH_ORDER: [&str; 4] = ["local", "fast", "lookup", "hermes"];

/// The known paths that `map` has, in their order, then the others by name.
fn ordered<T>(map: &BTreeMap<String, T>) -> impl Iterator<Item = (&str, &T)> {
    PATH_ORDER
        .iter()
        .filter_map(|p| map.get_key_value(*p))
        .chain(
            map.iter()
                .filter(|(p, _)| !PATH_ORDER.contains(&p.as_str())),
        )
        .map(|(p, v)| (p.as_str(), v))
}

fn compose(counts: Option<&Counts>, first: i64) -> String {
    let head = format!(
        "Iris this week ({} to {})",
        when::long_date(first),
        when::long_date(first + 6)
    );
    let Some(counts) = counts else {
        return format!("{head}\nThe journals could not be read, so no counts.");
    };
    let days: Vec<String> = (first..first + 7)
        .map(|day| {
            let n = counts.wakes.iter().filter(|w| **w == day).count();
            format!("{} {n}", when::name_of(day))
        })
        .collect();
    let split: Vec<String> = ordered(&counts.answers)
        .map(|(p, n)| format!("{p} {n}"))
        .collect();
    let split = if split.is_empty() {
        "none".to_owned()
    } else {
        split.join(", ")
    };
    let mut out = vec![
        head,
        format!("Wakes: {} ({})", counts.wakes.len(), days.join(", ")),
        format!(
            "False wakes (dropped as background audio): {}",
            counts.background_drops
        ),
        format!(
            "Answers: {} ({split})",
            counts.answers.values().sum::<usize>()
        ),
    ];
    let latency = first_audio_by_path(counts.latency_lines.iter().map(String::as_str));
    if !latency.is_empty() {
        let parts: Vec<String> = ordered(&latency)
            .map(|(p, (_, p50, p95))| format!("{p} {p50:.1}/{p95:.1} s"))
            .collect();
        out.push(format!("First audio P50/P95: {}", parts.join(", ")));
    }
    out.push(format!("ASR retries: {}", counts.asr_retries));
    out.push(format!(
        "Failures: {} Hermes runs failed",
        counts.run_failed
    ));
    out.join("\n")
}

/// The weekly summary as it reads now, due or not.
pub fn build(deps: &dyn Deps) -> String {
    // The first of the seven days reported.
    let first = when::at(deps.now()).days() - 6;
    let since = format!("{} 00:00:00", when::iso_day(first));
    compose(journal::collect(deps, &since).as_ref(), first)
}

pub(super) fn collect(cfg: &Config, deps: &dyn Deps, state: &mut State) -> Vec<Notice> {
    let st = state.section("weekly");
    let now = deps.now();
    let t = when::at(now);
    let (weekday, hour, minute) = cfg.weekly_at;
    let week = when::iso_week(t.days());
    if text(st, "last_week") == week || t.weekday != weekday || !due_at(now, (hour, minute)) {
        return Vec::new();
    }
    st.insert("last_week".into(), week.clone().into());
    vec![Notice::keyed("weekly", build(deps), &week)]
}

/// When the next weekly summary is due, as `%a %d %b %H:%M`.
pub fn next_due(cfg: &Config, now: f64) -> String {
    let (weekday, hour, minute) = cfg.weekly_at;
    let t = when::at(now);
    let mut ahead = i64::from((weekday + 7 - t.weekday) % 7);
    if ahead == 0 && f64::from(hour * 3600 + minute * 60) <= when::of_day(now) {
        ahead = 7;
    }
    format!(
        "{} {hour:02}:{minute:02}",
        when::long_date(t.days() + ahead)
    )
}
