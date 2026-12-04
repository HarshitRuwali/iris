//! Invariants of the wire format and the target grammar (catalogue: `docs/invariants.md`).
//!
//! The Python side is `python3 -I wire_probe.py <plugin>` (beside this file), which runs `json.dumps` as the
//! Python client does and the gateway plugin's own `parse_target`. Without `python3` the parity
//! checks print why and pass.

use iris_core::enumerate::{all_chars, strings};
use iris_core::probe::{repo_root, run_python, Ran};
use iris_matrix::wire::{request_line, request_size};
use iris_matrix::Target;
use std::path::{Path, PathBuf};

fn probe_script() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("tests")
        .join("wire_probe.py")
}

fn plugin() -> PathBuf {
    repo_root(env!("CARGO_MANIFEST_DIR"))
        .join("hermes")
        .join("plugins")
        .join("matrix-outbox")
        .join("__init__.py")
}

fn hex(bytes: &[u8]) -> String {
    bytes.iter().map(|b| format!("{b:02x}")).collect()
}

/// The probe's answers, without the `=` each starts with; `None` (said why) when it cannot run.
fn python(lines: Vec<String>) -> Option<Vec<String>> {
    if !plugin().is_file() {
        println!("skipped: the gateway plugin is not in this checkout");
        return None;
    }
    match run_python(&probe_script(), &[&plugin()], lines) {
        Ok(Ran::Output(out)) => Some(
            out.into_iter()
                .map(|l| l.strip_prefix('=').unwrap_or(&l).to_string())
                .collect(),
        ),
        Ok(Ran::Skipped(why)) => {
            println!("skipped: {why}");
            None
        }
        Err(e) => panic!("{e}"),
    }
}

/// The request line for a message that holds every Unicode scalar value once is byte for byte
/// the Python client's `json.dumps(...)` (proved, exhaustive). Both encoders map each character
/// to its escape on its own and concatenate (`push_escaped` loops over chars, and Python's
/// `encode_basestring_ascii` over code points), so equality on this one string is equality on
/// every message: a message is a sequence of these characters.
#[test]
fn the_request_line_is_json_dumps_for_every_char() {
    let Some(out) = python(vec!["all".into()]) else {
        return;
    };
    let every: String = all_chars().collect();
    let line = request_line(&Target::home(), &every, false);
    let ours = line.strip_suffix('\n').expect("a request ends its line");
    assert_eq!(ours.len(), out[0].len(), "the lengths differ");
    let first_difference = ours.bytes().zip(out[0].bytes()).position(|(a, b)| a != b);
    assert_eq!(first_difference, None, "the encodings differ");
}

/// `request_size` is the length of the line `request_line` writes, for a message of each single
/// character (exhaustive); with the concatenation argument above, for every
/// message. The size limit is checked against this number, so the plugin's count and the
/// client's agree.
#[test]
fn the_measured_size_is_the_size_of_the_line_for_every_char() {
    let home = Target::home();
    for c in all_chars() {
        let text = c.to_string();
        let line = request_line(&home, &text, false);
        assert_eq!(request_size(&home, &text), line.len(), "{c:?}");
    }
    // the target is escaped by the same code as the message
    let room = Target::thread("!r\u{e9}:x", "$\u{1f600}\"").expect("a thread target");
    let line = request_line(&room, "m", false);
    assert_eq!(request_size(&room, "m"), line.len());
}

/// The pieces of a room or event id that matter to the grammar: both sigils, the `:` the plugin
/// splits on, a letter, a space and a control character.
const ID_PIECES: &[&str] = &["!", "$", ":", "a", " ", "\u{7}"];

/// Every room and event id of up to four pieces of [`ID_PIECES`] (bounded): the constructors
/// accept a part only when it is one id, and what they build the gateway plugin's own
/// `parse_target` reads back as exactly the parts given.
#[test]
fn what_the_constructors_build_the_plugin_reads_back() {
    let parts = strings(ID_PIECES, 4);
    let mut built: Vec<(String, String, String)> = Vec::new();
    for room in &parts {
        let room_ok = Target::room(room).is_ok();
        let id = room.starts_with('!')
            && room.chars().count() > 1
            && !room.contains(":$")
            && !room.chars().any(|c| c == ' ' || c.is_control());
        assert_eq!(room_ok, id, "room {room:?}");
        if !room_ok {
            continue;
        }
        built.push((
            Target::room(room).expect("room").to_string(),
            room.clone(),
            "-".into(),
        ));
        for event in parts.iter().filter(|e| e.starts_with('$')) {
            if let Ok(target) = Target::thread(room, event) {
                built.push((target.to_string(), room.clone(), event.clone()));
            }
        }
    }
    let Some(out) = python(built.iter().map(|(t, _, _)| hex(t.as_bytes())).collect()) else {
        return;
    };
    for ((target, room, event), read) in built.iter().zip(&out) {
        assert_eq!(*read, format!("{room}|{event}"), "{target:?}");
    }
}
