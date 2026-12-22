//! What was said in the room just before a request, for one that points back at it ("remind me of
//! that"): the listener's room directory, one json per utterance. Data for Hermes, never logged.

use std::path::Path;

use iris_core::date::civil_from_days;
use serde_json::Value;

use crate::clock::{log, strftime};
use crate::config::Stores;
use crate::prompt;
use crate::request::Req;
use crate::rx;
use crate::text::{clip, has, squash};

/// A file is named a little after its speech ended.
const LATE_MS: i64 = 60_000;
/// An utterance this close to the request's, with the same words, is the request.
const OWN_MS: i64 = 1000;
const DAY_MS: i64 = 86_400_000;

/// `text` on one line without what could close a note or add to it.
pub fn flat(text: &str) -> String {
    let plain: String = text
        .chars()
        .map(|c| if "[]\"\r\n".contains(c) { ' ' } else { c })
        .collect();
    squash(&plain)
}

fn points_back(text: &str) -> bool {
    let words = rx!(concat!(
        r"(?i)\b(?:that|this|it|those|these|them|earlier|before|again|said|just now|just say|",
        r"what i said|what he said|what she said|the last thing|remind me)\b"
    ));
    has(words, text)
}

/// When one utterance was heard and its words; none for her own voice or a file without words.
fn entry(path: &Path, ms: i64) -> Option<(i64, String)> {
    let data = std::fs::read_to_string(path).ok();
    let data: Value = serde_json::from_str(&data.unwrap_or_default()).ok()?;
    if data.get("speaking") == Some(&Value::Bool(true)) {
        return None;
    }
    let text = flat(data.get("text")?.as_str()?);
    let heard = data.get("heard_ms").and_then(Value::as_i64).unwrap_or(ms);
    (!text.is_empty()).then_some((heard, text))
}

/// What was said before `heard`, oldest first.
fn lines(stores: &Stores, root: &Path, req: &Req, heard: i64) -> Vec<(i64, String)> {
    let low = heard - (stores.room_context_s * 1000.0) as i64;
    let own = flat(&req.text);
    let mut found = Vec::new();
    for day in low.div_euclid(DAY_MS)..=(heard + LATE_MS - 1).div_euclid(DAY_MS) {
        let (year, month, date) = civil_from_days(day);
        let name = format!("{year:04}-{month:02}-{date:02}");
        let files = match std::fs::read_dir(root.join(&name)) {
            Ok(files) => files.flatten(),
            Err(e) => {
                let kind = crate::fault::io_kind(&e);
                log(&format!("room note: {name} not listed ({kind})"));
                continue;
            }
        };
        for file in files {
            let path = file.path();
            let stem = path.file_stem().and_then(|s| s.to_str()).unwrap_or("");
            let json = path.extension().is_some_and(|e| e == "json");
            let Some(ms) = stem.parse::<i64>().ok().filter(|_| json) else {
                continue;
            };
            if !(low..heard + LATE_MS).contains(&ms) {
                continue; // most of a day's files are not even opened
            }
            let Some((said, text)) = entry(&path, ms).filter(|(s, _)| (low..heard).contains(s))
            else {
                continue;
            };
            let is_own = req.heard_ms > 0 && (said - heard).abs() <= OWN_MS && text == own;
            if !is_own {
                found.push((said, clip(&text, 200).trim().to_string()));
            }
        }
    }
    found.sort();
    let over = found.len().saturating_sub(stores.room_context_max);
    found.split_off(over)
}

/// The note for `req` and a blank line, `""` when his words do not point back, nothing was said
/// or there is no room directory.
pub fn note(stores: &Stores, req: &Req, now: f64) -> String {
    let Some(root) = stores.room_dir.as_ref().filter(|_| points_back(&req.text)) else {
        return String::new();
    };
    let heard = i64::try_from(req.heard_ms).unwrap_or(0);
    let heard = if heard > 0 {
        heard
    } else {
        (now * 1000.0) as i64
    };
    let said: Vec<String> = lines(stores, root, req, heard)
        .iter()
        .map(|(ms, text)| format!("{} \"{text}\"", strftime("%H:%M:%S", *ms as f64 / 1000.0)))
        .collect();
    if said.is_empty() {
        return String::new();
    }
    format!("[{} {}]\n\n", prompt::room_note(), said.join("; "))
}

#[cfg(test)]
mod tests {
    use super::*;
    use iris_core::scratch::Scratch;
    use iris_intents::Origin;
    use serde_json::json;

    #[test]
    fn only_what_was_just_said_by_others_and_only_when_asked_about() {
        let dir = Scratch::new("room").expect("scratch");
        let root = dir.join("room").to_string_lossy().into_owned();
        let stores = crate::config::tests::config(&dir, &[("IRIS_ROOM_DIR", &root)]).stores;
        let heard = 1_700_000_000_000_i64; // 2023-11-14 UTC
        let day = dir.join("room/2023-11-14");
        std::fs::create_dir_all(&day).expect("mkdir");
        let write = |ms: i64, data: Value| {
            std::fs::write(day.join(format!("{ms}.json")), data.to_string()).expect("write");
        };
        write(
            heard - 9000,
            json!({"text": "buy [milk]\"", "heard_ms": heard - 10_000}),
        );
        write(heard - 8000, json!({"text": "her voice", "speaking": true}));
        write(heard - 500_000, json!({"text": "long ago"}));
        write(
            heard + 200,
            json!({"text": "remind me of that", "heard_ms": heard - 100}),
        );
        let mut req = Req::new("remind me of that", Origin::Wake, 0.0);
        req.heard_ms = heard as u64;
        let got = note(&stores, &req, 0.0);
        assert!(got.ends_with(" \"buy milk\"]\n\n"), "{got}");
        assert_eq!(got.matches('"').count() % 2, 0);
        assert!(!got.contains("her voice") && !got.contains("long ago"));
        req.text = "what's the weather".into();
        assert_eq!(note(&stores, &req, 0.0), "");
    }
}
