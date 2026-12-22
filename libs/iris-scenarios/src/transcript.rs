//! The transcript: what a scenario expects and what the relay did, as lanes of events.
//!
//! A transcript maps a lane name to the events recorded on it, in order. The order *within* a
//! lane is part of the contract (the poster thread posts to the room in order, the speaker plays
//! in order, one run's requests follow each other); the order *between* lanes is not, because the
//! relay's threads race (a post and a spoken reply have no order). Comparing lane by lane keeps a
//! scenario true for any implementation of the relay and on a busy machine. A scenario can also
//! list lanes whose events it compares as a multiset (`unordered`), for lanes written by several
//! threads at once.
//!
//! The expected transcript is stored in the scenario file as an object, lane to array, one
//! event per line, which is what [`Transcript::render`] writes and [`splice_expect`] puts at the
//! end of the file.

use std::collections::BTreeMap;

use serde_json::Value;

use crate::error::{Error, Result};
use crate::jv::as_obj;
use crate::recorder::Event;

/// Common lines kept on each side of a difference in a diff.
const CONTEXT: usize = 2;

/// Lane to events.
#[derive(Clone, Debug, Default, PartialEq)]
pub struct Transcript {
    /// The lanes.
    pub lanes: BTreeMap<String, Vec<Value>>,
}

impl Transcript {
    /// The transcript of `events`: each lane's events in arrival order.
    pub fn from_events(events: &[Event]) -> Transcript {
        let mut lanes: BTreeMap<String, Vec<Value>> = BTreeMap::new();
        for event in events {
            lanes
                .entry(event.lane.clone())
                .or_default()
                .push(event.data.clone());
        }
        Transcript { lanes }
    }

    /// Read a transcript from the `expect` object of a scenario.
    pub fn parse(value: &Value) -> Result<Transcript> {
        let map = as_obj(value, "expect")?;
        let mut lanes = BTreeMap::new();
        for (lane, events) in map {
            let list = events
                .as_array()
                .ok_or_else(|| Error::new(format!("expect.{lane}: expected an array of events")))?;
            lanes.insert(lane.clone(), list.clone());
        }
        Ok(Transcript { lanes })
    }

    /// The transcript as the text of an `expect` value, to sit at a two-space indent.
    pub fn render(&self) -> String {
        if self.lanes.is_empty() {
            return "{}".to_string();
        }
        let lanes: Vec<String> = self
            .lanes
            .iter()
            .map(|(lane, events)| {
                let lines: Vec<String> = events.iter().map(|e| format!("      {e}")).collect();
                format!(
                    "    {}: [\n{}\n    ]",
                    Value::String(lane.clone()),
                    lines.join(",\n")
                )
            })
            .collect();
        format!("{{\n{}\n  }}", lanes.join(",\n"))
    }

    /// A readable account of how `actual` differs from this (the expected transcript), or
    /// `None` when they agree. Lanes in `unordered` are compared as multisets.
    pub fn diff(&self, actual: &Transcript, unordered: &[String]) -> Option<String> {
        let mut names: Vec<&String> = self.lanes.keys().chain(actual.lanes.keys()).collect();
        names.sort();
        names.dedup();
        let mut out = Vec::new();
        for lane in names {
            let want = lines_of(self.lanes.get(lane), unordered.contains(lane));
            let got = lines_of(actual.lanes.get(lane), unordered.contains(lane));
            if want != got {
                out.push(format!(
                    "lane {lane}: expected {} event(s), got {}",
                    want.len(),
                    got.len()
                ));
                out.extend(line_diff(&want, &got));
            }
        }
        (!out.is_empty()).then(|| out.join("\n"))
    }
}

/// The lane's events as compact lines, sorted when the lane is compared as a multiset.
fn lines_of(events: Option<&Vec<Value>>, sorted: bool) -> Vec<String> {
    let mut lines: Vec<String> =
        events.map_or_else(Vec::new, |e| e.iter().map(Value::to_string).collect());
    if sorted {
        lines.sort();
    }
    lines
}

/// A line diff of `want` against `got`: ` ` common, `-` expected only, `+` actual only, with
/// long common stretches elided.
fn line_diff(want: &[String], got: &[String]) -> Vec<String> {
    let n = want.len();
    let m = got.len();
    let mut lcs = vec![vec![0usize; m + 1]; n + 1];
    for i in (0..n).rev() {
        for j in (0..m).rev() {
            lcs[i][j] = if want[i] == got[j] {
                lcs[i + 1][j + 1] + 1
            } else {
                lcs[i + 1][j].max(lcs[i][j + 1])
            };
        }
    }
    let mut marked: Vec<(char, &str)> = Vec::new();
    let (mut i, mut j) = (0, 0);
    while i < n || j < m {
        if i < n && j < m && want[i] == got[j] {
            marked.push((' ', &want[i]));
            i += 1;
            j += 1;
        } else if j < m && (i == n || lcs[i][j + 1] >= lcs[i + 1][j]) {
            marked.push(('+', &got[j]));
            j += 1;
        } else {
            marked.push(('-', &want[i]));
            i += 1;
        }
    }
    elide(&marked)
}

