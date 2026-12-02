//! Parity with the Python relay: the same files, the same reading.
//!
//! A few thousand generated spool files go through `Relay.take_job` of the Python relay (in a
//! `python3` subprocess, by the small script `take_job_probe.py`, which replaces the methods that
//! would act: nothing is spoken, posted or played) and through [`iris_spool::parse`]. For every
//! file both must accept or reject it, for the same reason, and an accepted file must give the
//! same fields: the words, the origin, the flags, the listener's keys.
//!
//! The corpus is generated from a fixed seed: every key of the json takes a value from a pool
//! that holds the right type, the wrong types, the edges of each rule (zero, negative, a float
//! where an integer is wanted, a boolean, null, an empty string) and the absent key, combined at
//! random, plus a table of whole-file shapes (not JSON, not an object, bad UTF-8). Differences
//! known and accepted (input the listener never writes) are pinned in
//! `known_differences_are_the_documented_ones`.
//!
//! When `python3`, or the relay next to this workspace, is missing the test says why and passes.
//! The relay is loaded under its own speaker guard (stub players, a temporary data directory).

use iris_spool::{parse, Kept, ParseError};
use serde_json::{json, Value};
use std::io::{BufRead, BufReader, Write};
use std::path::PathBuf;
use std::process::{Command, Stdio};

/// The relay's folder, next to this workspace's `libs`.
fn relay_dir() -> PathBuf {
    let root = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .ancestors()
        .nth(2)
        .map(PathBuf::from)
        .unwrap_or_default();
    root.join("services").join("iris-voice-relay")
}

fn probe_script() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("tests")
        .join("take_job_probe.py")
}

fn hex(bytes: &[u8]) -> String {
    bytes.iter().map(|b| format!("{b:02x}")).collect()
}

/// A tiny deterministic generator (xorshift), so the corpus never changes between runs.
struct Rng(u64);

impl Rng {
    fn next(&mut self) -> u64 {
        self.0 ^= self.0 << 13;
        self.0 ^= self.0 >> 7;
        self.0 ^= self.0 << 17;
        self.0
    }

    fn below(&mut self, n: usize) -> usize {
        (self.next() % n as u64) as usize
    }

    fn pick<'a>(&mut self, pool: &[&'a str]) -> &'a str {
        pool[self.below(pool.len())]
    }
}

