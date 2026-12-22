//! What a phone request said and what it was answered is never in the journal, and neither is a
//! token. The transcripts are what the Python relay did, and the Rust relay repeats them line for
//! line, so this holds for both.

use std::path::Path;

use serde_json::Value;

/// Every string of `events` under `key` that is long enough to be told from a word of the log.
fn said<'a>(events: &'a [Value], key: &str) -> Vec<&'a str> {
    let texts = events.iter().filter_map(|e| e["body"][key].as_str());
    texts.filter(|t| t.len() > 4).collect()
}

#[test]
fn no_journal_line_holds_a_transcript_a_reply_or_a_token() {
    let dir = Path::new(env!("CARGO_MANIFEST_DIR")).join("scenarios");
    let (mut scenarios, mut texts) = (0, 0);
    for entry in std::fs::read_dir(dir).expect("the scenarios") {
        let path = entry.expect("an entry").path();
        let name = path.file_name().map(|n| n.to_string_lossy().into_owned());
        let name = name.unwrap_or_default();
        if !name.starts_with("phone-") {
            continue;
        }
        let text = std::fs::read_to_string(&path).expect("a scenario");
        let scenario: Value = serde_json::from_str(&text).expect("JSON");
        let lane = |lane: &str| scenario["expect"][lane].as_array().cloned();
        let phone = lane("phone").unwrap_or_default();
        let mut private: Vec<&str> = ["transcript", "reply", "spoken"]
            .iter()
            .flat_map(|key| said(&phone, key))
            .collect();
        private.extend([
            "sandbox-phone-token",
            "sandbox-watch-token",
            "no-such-token",
        ]);
        for line in ["journal", "stderr"].iter().flat_map(|l| lane(l)).flatten() {
            let line = line.as_str().unwrap_or_default().to_string();
            for text in &private {
                assert!(!line.contains(text), "{name}: {line:?} holds {text:?}");
            }
        }
        scenarios += 1;
        texts += private.len();
    }
    assert!(
        scenarios > 0 && texts > 3 * scenarios,
        "nothing was looked at"
    );
}
