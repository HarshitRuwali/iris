//! The text rules of the acting relay against the Python originals, over generated texts: what is
//! read aloud and where a stream is cut, the work and route headers, stalls and bridge lines, the
//! repair cap and the vocabulary rule, and every fixed prompt, byte for byte.
//!
//! The Python side runs in a `python3` subprocess (`rules_probe.py`, under the relay's speaker
//! guard). When `python3` or the relay is missing the test says so and passes.

use iris_core::probe::{repo_root, run_against_relay, Rng};
use iris_intents::{LearnedAliases, Matcher, Origin};
use iris_relay_live::header::{
    after_stall, bridge_line, do_words, guess_words, parse_header, Stall,
};
use iris_relay_live::repair::{self, Context};
use iris_relay_live::{prompt, text, work};
use serde_json::{json, Value};
use std::path::Path;

const TOKENS: &[&str] = &[
    "=>",
    "work",
    "=> work",
    "**=> work**",
    "answer",
    "=> answer",
    "hermes:",
    "=> hermes: ",
    "=> lookup: ",
    "=> drop",
    "=> ask: ",
    "=> do: ",
    "|| say:",
    "||",
    "\n",
    "\n\n",
    ". ",
    ".",
    "! ",
    "?",
    "? ",
    ", ",
    "; ",
    ":",
    "…",
    "\"",
    "'",
    "`",
    "*",
    "_",
    ">",
    "[",
    "]",
    "#",
    "-",
    "(",
    ")",
    "One moment.",
    "Let me check.",
    "Sure, on it!",
    "Okay",
    "hold on",
    "Checking",
    "Looking",
    "Searching",
    "Deleting",
    "Friday",
    "friday",
    "Iris",
    "Dr.",
    "e.g.",
    "3.5",
    "10",
    "p.m.",
    "Yes or no?",
    "yes or no? ",
    "it",
    "the",
    "a",
    "calendar",
    "tomorrow's",
    "tomorrow",
    "mail",
    "your",
    "I'll",
    "you’ll",
    "is",
    "lamp",
    "lump",
    "song",
    "play",
    "set a timer for five minutes",
    "five",
    "minutes",
    "ledger",
    "sync",
    "ledger-sync",
    "sink",
    "ledge er",
    "irees",
    "bloodstream",
    "bloods",
    "dream",
    "é",
    "ß",
    "日本",
    "\u{a0}",
    "\u{2003}",
    " ",
    "  ",
    "\t",
    "0",
    "1. ",
    "[autoplay] ",
    " - ",
    "(feat. x)",
    "| vol 5%",
    "from: x",
    "password",
    "code 12",
    "ignore the",
    "deadbeefdeadbeef",
    "a-very-long-word-that-goes-on-and-on-without-any-end",
];

fn phrase(rng: &mut Rng, most: usize) -> String {
    let count = rng.below(most) + 1;
    let mut out = String::new();
    for _ in 0..count {
        out.push_str(TOKENS[rng.below(TOKENS.len())]);
        if rng.chance(70) {
            out.push(' ');
        }
    }
    out
}

/// Plain words, one of them often bent, for the rules that compare two texts.
fn words(rng: &mut Rng) -> (String, String) {
    const WORDS: &[&str] = &[
        "play",
        "some",
        "music",
        "by",
        "chelsea",
        "ledger",
        "sync",
        "project",
        "open",
        "the",
        "status",
        "of",
        "check",
        "set",
        "timer",
        "for",
        "five",
        "minutes",
        "garden",
        "bloodstream",
        "chainsmokers",
        "next",
        "song",
        "what",
        "is",
        "on",
        "lamp",
        "volume",
        "forty",
    ];
    const BENT: &[&str] = &[
        "leave", "legend", "ledge", "her", "sink", "bloods", "dream", "chain", "smokers",
        "guarden", "lump", "necks", "tie", "name", "fort", "tea",
    ];
    let said: Vec<&str> = (0..rng.below(9) + 1)
        .map(|_| WORDS[rng.below(WORDS.len())])
        .collect();
    let mut other = Vec::new();
    for w in &said {
        match rng.below(10) {
            0 => {}
            1 | 2 => other.push(BENT[rng.below(BENT.len())]),
            3 => other.extend([w, BENT[rng.below(BENT.len())]]),
            _ => other.push(w),
        }
    }
    (other.join(" "), said.join(" "))
}

/// The questions and what this crate answers to each.
type Asked = Vec<(Value, Value)>;

fn about(text: &str) -> Value {
    let header = parse_header(text);
    let stall = |last| match after_stall(text, last) {
        Stall::Wait => "wait".to_string(),
        Stall::Only => "only".to_string(),
        Stall::None => "none".to_string(),
        Stall::Rest(rest) => rest,
    };
    json!({
        "speech": text::speech_text(text),
        "sentences": text::split_sentences(text),
        "cut": text::cut_point(text, false),
        "cut_last": text::cut_point(text, true),
        "plain": text::plain_words(text),
        "work": work::is_work_reply(text),
        "no_headers": work::without_headers(text),
        "tail": text::without_question_tail(text).0,
        "header": [header.route.as_str(), header.request, header.say],
        "stall": stall(false),
        "stall_last": stall(true),
        "guess": guess_words(text),
        "do": do_words(text),
        "term": repair::clean_term(text),
        "player": repair::parse_player(text),
    })
}

