//! Counts from the listener's and the relay's journals (`iris_notify_journal.py`). Only
//! counts and numbers come out: no transcript is read or kept.

use crate::deps::Deps;
use crate::when;
use regex::Regex;
use std::collections::BTreeMap;
use std::sync::LazyLock;

const LISTEN_GREP: &str = r"WAKE |retry=[1-9]";
const RELAY_GREP: &str = r"latency:|ignored as background audio|run\.failed|run run_";

fn compile(pattern: &str) -> Regex {
    Regex::new(pattern).expect("a constant pattern")
}

static LINE: LazyLock<Regex> =
    LazyLock::new(|| compile(r"^(\d{4}-\d\d-\d\dT\S+) \S+ [^\s:]+: (.*)$"));
static CLOCK: LazyLock<Regex> = LazyLock::new(|| compile(r"^\d\d:\d\d:\d\d "));
static T: LazyLock<Regex> = LazyLock::new(|| compile(r"^t=[\d.]+ "));
static RETRY: LazyLock<Regex> = LazyLock::new(|| compile(r"\bretry=[1-9]"));
static RUN: LazyLock<Regex> = LazyLock::new(|| compile(r"^run run_\S+ \(\d+ in parallel\)"));
static PATH: LazyLock<Regex> = LazyLock::new(|| compile(r"\bpath=(\w+)"));

#[derive(Debug, Default)]
pub struct Counts {
    /// The local day of each wake.
    pub wakes: Vec<i64>,
    pub answers: BTreeMap<String, usize>,
    pub latency_lines: Vec<String>,
    pub background_drops: usize,
    pub runs: usize,
    pub run_failed: usize,
    pub asr_retries: usize,
}

/// (local day, line, message) of each journal line in short-iso text; the relay's own
/// `HH:MM:SS` prefix is dropped from the message.
fn parse(text: &str) -> impl Iterator<Item = (i64, &str, &str)> {
    iris_core::text::lines(text).into_iter().filter_map(|line| {
        let found = LINE.captures(line)?;
        let stamp = iris_host::isodate::timestamp(&found[1])?;
        let message = found.get(2)?.as_str();
        let message = CLOCK.find(message).map_or(message, |m| &message[m.end()..]);
        Some((when::at(stamp).days(), line, message))
    })
}

pub fn tally(listen: &str, relay: &str) -> Counts {
    let mut counts = Counts::default();
    for (day, _, message) in parse(listen) {
        let body = T.find(message).map_or(message, |m| &message[m.end()..]);
        if body.starts_with("WAKE ") {
            counts.wakes.push(day);
        } else if RETRY.is_match(body) {
            counts.asr_retries += 1;
        }
    }
    for (_, line, message) in parse(relay) {
        tally_relay(&mut counts, line, message);
    }
    counts
}

fn tally_relay(counts: &mut Counts, line: &str, message: &str) {
    if message.starts_with("latency: ") {
        let path = PATH
            .captures(message)
            .map_or("local".to_owned(), |c| c[1].to_owned());
        *counts.answers.entry(path).or_default() += 1;
        counts.latency_lines.push(line.to_owned());
    } else if message == "ignored as background audio" {
        counts.background_drops += 1;
    } else if message == "event run.failed" {
        counts.run_failed += 1;
    } else if RUN.is_match(message) {
        counts.runs += 1;
    }
}

/// The counts since `since` (a local "YYYY-MM-DD HH:MM:SS"); `None` when either journal
/// cannot be read.
pub fn collect(deps: &dyn Deps, since: &str) -> Option<Counts> {
    // Both are read, as the Python does, before either is judged.
    let listen = deps.journal("iris-listen", since, LISTEN_GREP);
    let relay = deps.journal("iris-voice-relay", since, RELAY_GREP);
    Some(tally(&listen?, &relay?))
}

#[cfg(test)]
mod tests {
    use super::tally;

    #[test]
    fn each_line_kind_is_counted() {
        let line = |m: &str| format!("2026-12-22T10:00:00+05:30 host unit[1]: {m}\n");
        let listen = line("t=1.5 WAKE iris") + &line("heard retry=1") + &line("retry=0");
        let relay = [
            "10:00:00 latency: first_audio=1.0 path=fast",
            "latency: local first_audio=0.4",
            "ignored as background audio",
            "event run.failed",
            "run run_ab (2 in parallel)",
        ]
        .map(line)
        .concat();
        let c = tally(&listen, &relay);
        assert_eq!((c.wakes.len(), c.asr_retries), (1, 1));
        assert_eq!((c.answers["fast"], c.answers["local"]), (1, 1));
        assert_eq!((c.background_drops, c.run_failed, c.runs), (1, 1, 1));
    }
}
