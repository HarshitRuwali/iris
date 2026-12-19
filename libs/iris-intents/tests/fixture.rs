//! The phrase tables in the fixture file `cases.json`, which the Python relay's tests read too, held
//! against the Rust grammar.

use iris_intents::{
    intent_names, live_prefix, match_intent, normalize, EarlyIntent, Intent, LearnedAliases,
    Matcher, Origin, Subject,
};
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

fn heard(intent: &EarlyIntent) -> Vec<(String, String)> {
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

fn matcher() -> Matcher {
    Matcher::builtin(LearnedAliases::none())
}

/// An intent as the fixture writes it: its name and every argument, `null` for a group that
/// took no part.
fn as_fixture(intent: &Intent) -> Value {
    let args: serde_json::Map<String, Value> = intent
        .args
        .iter()
        .map(|(k, v)| {
            (
                k.to_string(),
                v.as_ref().map_or(Value::Null, |s| Value::from(s.as_str())),
            )
        })
        .collect();
    serde_json::json!({"name": intent.name, "args": args})
}

#[test]
fn every_row_of_the_fixture_gets_the_relays_answer() {
    let all = fixture();
    let cases = all["cases"].as_array().expect("a cases list");
    assert!(cases.len() > 300, "the fixture was not read");
    let m = matcher();
    for row in cases {
        let origin = Origin::parse(row["origin"].as_str().unwrap_or("wake")).expect("an origin");
        let playing = row["playing"].as_bool().unwrap_or(false);
        let got = m.matches(text(row), origin, playing);
        let got = got.as_ref().map_or(Value::Null, as_fixture);
        assert_eq!(got, row["want"], "{row}");
    }
}

#[test]
fn the_aliases_of_the_fixture_are_applied_to_the_normalised_text() {
    let all = fixture();
    let rows = all["aliases"].as_array().expect("an aliases list");
    assert!(!rows.is_empty(), "the fixture was not read");
    let m = matcher();
    for row in rows {
        let said = m.alias(&normalize(text(row)));
        assert_eq!(said, row["want"].as_str().expect("a want"), "{row}");
    }
}

#[test]
fn the_heard_rows_of_the_fixture_run_or_are_dropped() {
    let all = fixture();
    let rows = all["heard"].as_array().expect("a heard list");
    assert!(!rows.is_empty(), "the fixture was not read");
    assert!(
        rows.iter().any(|r| r["playing"] == true),
        "the bent rows were not read"
    );
    let m = matcher();
    for row in rows {
        let playing = row["playing"].as_bool().unwrap_or(false);
        let got = m.heard_command(text(row), playing, false);
        assert_eq!(got.is_some(), row["runs"].as_bool().expect("runs"), "{row}");
        if let (Some(got), Some(name)) = (&got, row["name"].as_str()) {
            assert_eq!(got.name, name, "{row}");
        }
    }
}

#[test]
fn the_context_rows_of_the_fixture_get_the_relays_follow_up() {
    let all = fixture();
    let rows = all["context"].as_array().expect("a context list");
    assert!(rows.len() > 4, "the fixture was not read");
    let m = matcher();
    for row in rows {
        let origin = Origin::parse(row["origin"].as_str().unwrap_or("wake")).expect("an origin");
        let subject = row["subject"].as_str().and_then(Subject::parse);
        let party = row["lamp_party"].as_bool().unwrap_or(false);
        let got = m.context_match(
            text(row),
            origin,
            subject.expect("a subject"),
            party,
            row["last_step"].as_str(),
        );
        let got = got.as_ref().map_or(Value::Null, as_fixture);
        assert_eq!(got, row["want"], "{row}");
    }
}
