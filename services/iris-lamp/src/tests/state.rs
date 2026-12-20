//! The state file and the Python text formats.

use crate::pyfmt::{digits_value, is_digits, json_string, repr, secs};
use crate::state::{read, write, State};
use iris_core::scratch::Scratch;
use std::os::unix::fs::PermissionsExt;
use std::time::Duration;

/// What the Python program wrote for the default state, byte for byte (the time is a sample).
const PYTHON_WROTE: &str = "{\n  \"power\": true,\n  \"mode\": null,\n  \"brightness\": 80,\n  \"color\": [\n    0,\n    120,\n    255\n  ],\n  \"preset\": \"ocean\",\n  \"updated\": \"2026-12-10T09:30:00+0530\"\n}\n";

fn scratch() -> Scratch {
    Scratch::new("lamp-state").unwrap()
}

#[test]
fn a_missing_file_is_the_default() {
    let dir = scratch();
    assert_eq!(read(&dir.join("sub/state.json")), State::fresh());
    assert!(!State::fresh().power && State::fresh().preset.as_deref() == Some("warm"));
}

#[test]
fn a_state_the_python_program_wrote_loads() {
    let dir = scratch();
    std::fs::write(dir.join("s.json"), PYTHON_WROTE).unwrap();
    let state = read(&dir.join("s.json"));
    assert!(state.power && state.mode.is_none());
    assert_eq!((state.brightness, state.color), (80, [0, 120, 255]));
    assert_eq!(state.preset.as_deref(), Some("ocean"));
    assert_eq!(state.updated.as_deref(), Some("2026-12-10T09:30:00+0530"));
}

#[test]
fn the_file_is_written_in_the_layout_the_python_program_used() {
    let dir = scratch();
    let path = dir.join("sub/state.json");
    let state = State {
        power: true,
        brightness: 80,
        color: [0, 120, 255],
        preset: Some("ocean".into()),
        ..State::fresh()
    };
    write(&state, &path).unwrap();
    assert_eq!(
        std::fs::metadata(&path).unwrap().permissions().mode() & 0o777,
        0o600
    );
    let text = std::fs::read_to_string(&path).unwrap();
    let (before, after) = text.split_once("\"updated\": \"").unwrap();
    assert_eq!(
        before,
        PYTHON_WROTE.split_once("\"updated\": \"").unwrap().0
    );
    let stamp = after.strip_suffix("\"\n}\n").unwrap();
    let digits = |range: std::ops::Range<usize>| stamp[range].bytes().all(|b| b.is_ascii_digit());
    assert!(
        stamp.len() == 24 && digits(0..4) && digits(5..7) && digits(11..13),
        "{stamp}"
    );
    assert_eq!(&stamp[10..11], "T");
    assert!(
        matches!(&stamp[19..20], "+" | "-") && digits(20..24),
        "{stamp}"
    );
    assert_eq!(
        dir.join("sub").read_dir().unwrap().count(),
        1,
        "no temporary file is left"
    );
    let got = read(&path);
    assert!(
        got.preset.as_deref() == Some("ocean") && got.brightness == 80 && got.updated.is_some()
    );
}

#[test]
fn a_mode_and_a_raw_colour_round_trip() {
    let dir = scratch();
    let path = dir.join("s.json");
    let state = State {
        power: true,
        mode: Some("disco".into()),
        preset: None,
        ..State::fresh()
    };
    write(&state, &path).unwrap();
    let text = std::fs::read_to_string(&path).unwrap();
    assert!(text.contains("  \"mode\": \"disco\",\n") && text.contains("  \"preset\": null,\n"));
    let got = read(&path);
    assert_eq!((got.mode, got.preset), (Some("disco".into()), None));
}

#[test]
fn a_file_that_is_not_a_state_is_the_default() {
    let dir = scratch();
    let path = dir.join("s.json");
    for text in ["{not json", "[\"a list\"]", "", "7"] {
        std::fs::write(&path, text).unwrap();
        assert_eq!(read(&path), State::fresh(), "{text:?}");
    }
    std::fs::write(&path, [0xff, 0xfe]).unwrap();
    assert_eq!(read(&path), State::fresh(), "bytes that are not text");
    std::fs::remove_file(&path).unwrap();
    std::fs::create_dir(&path).unwrap();
    assert_eq!(read(&path), State::fresh(), "a directory");
}

#[test]
fn unknown_keys_are_dropped_and_a_wrong_type_is_ignored() {
    let dir = scratch();
    let path = dir.join("s.json");
    std::fs::write(
        &path,
        "{\"preset\": \"rose\", \"stray\": 1, \"brightness\": \"x\", \"color\": [1, 2]}",
    )
    .unwrap();
    let got = read(&path);
    assert_eq!(got.preset.as_deref(), Some("rose"));
    assert_eq!(
        (got.brightness, got.color),
        (State::fresh().brightness, State::fresh().color)
    );
    std::fs::write(&path, "{\"power\": 1, \"brightness\": 55.9}").unwrap();
    let got = read(&path);
    assert!(got.power, "a truthy value is on, as in Python");
    assert_eq!(got.brightness, 55);
}

#[test]
fn python_text_formats() {
    assert_eq!(repr("abc"), "'abc'");
    assert_eq!(repr("it's"), "\"it's\"");
    assert_eq!(repr("say \"hi\" it's"), "'say \"hi\" it\\'s'");
    assert_eq!(repr("a\\b\n\t\u{1}"), "'a\\\\b\\n\\t\\x01'");
    assert_eq!(repr("wärm"), "'wärm'");
    assert_eq!(repr("a\u{a0}\u{200b}b"), "'a\\xa0\\u200bb'");
    assert_eq!(
        json_string("a\"b\\c\n\u{1}\u{7f}"),
        "\"a\\\"b\\\\c\\n\\u0001\\u007f\""
    );
    assert_eq!(
        json_string("wärm \u{1f600}"),
        "\"w\\u00e4rm \\ud83d\\ude00\""
    );
    assert!(is_digits("0123") && !is_digits("") && !is_digits("-1") && !is_digits("1.5"));
    assert_eq!(digits_value("0042"), 42);
    assert_eq!(digits_value("99999999999999999999999"), i64::MAX);
    assert_eq!(secs(Duration::from_secs(45)), "45");
    assert_eq!(secs(Duration::from_millis(500)), "0.5");
}
