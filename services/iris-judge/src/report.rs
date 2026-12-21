//! `iris-judge report`: counts per day and mode from the log and the relay's outcomes, with no
//! transcripts.

use std::collections::{BTreeMap, HashMap};
use std::path::Path;

use iris_core::paths::Env;
use serde_json::Value;

use crate::bench::{cell, markdown_table, percentile};
use crate::config::Paths;
use crate::files::read_jsonl;
use crate::pyfmt::{complain, os_error};
use crate::time::{local_date, now_ms, Date};

const HEADER: [&str; 17] = [
    "day",
    "mode",
    "candidates",
    "sent",
    "yes",
    "spooled",
    "late",
    "errors",
    "shed",
    "superseded",
    "convo",
    "p50 s",
    "p95 s",
    "voiceprint-dropped",
    "ignored",
    "handled",
    "no outcome yet",
];
const COLUMNS: [&str; 9] = [
    "candidates",
    "sent",
    "yes",
    "spooled",
    "late",
    "error",
    "shed",
    "superseded",
    "convo",
];
const OUTCOMES: [&str; 3] = ["voiceprint-dropped", "ignored", "handled"];

#[derive(Default, Clone)]
struct Stats {
    counts: BTreeMap<String, u64>,
    latencies: Vec<f64>,
}

impl Stats {
    fn add(&mut self, name: &str, by: bool) {
        *self.counts.entry(name.to_string()).or_default() += u64::from(by);
    }

    fn get(&self, name: &str) -> String {
        self.counts.get(name).copied().unwrap_or(0).to_string()
    }

    fn row(&self, labels: &[&str]) -> Vec<String> {
        let mut row: Vec<String> = labels.iter().map(|l| (*l).to_string()).collect();
        row.extend(COLUMNS.iter().map(|name| self.get(name)));
        row.push(cell(percentile(&self.latencies, 50)));
        row.push(cell(percentile(&self.latencies, 95)));
        row.extend(OUTCOMES.iter().map(|o| self.get(&format!("out-{o}"))));
        row.push(self.get("out-none"));
        row
    }
}

type Outcomes<'a> = HashMap<i64, Vec<&'a str>>;

fn truthy(row: &Value, name: &str) -> bool {
    row.get(name).is_some_and(iris_pyjson::truthy)
}

fn count(stats: &mut Stats, row: &Value, heard: i64, outcomes: &Outcomes) {
    stats.add("candidates", true);
    stats.add("sent", truthy(row, "sent"));
    if let Some(verdict) = row.get("verdict").and_then(Value::as_str) {
        stats.add(verdict, true);
    }
    stats.add("spooled", truthy(row, "spooled"));
    stats.add("convo", row.get("convo") == Some(&Value::Bool(true)));
    if let Some(latency) = row.get("latency_s").and_then(Value::as_f64) {
        if truthy(row, "sent") {
            stats.latencies.push(latency);
        }
    }
    if truthy(row, "spooled") {
        let found = outcomes.get(&heard);
        for name in OUTCOMES {
            let hit = found.is_some_and(|f| f.contains(&name));
            stats.add(&format!("out-{name}"), hit);
        }
        stats.add("out-none", found.is_none());
    }
}

/// Counters per (local day, mode).
fn summarise(rows: &[Value], outcomes: &[Value]) -> BTreeMap<(String, String), Stats> {
    let mut by_heard: Outcomes = HashMap::new();
    for outcome in outcomes {
        if let Some(heard) = outcome.get("heard_ms").and_then(Value::as_i64) {
            let what = outcome.get("outcome").and_then(Value::as_str);
            by_heard.entry(heard).or_default().push(what.unwrap_or(""));
        }
    }
    let mut stats: BTreeMap<(String, String), Stats> = BTreeMap::new();
    for row in rows {
        let Some(heard) = row.get("heard_ms").and_then(Value::as_i64) else {
            continue;
        };
        let mode = match row.get("mode") {
            Some(Value::String(mode)) => mode.clone(),
            Some(Value::Null) | None => "None".into(),
            Some(other) => other.to_string(),
        };
        let day = local_date(heard.div_euclid(1000)).iso();
        count(stats.entry((day, mode)).or_default(), row, heard, &by_heard);
    }
    stats
}

/// The markdown report over the `days` local days up to `today`.
pub fn build(rows: &[Value], outcomes: &[Value], days: i64, today: Date) -> String {
    let stats = summarise(rows, outcomes);
    let oldest = today.iso_days_before(days.max(1) - 1);
    let shown: Vec<_> = stats.iter().filter(|(k, _)| k.0 >= oldest).collect();
    let mut totals: BTreeMap<&str, Stats> = BTreeMap::new();
    for ((_, mode), s) in &shown {
        let total = totals.entry(mode).or_default();
        for (name, value) in &s.counts {
            *total.counts.entry(name.clone()).or_default() += value;
        }
        total.latencies.extend(&s.latencies);
    }
    let mut out = vec![
        format!("# iris-judge report, {oldest} to {}", today.iso()),
        String::new(),
        "`candidates` are utterances the rule ignored; `sent` went to the model; `late` is a yes \
         that came too late; `shed` was over the rate cap or the queue; `superseded` was a yes \
         the relay no longer needed; `convo` counts the candidates said while he was talking with \
         Iris (they are sent in every mode but `off`);"
            .to_string(),
        "the outcomes are what the relay did with the spooled ones.".to_string(),
        String::new(),
        "## By day".to_string(),
        String::new(),
    ];
    let by_day: Vec<Vec<String>> = shown.iter().map(|((d, m), s)| s.row(&[d, m])).collect();
    out.push(if by_day.is_empty() {
        "No data.".to_string()
    } else {
        markdown_table(&HEADER, &by_day)
    });
    out.extend([
        String::new(),
        "## Totals by mode".to_string(),
        String::new(),
    ]);
    let rows: Vec<Vec<String>> = totals.iter().map(|(m, t)| t.row(&[m])).collect();
    out.push(if rows.is_empty() {
        "No data.".to_string()
    } else {
        let header: Vec<&str> = HEADER.iter().skip(1).copied().collect();
        markdown_table(&header, &rows)
    });
    out.join("\n") + "\n"
}

/// Write `text` beside `out` and move it into place.
fn write_report(out: &str, text: &str) -> std::io::Result<()> {
    let tmp = format!("{out}.{}.tmp", std::process::id());
    std::fs::write(&tmp, text)?;
    std::fs::rename(&tmp, out)
}

/// The exit code.
pub fn run(env: &Env, days: i64, out: &str) -> u8 {
    let judge = Paths::from_env(env).judge;
    let text = build(
        &read_jsonl(&judge.join("log.jsonl")),
        &read_jsonl(&judge.join("outcomes.jsonl")),
        days,
        local_date(now_ms() / 1000),
    );
    if out.is_empty() {
        use std::io::Write;
        let _ = std::io::stdout().lock().write_all(text.as_bytes());
        return 0;
    }
    match write_report(out, &text) {
        Ok(()) => 0,
        Err(e) => {
            complain(&os_error(&e, Path::new(out)));
            1
        }
    }
}