const TEXT: &[&str] = &[
    r#""""#,
    r#""   ""#,
    r#""Turn on the lamp""#,
    r#"" iris, what time is it? ""#,
    r#""play ünïcode ♪ and é""#,
    r#"" nbsp  text\u001f""#,
    r#""\t\n x \r\n""#,
    r#""line one\nline two""#,
    r#""stop the song""#,
    r#""Iris.""#,
    "5",
    "null",
    "true",
    "[]",
    "{}",
    r#"["a"]"#,
    "1.5",
];
const AUDIO: &[&str] = &[
    r#""""#,
    r#""1700000000123.wav""#,
    r#""sub/dir.wav""#,
    r#""../up.wav""#,
    r#""/abs/path.wav""#,
    "null",
    "5",
    "true",
    "[]",
    r#"{"a":1}"#,
];
const ORIGIN: &[&str] = &[
    r#""wake""#,
    r#""follow""#,
    r#""armed""#,
    r#""heard""#,
    r#""Wake""#,
    r#""""#,
    r#""nope""#,
    "null",
    "5",
    "true",
    r#"["wake"]"#,
];
const FLAG: &[&str] = &[
    "true",
    "false",
    "null",
    "0",
    "1",
    "-1",
    "0.0",
    "2.5",
    r#""""#,
    r#""no""#,
    "[]",
    "[0]",
    "{}",
    r#"{"a":1}"#,
];
const MS: &[&str] = &[
    "0",
    "1",
    "-1",
    "1500",
    "1700000000000",
    "1700000000000.9",
    "0.5",
    "-0.5",
    "1e3",
    "9223372036854775807",
    "18446744073709551615",
    "true",
    "false",
    "null",
    r#""1500""#,
    "[]",
    "{}",
];
const INTENT: &[&str] = &[
    "null",
    "{}",
    r#"{"name":"time"}"#,
    r#"{"name":"time","args":{}}"#,
    r#"{"name":"timer_set","args":{"n":"5","u":"minutes"}}"#,
    r#"{"name":"play_named","args":{"q":"songs"}}"#,
    r#"{"name":5}"#,
    r#"{"args":{}}"#,
    r#""time""#,
    "[]",
    "5",
    "true",
    r#"{"name":"time","args":{"n":5}}"#,
    r#"{"name":"nope"}"#,
];
const EARLY: &[&str] = &["true", "false", "null", "1", r#""true""#, "[true]"];
const WAKE: &[&str] = &[
    r#""name""#,
    r#""weak""#,
    r#""Weak""#,
    "null",
    "5",
    "true",
    r#""""#,
];
const BUSY: &[&str] = &[
    "0", "1", "2", "3", "7", "-2", "2.0", "1e2", "true", r#""3""#, "null", "[]",
];
const NAME_AT: &[&str] = &[
    r#""alone""#,
    r#""first""#,
    r#""last""#,
    r#""First""#,
    r#""""#,
    r#""middle""#,
    "null",
    "5",
    "[]",
];
const ANNOUNCE: &[&str] = &[
    r#""Your tea is ready""#,
    r#""  padded  ""#,
    r#""""#,
    r#""   ""#,
    "5",
    "null",
    "[]",
    "true",
    r#"{"a":1}"#,
];
const EXTRA: &[(&str, &str)] = &[
    ("future", r#"{"x":[1,2,{"y":null}]}"#),
    ("id", "7"),
    ("note", r#""x""#),
    ("TEXT", r#""upper""#),
];

/// One generated file: a json object text.
fn generated(rng: &mut Rng) -> String {
    let keys: [(&str, &[&str], usize); 12] = [
        ("text", TEXT, 90),
        ("audio", AUDIO, 80),
        ("origin", ORIGIN, 85),
        ("bare", FLAG, 30),
        ("test", FLAG, 25),
        ("heard_ms", MS, 60),
        ("spooled_ms", MS, 40),
        ("intent", INTENT, 40),
        ("early", EARLY, 35),
        ("wake", WAKE, 40),
        ("busy", BUSY, 40),
        ("name_at", NAME_AT, 40),
    ];
    let mut parts: Vec<String> = Vec::new();
    for (key, pool, percent) in keys {
        if rng.below(100) < percent {
            parts.push(format!("\"{key}\":{}", rng.pick(pool)));
            if rng.below(100) < 4 {
                // a repeated key: the last one counts
                parts.push(format!("\"{key}\":{}", rng.pick(pool)));
            }
        }
    }
    if rng.below(100) < 12 {
        parts.push(format!("\"announce\":{}", rng.pick(ANNOUNCE)));
    }
    if rng.below(100) < 15 {
        let (key, value) = EXTRA[rng.below(EXTRA.len())];
        parts.push(format!("\"{key}\":{value}"));
    }
    // the order of the keys is not the listener's every time
    for i in (1..parts.len()).rev() {
        let j = rng.below(i + 1);
        parts.swap(i, j);
    }
    format!("{{{}}}", parts.join(","))
}

/// Whole-file shapes that are not a plain object, and objects at the edges.
fn shapes() -> Vec<Vec<u8>> {
    let mut all: Vec<Vec<u8>> = [
        "",
        " ",
        "\n",
        "{",
        "}",
        "{}",
        " {} ",
        "\n{}\n",
        "[]",
        "[1]",
        "5",
        "-1.5",
        "true",
        "null",
        r#""text""#,
        r#"{"text":"a"} trailing"#,
        r#"{"text":"a"}{"text":"b"}"#,
        r#"{"text":"a",}"#,
        r#"{'text':'a'}"#,
        r#"{"text":"a" "audio":"b"}"#,
        r#"{"text":"tab	inside"}"#,
        "{\"text\":\"a\"}\r\n",
        "\u{feff}{}",
        r#"{"announce":"x"}"#,
        r#"{"announce":"x","test":true}"#,
        r#"{"announce":null,"text":5}"#,
        r#"{"announce":"x","audio":5}"#,
        r#"{"test":true}"#,
        r#"{"test":true,"origin":null}"#,
        r#"{"test":1,"text":"hello"}"#,
        r#"{"audio":null,"text":null}"#,
        r#"{"text":null,"audio":"x.wav"}"#,
    ]
    .iter()
    .map(|s| s.as_bytes().to_vec())
    .collect();
    all.push(b"\xff\xfe{}".to_vec());
    all.push(b"{\"text\":\"\xc3\"}".to_vec());
    all.push(b"{\"text\":\"\xed\xa0\x80\"}".to_vec());
    let long = "x".repeat(301);
    all.push(format!(r#"{{"announce":"{long}"}}"#).into_bytes());
    let edge = "y".repeat(300);
    all.push(format!(r#"{{"announce":"{edge}"}}"#).into_bytes());
    all.push(format!(r#"{{"announce":"  {edge}  "}}"#).into_bytes());
    all.push(format!(r#"{{"text":"{}"}}"#, "word ".repeat(2000)).into_bytes());
    all
}

fn corpus() -> Vec<Vec<u8>> {
    let mut rng = Rng(0x9e37_79b9_7f4a_7c15);
    let mut all = shapes();
    all.extend((0..3000).map(|_| generated(&mut rng).into_bytes()));
    all
}

/// Run the probe over `cases`; one result per case, in order. `None` with a message when the
/// test cannot run here.
fn run_probe(cases: &[Vec<u8>]) -> Option<Vec<Value>> {
    let relay = relay_dir();
    if !relay.join("iris_voice_relay.py").is_file() {
        println!("skipped: the Python relay is not next to this workspace ({relay:?})");
        return None;
    }
    let spawned = Command::new("python3")
        .arg("-I")
        .arg(probe_script())
        .arg(&relay)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn();
    let mut child = match spawned {
        Ok(child) => child,
        Err(e) => {
            println!("skipped: python3 cannot be started ({e})");
            return None;
        }
    };
    let mut stdin = child.stdin.take()?;
    let lines: Vec<String> = cases
        .iter()
        .enumerate()
        .map(|(id, bytes)| json!({"id": id, "hex": hex(bytes)}).to_string())
        .collect();
    let writer = std::thread::spawn(move || {
        for line in lines {
            if writeln!(stdin, "{line}").is_err() {
                break;
            }
        }
    });
    let stdout = child.stdout.take()?;
    let results: Vec<Value> = BufReader::new(stdout)
        .lines()
        .map_while(Result::ok)
        .filter(|l| !l.trim().is_empty())
        .filter_map(|l| serde_json::from_str(&l).ok())
        .collect();
    let _ = writer.join();
    let status = child.wait().ok()?;
    if !status.success() || results.len() != cases.len() {
        let mut errors = String::new();
        if let Some(mut err) = child.stderr.take() {
            let _ = std::io::Read::read_to_string(&mut err, &mut errors);
        }
        panic!(
            "the probe failed: status {status:?}, {} of {} results\n{errors}",
            results.len(),
            cases.len()
        );
    }
    Some(results)
}

/// Python's exception for each reason, as the probe reports it.
fn python_exception(error: ParseError) -> &'static str {
    match error {
        ParseError::NotUtf8 => "UnicodeDecodeError",
        ParseError::NotJson => "JSONDecodeError",
        ParseError::NotAnObject | ParseError::TextNotAString => "AttributeError",
        ParseError::AudioNotAString => "TypeError",
    }
}

/// What the probe would print for a file, from this crate's reading.
fn rust_view(bytes: &[u8]) -> Value {
    match parse(bytes) {
        Ok(Kept::Session(s)) => json!({
            "outcome": "session",
            "moved": true,
            "bad": false,
            "failure": null,
            "session": {
                "text": s.text,
                "test": s.test,
                "origin": s.origin.as_str(),
                "bare": s.bare,
                "heard_ms": s.heard_ms,
                "intent": s.intent,
                "early": s.early,
                "weak": s.weak,
                "busy": s.busy,
                "name_at": s.name_at.map_or("", |n| n.as_str()),
            },
            "announce": null,
        }),
        Ok(Kept::Announce(a)) => json!({
            "outcome": "announce",
            "moved": false,
            "bad": false,
            "failure": null,
            "session": null,
            "announce": {
                "problem": a.problem().map(|p| p.reason()),
                "chars": a.chars(),
                "test": a.test,
            },
        }),
        Err(e) => json!({
            "outcome": "failed",
            "moved": e.stays_as_json(),
            "bad": !e.stays_as_json(),
            "failure": python_exception(e),
            "session": null,
            "announce": null,
        }),
    }
}

/// The fields of a probe result that the Rust view also gives.
fn comparable(result: &Value) -> Value {
    let mut view = json!({});
    for key in ["outcome", "moved", "bad", "failure", "session", "announce"] {
        view[key] = result[key].clone();
    }
    view
}

#[test]
fn generated_files_are_read_alike_by_both() {
    let cases = corpus();
    let Some(results) = run_probe(&cases) else {
        return;
    };
    let mut accepted = [0usize; 3];
    let mut mismatches = Vec::new();
    for (bytes, result) in cases.iter().zip(&results) {
        let (want, got) = (comparable(result), rust_view(bytes));
        match got["outcome"].as_str() {
            Some("session") => accepted[0] += 1,
            Some("announce") => accepted[1] += 1,
            _ => accepted[2] += 1,
        }
        if want != got {
            mismatches.push(format!(
                "input {}\n  python {want}\n  rust   {got}",
                String::from_utf8_lossy(bytes)
            ));
        }
    }
    assert!(
        mismatches.is_empty(),
        "{} of {} files are read differently, first:\n{}",
        mismatches.len(),
        cases.len(),
        mismatches
            .iter()
            .take(3)
            .cloned()
            .collect::<Vec<_>>()
            .join("\n")
    );
    // the corpus must exercise all three outcomes or the comparison proves little
    assert!(
        accepted.iter().all(|n| *n >= 100),
        "sessions, announcements and failures: {accepted:?}"
    );
}

#[test]
fn known_differences_are_the_documented_ones() {
    // Input the listener never writes: Python's json takes it, serde_json refuses it. The
    // module documentation names each.
    let cases: Vec<(&str, Vec<u8>)> = vec![
        ("NaN literal", br#"{"text":"a","x":NaN}"#.to_vec()),
        ("Infinity literal", br#"{"text":"a","x":Infinity}"#.to_vec()),
        ("lone surrogate", br#"{"text":"\ud800"}"#.to_vec()),
        ("out of range float", br#"{"text":"a","x":1e999}"#.to_vec()),
        (
            "nesting past 128",
            format!(
                r#"{{"text":"a","x":{}{}}}"#,
                "[".repeat(200),
                "]".repeat(200)
            )
            .into_bytes(),
        ),
    ];
    let bytes: Vec<Vec<u8>> = cases.iter().map(|(_, b)| b.clone()).collect();
    let Some(results) = run_probe(&bytes) else {
        return;
    };
    for ((what, bytes), result) in cases.iter().zip(&results) {
        assert_eq!(
            result["outcome"], "session",
            "python accepts {what}: {result}"
        );
        assert_eq!(
            result["lone_surrogate"],
            json!(*what == "lone surrogate"),
            "{what}"
        );
        assert_eq!(
            parse(bytes).unwrap_err(),
            ParseError::NotJson,
            "this crate refuses {what}"
        );
    }
}