/// Keep the changed lines and [`CONTEXT`] common lines around them.
fn elide(marked: &[(char, &str)]) -> Vec<String> {
    let changed: Vec<usize> = marked
        .iter()
        .enumerate()
        .filter(|(_, (c, _))| *c != ' ')
        .map(|(i, _)| i)
        .collect();
    let mut out = Vec::new();
    let mut skipped = false;
    for (i, (mark, line)) in marked.iter().enumerate() {
        let near = changed.iter().any(|&c| i.abs_diff(c) <= CONTEXT);
        if near {
            out.push(format!("  {mark} {line}"));
            skipped = false;
        } else if !skipped {
            out.push("    ...".to_string());
            skipped = true;
        }
    }
    out
}

/// `text` (a scenario file) with its `expect` block replaced by `block` (see
/// [`Transcript::render`]). The block goes last: a file without one gets it before the final
/// brace.
pub fn splice_expect(text: &str, block: &str) -> Result<String> {
    let head = match text.rfind("\n  \"expect\":") {
        Some(i) => text[..i].to_string(),
        None => {
            let end = text
                .rfind('}')
                .ok_or_else(|| Error::new("the scenario file has no closing brace"))?;
            let trimmed = text[..end].trim_end();
            if trimmed.ends_with('{') || trimmed.ends_with(',') {
                trimmed.to_string()
            } else {
                format!("{trimmed},")
            }
        }
    };
    Ok(format!("{head}\n  \"expect\": {block}\n}}\n"))
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;
    use std::time::Instant;

    fn ev(lane: &str, data: Value) -> Event {
        Event {
            seq: 1,
            lane: lane.to_string(),
            data,
            at: Instant::now(),
        }
    }

    #[test]
    fn events_group_by_lane_keeping_order() {
        let t = Transcript::from_events(&[ev("a", json!(1)), ev("b", json!(2)), ev("a", json!(3))]);
        assert_eq!(t.lanes["a"], vec![json!(1), json!(3)]);
        assert_eq!(t.lanes["b"], vec![json!(2)]);
    }

    #[test]
    fn render_then_parse_gives_the_same_transcript() {
        let t = Transcript::from_events(&[
            ev("audio", json!({"say": "Hello."})),
            ev("matrix", json!({"text": "Iris: hi", "to": "m"})),
        ]);
        let text = format!("{{\"expect\": {}}}", t.render());
        let parsed: Value = serde_json::from_str(&text).unwrap();
        assert_eq!(Transcript::parse(&parsed["expect"]).unwrap(), t);
    }

    #[test]
    fn a_difference_shows_expected_and_actual_lines_with_context() {
        let want = Transcript::from_events(&[
            ev("l", json!("a")),
            ev("l", json!("b")),
            ev("l", json!("c")),
        ]);
        let got = Transcript::from_events(&[
            ev("l", json!("a")),
            ev("l", json!("x")),
            ev("l", json!("c")),
        ]);
        let diff = want.diff(&got, &[]).unwrap();
        assert!(diff.contains("lane l: expected 3 event(s), got 3"));
        assert!(diff.contains("  - \"b\""));
        assert!(diff.contains("  + \"x\""));
        assert!(want.diff(&want, &[]).is_none());
    }

    #[test]
    fn a_missing_lane_is_a_difference_and_unordered_lanes_ignore_order() {
        let want = Transcript::from_events(&[ev("l", json!("a")), ev("l", json!("b"))]);
        let swapped = Transcript::from_events(&[ev("l", json!("b")), ev("l", json!("a"))]);
        assert!(want.diff(&swapped, &[]).is_some());
        assert!(want.diff(&swapped, &["l".to_string()]).is_none());
        assert!(want
            .diff(&Transcript::default(), &[])
            .unwrap()
            .contains("got 0"));
    }

    #[test]
    fn a_line_written_twice_is_a_difference_in_an_unordered_lane_too() {
        let once = Transcript::from_events(&[ev("l", json!("a")), ev("l", json!("b"))]);
        let twice = Transcript::from_events(&[
            ev("l", json!("a")),
            ev("l", json!("b")),
            ev("l", json!("a")),
        ]);
        let any = ["l".to_string()];
        let diff = once.diff(&twice, &any).unwrap();
        assert!(diff.contains("lane l: expected 2 event(s), got 3"));
        assert!(twice.diff(&once, &any).is_some());
    }

    #[test]
    fn long_common_stretches_are_elided() {
        let many: Vec<Event> = (0..12).map(|i| ev("l", json!(i))).collect();
        let mut other = many.clone();
        other.push(ev("l", json!("extra")));
        let diff = Transcript::from_events(&many)
            .diff(&Transcript::from_events(&other), &[])
            .unwrap();
        assert!(diff.contains("..."));
        assert!(diff.contains("+ \"extra\""));
    }

    #[test]
    fn splicing_replaces_the_last_expect_block_or_adds_one() {
        let with = "{\n  \"about\": \"x\",\n  \"expect\": {}\n}\n";
        assert_eq!(
            splice_expect(with, "{\n    \"a\": []\n  }").unwrap(),
            "{\n  \"about\": \"x\",\n  \"expect\": {\n    \"a\": []\n  }\n}\n"
        );
        let without = "{\n  \"about\": \"x\"\n}\n";
        let out = splice_expect(without, "{}").unwrap();
        assert!(out.contains("\"about\": \"x\",\n  \"expect\": {}\n}"));
        assert!(serde_json::from_str::<Value>(&out).is_ok());
    }
}