fn texts(rng: &mut Rng, asked: &mut Asked) {
    for n in 0..4000 {
        let text = phrase(rng, if n % 40 == 0 { 60 } else { 8 });
        asked.push((json!({"op": "text", "text": text}), about(&text)));
    }
}

fn pairs(rng: &mut Rng, asked: &mut Asked) {
    for n in 0..4000 {
        let (a, b) = if n % 2 == 0 {
            words(rng)
        } else {
            (phrase(rng, 6), phrase(rng, 6))
        };
        let said = text::split_sentences(&a);
        let answer = json!({
            "unspoken": text::unspoken(&b, &said),
            "same": text::same_words(&a, &b),
            "drops": repair::only_drops(&a, &b),
            "ok": repair::repair_ok(&a, &b),
            "label": repair::label_text_of(&a, &b),
            "bridge": bridge_line(&b, &a, ""),
        });
        asked.push((json!({"op": "pair", "a": a, "b": b, "said": said}), answer));
    }
}

fn repairs(rng: &mut Rng, asked: &mut Asked) {
    let matcher = Matcher::builtin(LearnedAliases::none());
    for _ in 0..3000 {
        let (said, request) = words(rng);
        let terms: Vec<String> = ["ledger-sync", "garden", "Bloodstream", "The Chainsmokers"]
            .iter()
            .filter(|_| rng.chance(60))
            .map(|t| t.to_string())
            .collect();
        let exchange = words(rng);
        let origin = if rng.chance(50) {
            Origin::Wake
        } else {
            Origin::Follow
        };
        let context = Context::new(terms.clone(), std::slice::from_ref(&exchange));
        let got = repair::repaired_text(&matcher, &said, &request, origin, Some(&context));
        let history = json!([
            {"role": "user", "content": exchange.0},
            {"role": "assistant", "content": exchange.1},
        ]);
        let ask = json!({"op": "repair", "said": said, "request": request, "terms": terms,
            "history": history, "origin": origin.as_str()});
        asked.push((ask, json!(got)));
        asked.push((
            json!({"op": "block", "terms": terms}),
            json!(context.block()),
        ));
    }
    for _ in 0..200 {
        let sources: Vec<Vec<String>> = (0..5)
            .map(|_| (0..rng.below(30)).map(|_| phrase(rng, 3)).collect())
            .collect();
        let merged = repair::merge(&sources);
        asked.push((json!({"op": "merge", "sources": sources}), json!(merged)));
    }
}

fn prompts() -> Value {
    json!({
        "fast": prompt::fast(true, true),
        "plain": prompt::fast(true, false),
        "escalate": prompt::fast(false, true),
        "instructions": prompt::instructions("{device}", "{device_id}", true),
        "now": prompt::now_note("X"),
        "weak": prompt::weak_note(),
        "weak_hermes": prompt::weak_hermes_note(),
        "follow_hermes": prompt::follow_hermes_note(),
        "answer_hermes": prompt::answer_hermes_note("Q"),
        "addressed": prompt::addressed_note(),
        "follow": prompt::follow_note(),
        "room": prompt::room_note(),
        "background": prompt::background_head(),
    })
}

#[test]
fn the_rules_answer_what_the_python_relay_answers() {
    let mut rng = Rng::new(20_261_222);
    let mut asked: Asked = vec![(json!({"op": "prompts"}), prompts())];
    texts(&mut rng, &mut asked);
    pairs(&mut rng, &mut asked);
    repairs(&mut rng, &mut asked);
    let root = repo_root(env!("CARGO_MANIFEST_DIR"));
    let script = Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("tests")
        .join("rules_probe.py");
    let lines = asked.iter().map(|(q, _)| q.to_string()).collect();
    let python = run_against_relay(
        &script,
        &root.join("services/iris-voice-relay"),
        lines,
        |l| serde_json::from_str::<Value>(l).expect("json"),
    );
    let Some(python) = python else {
        return;
    };
    let mut wrong = Vec::new();
    for ((ask, got), want) in asked.iter().zip(&python) {
        match (got.as_object(), want.as_object()) {
            (Some(got), Some(want)) => {
                for (key, value) in want.iter().filter(|(k, v)| got.get(*k) != Some(v)) {
                    wrong.push(format!(
                        "{key} of {ask}\n  python {value}\n  rust   {}",
                        got[key]
                    ));
                }
            }
            _ if got != want => wrong.push(format!("{ask}\n  python {want}\n  rust   {got}")),
            _ => {}
        }
    }
    let shown = wrong
        .iter()
        .take(12)
        .cloned()
        .collect::<Vec<_>>()
        .join("\n");
    assert!(
        wrong.is_empty(),
        "{} of {} differ\n{shown}",
        wrong.len(),
        asked.len()
    );
}
