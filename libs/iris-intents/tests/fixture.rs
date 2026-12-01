//! The phrase tables in the fixture file `cases.json`, which the Python relay's tests read too, held
//! against the Rust grammar.

use iris_intents::{intent_names, live_prefix, match_intent, Intent};
use serde_json::Value;

const FIXTURE: &str = concat!(env!("CARGO_MANIFEST_DIR"), "/tests/fixtures/cases.json");

fn fixture() -> Value {
    let text = std::fs::read_to_string(FIXTURE).expect("the fixture file");
    serde_json::from_str(&text).expect("the fixture is JSON")
}

/// The fixture's `cases` rows of one `group`.
fn rows(group: &str) -> Vec<Value> {
    let all = fixture();
    let cases = all["cases"].as_array().expect("a cases list");
    cases
        .iter()
        .filter(|r| r["group"] == group)
        .cloned()
        .collect()
}

fn text(row: &Value) -> &str {
    row["text"].as_str().expect("a text")
}

/// The slots the fixture says were filled, as the listener's grammar lists them.
fn filled(want: &Value) -> Vec<(String, String)> {
    let mut slots: Vec<(String, String)> = want["args"]
        .as_object()
        .expect("args")
        .iter()
        .filter_map(|(k, v)| v.as_str().map(|v| (k.clone(), v.to_string())))
        .collect();
    slots.sort();
    slots
}

fn heard(intent: &Intent) -> Vec<(String, String)> {
    let mut slots: Vec<(String, String)> = intent
        .args
        .iter()
        .map(|(k, v)| (k.to_string(), v.clone()))
        .collect();
    slots.sort();
    slots
}

#[test]
fn the_fixture_names_every_intent_of_the_grammar() {
    let mut named: Vec<String> = rows("positive")
        .iter()
        .map(|r| r["want"]["name"].as_str().expect("a name").to_string())
        .collect();
    named.sort_unstable();
    named.dedup();
    let mut have: Vec<String> = intent_names().iter().map(|n| n.to_string()).collect();
    have.sort_unstable();
    assert_eq!(have, named);
}

#[test]
fn every_positive_phrase_gives_the_same_intent_and_slots() {
    let positive = rows("positive");
    assert!(positive.len() > 100, "the fixture was not read");
    for row in &positive {
        let t = text(row);
        let got = match_intent(t).unwrap_or_else(|| panic!("{t:?} gave no intent"));
        assert_eq!(
            got.name,
            row["want"]["name"].as_str().expect("a name"),
            "{t:?}"
        );
        assert_eq!(heard(&got), filled(&row["want"]), "{t:?}");
        assert!(got.complete, "{t:?} is a finished command");
        assert!(!got.fuzzy, "{t:?} is the relay's exact match");
    }
}

#[test]
fn every_negative_phrase_gives_no_intent() {
    let negative = rows("negative");
    assert!(negative.len() > 20, "the fixture was not read");
    for row in &negative {
        assert_eq!(match_intent(text(row)), None, "{:?}", text(row));
    }
}

#[test]
fn a_complete_match_is_a_live_prefix() {
    for row in rows("positive") {
        assert!(live_prefix(text(&row)), "{:?}", text(&row));
    }
}
