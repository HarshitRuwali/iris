//! The relay's small text rules, written again in Rust, against the Python originals.
//!
//! `split_compound` (a regex in Python, matched by hand here), `COMPOUND_WORD`, `skip_slip`,
//! `plain_words`, `classify_yes_no`, the word count and the filler check run over a few thousand
//! texts, the Python ones in a `python3` subprocess (`phrases_probe.py`, under the relay's speaker
//! guard). The texts are generated from a fixed seed: phrases of the shared fixture, and random
//! strings of the words and marks the rules look at (the joining words in each case, commas and
//! semicolons with and without spaces, tabs and non-breaking spaces, "skip" and what it sounds
//! like, yes and no and their fillers, apostrophes, digits, non-ASCII letters).
//!
//! When `python3` or the relay is missing the test says so and passes.

use iris_core::probe::{repo_root, run_against_relay, Rng};
use iris_relay::phrases::{
    classify_yes_no, filler_words, has_compound_word, is_filler_only, plain_words, skip_slip,
    split_compound, word_count,
};
use serde_json::{json, Value};
use std::path::PathBuf;

fn root() -> PathBuf {
    repo_root(env!("CARGO_MANIFEST_DIR"))
}

/// The words and marks the rules look at.
const TOKENS: &[&str] = &[
    "and",
    "AND",
    "And",
    "then",
    "Then",
    "also",
    "plus",
    "and then",
    "and also",
    ",",
    ";",
    ",,",
    ".",
    "!",
    "?",
    "skip",
    "Skip",
    "ski",
    "skit",
    "skid",
    "skim",
    "skin",
    "spin",
    "scoop",
    "skoop",
    "song",
    "songs",
    "track",
    "this",
    "that",
    "it",
    "soul",
    "sole",
    "the",
    "a",
    "lamp",
    "next",
    "pause",
    "play",
    "music",
    "yes",
    "yeah",
    "no",
    "nope",
    "stop",
    "wait",
    "don't",
    "dont",
    "do not",
    "never",
    "mind",
    "okay",
    "ok",
    "um",
    "uh",
    "so",
    "well",
    "hmm",
    "sure",
    "go",
    "ahead",
    "do",
    "Iris",
    "andthen",
    "thenx",
    "band",
    "hand",
    "caf\u{e9}",
    "\u{4e2d}\u{6587}",
    "it\u{2019}s",
    "\u{ff}",
    "123",
    "4_5",
    "_",
    "-",
    "'",
    "\"",
    "\u{a0}",
    "\u{2003}",
];
const GAPS: &[&str] = &[
    " ", " ", " ", "  ", "", "\t", "\u{a0}", " , ", ", ", " ,", ";", " ; ", "\n",
];

/// The phrases of the shared fixture.
fn fixture_texts() -> Vec<String> {
    let fixture = root()
        .join("libs")
        .join("iris-intents")
        .join("tests")
        .join("fixtures")
        .join("cases.json");
    let Ok(raw) = std::fs::read_to_string(fixture) else {
        return Vec::new();
    };
    let Ok(value) = serde_json::from_str::<Value>(&raw) else {
        return Vec::new();
    };
    ["cases", "heard", "context"]
        .iter()
        .flat_map(|table| value[*table].as_array().into_iter().flatten())
        .filter_map(|row| row["text"].as_str().map(str::to_string))
        .collect()
}

/// One random text of the tokens and gaps the rules look at.
fn random_text(rng: &mut Rng) -> String {
    let count = rng.below(9) + 1;
    let mut text = String::new();
    for i in 0..count {
        text.push_str(TOKENS[rng.below(TOKENS.len())]);
        if i + 1 < count || rng.chance(20) {
            text.push_str(GAPS[rng.below(GAPS.len())]);
        }
    }
    if rng.chance(15) {
        text.insert_str(0, GAPS[rng.below(GAPS.len())]);
    }
    text
}

fn texts() -> Vec<String> {
    let mut all = fixture_texts();
    let mut rng = Rng::new(0x1234_5678_9abc_def1);
    all.extend((0..6000).map(|_| random_text(&mut rng)));
    all.extend(
        [
            "",
            " ",
            "and",
            "and and",
            ", ,",
            "a,b,c,d",
            "a and b and c",
            "a and b and c and d",
        ]
        .map(String::from),
    );
    all
}

#[test]
fn the_text_rules_answer_as_the_python_ones_do() {
    let relay = root().join("services").join("iris-voice-relay");
    let probe = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("tests")
        .join("phrases_probe.py");
    let texts = texts();
    let lines = texts.iter().map(|t| json!(t).to_string()).collect();
    let Some(answers) = run_against_relay(&probe, &relay, lines, |line| {
        serde_json::from_str::<Value>(line).expect("a json line")
    }) else {
        return;
    };
    assert!(texts.len() > 6000);
    let mut wrong: Vec<String> = Vec::new();
    for (text, py) in texts.iter().zip(&answers) {
        let words = filler_words(text);
        let ours = json!({
            "compound": split_compound(text),
            "compound_word": has_compound_word(text),
            "skip_slip": skip_slip(text),
            "plain_words": plain_words(text),
            "yes_no": classify_yes_no(text).map(|a| a.as_str()),
            "words": word_count(text),
            "filler_only": is_filler_only(&words),
            "filler_words": words.len(),
        });
        if ours != *py {
            let differing: Vec<&str> = ours
                .as_object()
                .into_iter()
                .flatten()
                .filter(|(k, v)| py[k.as_str()] != **v)
                .map(|(k, _)| k.as_str())
                .collect();
            wrong.push(format!(
                "{text:?}: {differing:?}\n  python {py}\n  rust   {ours}"
            ));
        }
    }
    assert!(
        wrong.is_empty(),
        "{} of {} texts are read differently, first:\n{}",
        wrong.len(),
        texts.len(),
        wrong.iter().take(4).cloned().collect::<Vec<_>>().join("\n")
    );
}
