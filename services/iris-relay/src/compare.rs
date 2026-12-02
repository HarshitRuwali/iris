//! `iris-relay compare`: the shadow's lines against what the Python relay logged.
//!
//! Input is text: the shadow's lines (`shadow: session=...`, see [`crate::line`]) and the Python
//! relay's journal as `journalctl --user -u iris-voice-relay -o cat` prints it. Either text may
//! hold both kinds of line, so one combined `journalctl` run over both units works.
//!
//! # What identifies a session in the Python journal
//!
//! Nothing carries a session id. The relay's `log()` writes `HH:MM:SS <message>` and the messages
//! carry no file name. What it does carry, and what pairing uses, is:
//!
//! - the **order**: the relay takes one session at a time, oldest first, and logs the lines that
//!   open a session (the voiceprint line, then `session (N chars)` or one of its siblings) before
//!   it takes the next, so those lines come in the shadow's order;
//! - the **kind** of the opening line, which says what the relay did with the session (handled,
//!   skipped as filler, dropped, dropped in call mode, a test, unreadable). A `heard` or `armed`
//!   session that runs a local command has no opening line: only the later `local <name>` line;
//! - the lines **around** it. The relay resolves a session before it routes it, so the voiceprint
//!   line, `listener intent ignored` and `focus <subject>: <name>` come before the opening line and
//!   belong to the session after them; `local <name>`, `local: N commands in one request`, the
//!   fast tier's lines, `run ...` and `latency: ...` come after it. The later ones are written by
//!   handler threads, so one can land after the next session's lines; with the relay polling the
//!   spool every 0.1 s and a handler taking tens of milliseconds that is uncommon, and when it
//!   happens the next session may read as having a route it did not (a `differ` to look at);
//! - the **length** the opening line gives (characters for `session (N chars)`, words for the
//!   drop and filler lines) and, on a drop line, the **origin**.
//!
//! A shadow session and a journal event are paired when their kind, length and origin agree, in
//! order, with a look-ahead of a few places to step over a session one side lacks. A session the
//! relay handled as the answer to an open question has no opening line (it logs `answer yes to
//! confirm` instead), and one the voiceprint gate dropped has only the gate's line; both are
//! events of their own kind and are paired by what they have. The reliability is therefore high
//! where lengths differ and rests on order where they do not: two neighbouring sessions of the
//! same kind and length can swap if the look-ahead has to resynchronise there, and a drop the
//! shadow never saw (see the README) is a journal event with no session, reported as such.
//! The clock in the journal lines is local time at one-second resolution and is not used.
//!
//! # Older relays
//!
//! The relay on the machine may be older than this repository. A line the parser does not know is
//! counted and skipped; a field with no evidence in the journal (no voiceprint line, no `local`
//! line, no route line) is left unchecked and listed, never called a difference. A session with
//! nothing at all to compare is `cannot-compare`.

mod journal;
mod judge;

use crate::line::ShadowLine;
use journal::{read_journal, Event, Kind};
use judge::{can_pair, describe, journal_only_reason, judge, Verdict};
use std::fmt::Write as _;

/// How far ahead the pairing looks to step over a session one side does not have.
const LOOK_AHEAD: usize = 4;

/// The shadow's lines in `text`, in session order.
fn read_shadow(text: &str) -> Vec<ShadowLine> {
    let mut lines: Vec<ShadowLine> = text.lines().filter_map(ShadowLine::parse).collect();
    lines.sort_by_key(|l| l.session);
    lines.dedup_by_key(|l| l.session);
    lines
}

/// What the pairing walk found: pairs of (shadow index, event index), and the indexes of each side
/// that found no partner.
struct Pairing {
    pairs: Vec<(usize, usize)>,
    loose_shadow: Vec<usize>,
    loose_events: Vec<usize>,
}

/// The first distance within the look-ahead at which `fits` holds.
fn first_within(fits: impl Fn(usize) -> bool) -> Option<usize> {
    (1..=LOOK_AHEAD).find(|d| fits(*d))
}

/// Pair the shadow's lines with the journal's events, in order, stepping over a session that one
/// side lacks when the other side's next one is within the look-ahead.
fn pair(shadow: &[ShadowLine], events: &[Event]) -> Pairing {
    let (mut i, mut j, mut misses) = (0, 0, 0);
    let mut out = Pairing {
        pairs: Vec::new(),
        loose_shadow: Vec::new(),
        loose_events: Vec::new(),
    };
    while let (Some(s), Some(e)) = (shadow.get(i), events.get(j)) {
        if can_pair(s, e) {
            out.pairs.push((i, j));
            (i, j, misses) = (i + 1, j + 1, 0);
            continue;
        }
        let skip_events = first_within(|d| events.get(j + d).is_some_and(|e| can_pair(s, e)));
        let skip_shadow = first_within(|d| shadow.get(i + d).is_some_and(|s| can_pair(s, e)));
        match (skip_events, skip_shadow) {
            (Some(d), Some(k)) if d < k => {
                out.loose_events.extend(j..j + d);
                j += d;
            }
            (Some(_), Some(k)) | (None, Some(k)) => {
                out.loose_shadow.extend(i..i + k);
                i += k;
            }
            (Some(d), None) => {
                out.loose_events.extend(j..j + d);
                j += d;
            }
            (None, None) => {
                out.loose_shadow.push(i);
                i += 1;
                misses += 1;
                if misses >= LOOK_AHEAD {
                    out.loose_events.push(j);
                    (j, misses) = (j + 1, 0);
                }
            }
        }
    }
    out.loose_shadow.extend(i..shadow.len());
    out.loose_events.extend(j..events.len());
    out
}

