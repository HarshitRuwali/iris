//! Invariants of the spool readers (catalogue: `docs/invariants.md`).
//!
//! The Python side is `python3 -I control_probe.py <relay>` (beside this file): Python's own `float`,
//! `json.loads` and the relay's own `.duck` pattern, read from its source. Without `python3` or
//! the relay the parity checks print why and pass.

use iris_core::enumerate::strings;
use iris_core::probe::{repo_root, run_python, Ran};
use iris_core::scratch::Scratch;
use iris_spool::{call_until, parse_name, python_float, read_duck, truthy, Duck};
use std::path::{Path, PathBuf};

fn relay() -> PathBuf {
    repo_root(env!("CARGO_MANIFEST_DIR"))
        .join("services")
        .join("iris-voice-relay")
        .join("iris_voice_relay.py")
}

fn hex(bytes: &[u8]) -> String {
    bytes.iter().map(|b| format!("{b:02x}")).collect()
}

/// Python's answers for `texts` of `kind` (see the probe), or `None` (said why).
fn python(kind: char, texts: &[String]) -> Option<Vec<String>> {
    if !relay().is_file() {
        println!("skipped: the Python relay is not in this checkout");
        return None;
    }
    let script = Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("tests")
        .join("control_probe.py");
    let lines = texts
        .iter()
        .map(|t| format!("{kind}:{}", hex(t.as_bytes())))
        .collect();
    match run_python(&script, &[&relay()], lines) {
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

/// The pieces of a number for `float()`: digits, the underscore, the point, the exponent, both
/// signs, the letters of `inf` and `nan`, a space and U+001C (white space to Python only).
const FLOAT_PIECES: &[&str] = &[
    "1", "0", "_", ".", "e", "+", "-", "n", "a", "i", "f", " ", "\u{1c}",
];

/// The answer for a float or a missing one, as the probe writes it.
fn bits(value: Option<f64>) -> String {
    match value {
        None => "-".to_string(),
        Some(v) if v.is_nan() => "nan".to_string(),
        Some(v) => format!("{:016x}", v.to_bits()),
    }
}

/// `python_float` is Python's `float(text.strip())` (same value to the bit, both NaN, or both
/// refuse), and `call_until(text, 1000.0)` is the relay's own `call_until`, for every text of up
/// to four pieces of [`FLOAT_PIECES`] (bounded). The `.call` file the relay writes is the `str`
/// of a time, well inside these rules; the bound covers how the underscore, the sign, the
/// exponent, the words and the white space combine, not long digit strings.
#[test]
fn python_float_and_call_until_are_the_relays_for_every_short_text() {
    let texts = strings(FLOAT_PIECES, 4);
    let (Some(floats), Some(calls)) = (python('f', &texts), python('c', &texts)) else {
        return;
    };
    for ((text, float), call) in texts.iter().zip(&floats).zip(&calls) {
        assert_eq!(&bits(python_float(text)), float, "float {text:?}");
        assert_eq!(&bits(call_until(text, 1000.0)), call, "call_until {text:?}");
    }
}

/// Write `text` as a `.duck` file in `dir` and read it as the spool reader does.
fn duck_of(dir: &Scratch, text: &str) -> String {
    let path = dir.join(".duck");
    std::fs::write(&path, text).expect("write");
    match read_duck(&path) {
        Duck::Percent(p) => p.to_string(),
        Duck::Absent | Duck::Ignored(_) => "-".to_string(),
    }
}

/// Every `.duck` the listener writes (`format!("{original}\n")` with `original` a volume from 0
/// to 100: a finite domain, enumerated whole) reads back as that volume, in this reader and in
/// the relay's.
#[test]
fn every_duck_the_listener_writes_reads_back_as_its_volume() {
    let dir = Scratch::new("inv-duck-written").expect("scratch");
    let texts: Vec<String> = (0..=100).map(|v| format!("{v}\n")).collect();
    let ours: Vec<String> = texts.iter().map(|t| duck_of(&dir, t)).collect();
    let want: Vec<String> = (0..=100).map(|v| v.to_string()).collect();
    assert_eq!(ours, want);
    if let Some(relay) = python('d', &texts) {
        assert_eq!(relay, want);
    }
}

/// The pieces of a `.duck` text: ASCII digits, a sign, a space, a line end, U+001C (white space
/// to Python) and an Arabic-Indic five (a digit to Python's `\d`).
const DUCK_PIECES: &[&str] = &["5", "0", "+", " ", "\n", "\u{1c}", "\u{665}"];

/// On every text of up to four pieces of [`DUCK_PIECES`] (bounded), the spool reader and the
/// relay agree except where the text holds a digit outside ASCII, which the relay's `\d` takes
/// and this reader refuses (a difference on text the listener never writes; see the test above).
#[test]
fn the_duck_readers_differ_only_on_digits_outside_ascii() {
    let dir = Scratch::new("inv-duck-any").expect("scratch");
    let texts = strings(DUCK_PIECES, 4);
    let Some(relay) = python('d', &texts) else {
        return;
    };
    let mut differ = Vec::new();
    for (text, want) in texts.iter().zip(&relay) {
        if duck_of(&dir, text) != *want {
            differ.push(text.clone());
        }
    }
    assert!(
        !differ.is_empty(),
        "the known difference is gone: update the catalogue"
    );
    let unexplained: Vec<&String> = differ.iter().filter(|t| !t.contains('\u{665}')).collect();
    assert!(unexplained.is_empty(), "{unexplained:?}");
}

/// JSON numbers around the places a float parser can go wrong: zero in its spellings, the
/// smallest subnormal and the halfway point below it (where a parser that is off by one unit
/// rounds a non-zero number to zero), out-of-range exponents, and integers past 2^53 and 2^64.
const NUMBERS: &[&str] = &[
    "0",
    "-0",
    "0.0",
    "-0.0",
    "0e400",
    "1e-400",
    "4.9e-324",
    "5e-324",
    "2.4703282292062328e-324",
    "2.4703282292062327e-324",
    "2.4703282292062327208828439643411068618252990130716238221279284125033775364e-324",
    "2.47032822920623272088284396434110686182529901307162382212792841250337753636e-324",
    "1e400",
    "9007199254740993",
    "18446744073709551616",
    "-18446744073709551617",
    "1e-7",
    "0.000",
];

/// The numbers of [`NUMBERS`] that `serde_json` refuses and Python reads, and those it reads
/// with another truth value than Python's, or `None` (said why) when Python cannot run.
fn truth_differences() -> Option<(Vec<&'static str>, Vec<&'static str>)> {
    let texts: Vec<String> = NUMBERS.iter().map(|n| n.to_string()).collect();
    let out = python('j', &texts)?;
    let (mut refused, mut differ) = (Vec::new(), Vec::new());
    for (text, want) in NUMBERS.iter().zip(&out) {
        let ours = match serde_json::from_str::<serde_json::Value>(text) {
            Ok(v) if truthy(&v) => "T",
            Ok(_) => "F",
            Err(_) => "-",
        };
        if ours == "-" && want != "-" {
            refused.push(*text);
        } else if ours != want {
            differ.push(*text);
        }
    }
    Some((refused, differ))
}

/// The numbers just above half the smallest subnormal: Python rounds them up to `5e-324`
/// (true), `serde_json` without its `float_roundtrip` feature rounds them down to `0.0` (false).
const HALFWAY: &[&str] = &[
    "2.4703282292062328e-324",
    "2.4703282292062327208828439643411068618252990130716238221279284125033775364e-324",
    "2.47032822920623272088284396434110686182529901307162382212792841250337753636e-324",
];

/// `truthy` of what `serde_json` parsed is Python's `bool(json.loads(text))` for every number of
/// [`NUMBERS`] (a hand-picked list: sampled, not proved) except the known differences, which are
/// pinned so a change in either is seen: `1e400`, which Python reads as infinity and
/// `serde_json` refuses, and the [`HALFWAY`] numbers, which `serde_json` misrounds to zero.
#[test]
fn truthy_is_pythons_truth_for_the_hard_numbers_but_the_known_ones() {
    let Some((refused, differ)) = truth_differences() else {
        return;
    };
    assert_eq!(
        refused,
        ["1e400"],
        "numbers Python reads and serde_json refuses"
    );
    assert_eq!(differ, HALFWAY, "numbers read with another truth value");
}

/// The counterexample on its own: it fails until `serde_json` parses floats correctly rounded
/// (its `float_roundtrip` feature), which is a change to the workspace's `Cargo.toml`.
#[test]
#[ignore = "counterexample: serde_json reads 2.4703282292062328e-324 as 0.0, Python as 5e-324"]
fn truthy_agrees_with_python_on_every_number_python_reads() {
    let Some((_, differ)) = truth_differences() else {
        return;
    };
    assert_eq!(differ, Vec::<&str>::new());
}

/// Session names in arrival order: the relay takes `sorted(SPOOL.glob("*.json"))[0]`, the
/// order of the names as strings, and `names::list` sorts by the number. The two agree on every
/// pair of names with the same number of digits (proved by argument: for equal-length digit
/// strings, string order is number order; checked here for every pair of digit strings of one
/// to three digits). The listener's names are `now_ms()`, 13 digits from 2001-09-09 until
/// 2286-11-20, so they always have the same length. Names of different lengths disagree:
/// `10.json` sorts before `9.json` as a string.
#[test]
fn name_order_is_arrival_order_for_names_of_one_length() {
    let digits: Vec<String> = strings(&["0", "1", "5", "9"], 3)
        .into_iter()
        .filter(|s| !s.is_empty())
        .collect();
    for a in &digits {
        for b in digits.iter().filter(|b| b.len() == a.len()) {
            let (na, nb) = (format!("{a}.json"), format!("{b}.json"));
            let (ma, mb) = (parse_name(&na).expect("a").0, parse_name(&nb).expect("b").0);
            assert_eq!(na.cmp(&nb), ma.cmp(&mb), "{na} {nb}");
        }
    }
    assert!(
        "10.json" < "9.json",
        "string order is not number order across lengths"
    );
    let (now_from, now_to) = (1_000_000_000_000u64, 9_999_999_999_999u64);
    assert_eq!(now_from.to_string().len(), now_to.to_string().len());
}