/// How the sessions came out.
#[derive(Default)]
struct Tally {
    agree: usize,
    differ: usize,
    cannot: usize,
    /// Pairs whose opening line carries a length or an origin, which is the strongest evidence.
    keyed: usize,
}

/// Whether the opening line of the event carries a length (and, on a drop, an origin).
fn is_keyed(e: &Event) -> bool {
    matches!(
        e.kind,
        Some(
            Kind::Session { .. }
                | Kind::Skipped { .. }
                | Kind::Dropped { .. }
                | Kind::CallDropped { .. }
        )
    )
}

/// The report row for one paired session, counted in `tally`; `None` when only the sessions that
/// differ are wanted and this one agrees.
fn paired_row(s: &ShadowLine, e: &Event, only_differ: bool, tally: &mut Tally) -> Option<String> {
    match judge(s, e) {
        Verdict::Agree { unchecked } => {
            tally.agree += 1;
            if only_differ {
                return None;
            }
            let more = if unchecked.is_empty() {
                String::new()
            } else {
                format!(" unchecked={}", unchecked.join(","))
            };
            Some(format!("compare: session={} agree{more}", s.session))
        }
        Verdict::Differ {
            fields,
            shadow,
            python,
        } => {
            tally.differ += 1;
            Some(format!(
                "compare: session={} differ fields={} shadow=[{shadow}] python=[{python}]",
                s.session,
                fields.join(",")
            ))
        }
        Verdict::Cannot(why) => {
            tally.cannot += 1;
            Some(format!(
                "compare: session={} cannot-compare reason={why}",
                s.session
            ))
        }
    }
}

/// The report row for a shadow session with no journal event.
fn loose_row(s: &ShadowLine) -> String {
    let why = if s.route == "gone" {
        "the file vanished before the shadow read it and the journal has no matching drop"
    } else {
        "no journal event of the expected kind and length (the journal may start later, \
         end earlier, or the relay may be an older build)"
    };
    format!("compare: session={} cannot-compare reason={why}", s.session)
}

/// The rows of every session, oldest first, counted in `tally`.
fn session_rows(
    shadow: &[ShadowLine],
    events: &[Event],
    found: &Pairing,
    only_differ: bool,
    tally: &mut Tally,
) -> Vec<String> {
    let mut rows: Vec<(u64, String)> = Vec::new();
    for (si, ei) in &found.pairs {
        let (Some(s), Some(e)) = (shadow.get(*si), events.get(*ei)) else {
            continue;
        };
        tally.keyed += usize::from(is_keyed(e));
        rows.extend(paired_row(s, e, only_differ, tally).map(|row| (s.session, row)));
    }
    for s in found.loose_shadow.iter().filter_map(|si| shadow.get(*si)) {
        tally.cannot += 1;
        rows.push((s.session, loose_row(s)));
    }
    rows.sort_by_key(|(session, _)| *session);
    rows.into_iter().map(|(_, row)| row).collect()
}

/// Compare. `lines` and `journal` are the texts; either may hold the shadow's lines. The result
/// is the report. With `only_differ` the sessions that agree are left out of it.
pub fn compare(lines: &str, journal: &str, only_differ: bool) -> String {
    let mut shadow = read_shadow(lines);
    shadow.extend(read_shadow(journal));
    shadow.sort_by_key(|l| l.session);
    shadow.dedup_by_key(|l| l.session);
    let journal = read_journal(journal);
    let found = pair(&shadow, &journal.events);

    let mut tally = Tally::default();
    let rows = session_rows(&shadow, &journal.events, &found, only_differ, &mut tally);
    let mut report = String::new();
    for row in &rows {
        let _ = writeln!(report, "{row}");
    }
    for e in found
        .loose_events
        .iter()
        .filter_map(|ei| journal.events.get(*ei))
    {
        let _ = writeln!(
            report,
            "compare: journal-only event={} reason={}",
            describe(e),
            journal_only_reason(e)
        );
    }
    let _ = writeln!(
        report,
        "compare: totals sessions={} agree={} differ={} cannot-compare={} journal-only={} \
         shadow-lines={} journal-lines={} unknown-lines={} unparsed-lines={}",
        shadow.len(),
        tally.agree,
        tally.differ,
        tally.cannot,
        found.loose_events.len(),
        shadow.len(),
        journal.lines,
        journal.unknown,
        journal.unparsed
    );
    let _ = writeln!(
        report,
        "compare: pairing paired={} keyed-by-length={} (the rest are paired by kind and order)",
        found.pairs.len(),
        tally.keyed
    );
    report
}

#[cfg(test)]
mod tests;
