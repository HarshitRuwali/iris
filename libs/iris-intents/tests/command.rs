//! `iris-intents-match`, the crate's command, run as a program: what it reads, what it prints
//! and how it fails. The Python relay's parity test drives the same command.

use std::io::Write;
use std::process::{Command, Stdio};

use iris_core::scratch::Scratch;

/// Run the command with `args`, feed it `input` and return (standard output, exit code).
fn run(args: &[&str], input: &str) -> (String, i32) {
    let mut child = Command::new(env!("CARGO_BIN_EXE_iris-intents-match"))
        .args(args)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .expect("the command starts");
    child
        .stdin
        .take()
        .expect("a stdin")
        .write_all(input.as_bytes())
        .expect("the input is written");
    let out = child.wait_with_output().expect("the command ends");
    (
        String::from_utf8(out.stdout).expect("UTF-8 output"),
        out.status.code().unwrap_or(-1),
    )
}

#[test]
fn a_request_gets_one_answer_line_with_sorted_keys() {
    let input = concat!(
        r#"{"text": "Set the volume to 40%", "origin": "wake", "playing": false}"#,
        "\n",
        r#"{"text": "tell me a joke"}"#,
        "\n",
        r#"{"text": "remind me to call mom in half an hour"}"#,
        "\n",
    );
    let (out, code) = run(&[], input);
    assert_eq!(code, 0);
    assert_eq!(
        out,
        concat!(
            r#"{"args":{"n":"40"},"name":"set_volume","text":"set the volume to 40 percent"}"#,
            "\n",
            "null\n",
            r#"{"args":{"half":"half an hour","n":null,"u":null,"what":"call mom"},"name":"timer_set","text":"remind me to call mom in half an hour"}"#,
            "\n",
        )
    );
}

#[test]
fn the_origin_and_whether_music_plays_change_the_answer() {
    let input = concat!(
        r#"{"text": "play", "origin": "follow"}"#,
        "\n",
        r#"{"text": "play", "origin": "wake"}"#,
        "\n",
        r#"{"text": "or the songs", "playing": true}"#,
        "\n",
        r#"{"text": "or the songs", "playing": false}"#,
        "\n",
    );
    let (out, _) = run(&[], input);
    let names: Vec<&str> = out
        .lines()
        .map(|l| l.split('"').nth(5).unwrap_or(""))
        .collect();
    assert_eq!(out.lines().count(), 4);
    assert_eq!(out.lines().next(), Some("null"));
    assert_eq!(names[1], "play_music");
    assert_eq!(names[2], "pause");
    assert_eq!(out.lines().nth(3), Some("null"));
}

#[test]
fn the_other_requests_are_answered_too() {
    let input = concat!(
        r#"{"op": "heard", "text": "stop the song"}"#,
        "\n",
        r#"{"op": "context", "text": "brighter", "subject": "lamp"}"#,
        "\n",
        r#"{"op": "context", "text": "brighter", "subject": "music"}"#,
        "\n",
        r#"{"op": "short", "text": "blorp", "subject": "timer"}"#,
        "\n",
        r#"{"op": "listener", "raw": {"name": "lamp_look", "args": {"look": "dim"}}, "text": "x"}"#,
        "\n",
        r#"{"op": "normalize", "text": "What's up?"}"#,
        "\n",
        r#"{"op": "alias", "text": "turn on the lamb"}"#,
        "\n",
        r#"{"op": "duration", "args": {"n": "five", "u": "minutes"}}"#,
        "\n",
        r#"{"op": "call_minutes", "args": {"n": "500"}}"#,
        "\n",
    );
    let (out, code) = run(&[], input);
    assert_eq!(code, 0);
    let lines: Vec<&str> = out.lines().collect();
    assert!(lines[0].contains(r#""name":"pause""#), "{}", lines[0]);
    assert!(
        lines[1].contains(r#""name":"lamp_brighter""#),
        "{}",
        lines[1]
    );
    assert_eq!(lines[2], "null");
    assert_eq!(lines[3], r#""Sorry, what about the timer?""#);
    assert_eq!(lines[4], r#"{"intent":null,"why":"bad look"}"#);
    assert_eq!(lines[5], r#""what is up""#);
    assert_eq!(lines[6], r#""turn on the lamp""#);
    assert_eq!(lines[7], "300");
    assert_eq!(lines[8], "180");
}

#[test]
fn a_line_that_cannot_be_answered_gets_an_error_and_the_rest_go_on() {
    let input = "not json\n{\"op\": \"nope\"}\n{\"text\": \"x\", \"origin\": \"tv\"}\n{\"text\": \"mute\"}\n";
    let (out, code) = run(&[], input);
    assert_eq!(code, 0);
    let lines: Vec<&str> = out.lines().collect();
    assert_eq!(lines.len(), 4);
    assert!(
        lines[..3].iter().all(|l| l.starts_with(r#"{"error":"#)),
        "{out}"
    );
    assert!(lines[3].contains(r#""name":"mute""#));
}

#[test]
fn learned_aliases_and_an_alias_table_come_from_the_files_named() {
    let dir = Scratch::new("intents-command").expect("a scratch directory");
    let learned = dir.join("learned.json");
    std::fs::write(
        &learned,
        r#"{"learned": [{"heard": "zork the bar", "to": "skip the song"}]}"#,
    )
    .expect("a learned file");
    let aliases = dir.join("aliases.json");
    std::fs::write(&aliases, r#"{"replace": {"Foo Bar": "Time"}}"#).expect("an alias file");
    let ask = r#"{"text": "zork the bar"}"#;
    let (without, _) = run(&[], ask);
    assert_eq!(without, "null\n");
    let (with, _) = run(&["--learned", learned.to_str().expect("a path")], ask);
    assert!(with.contains(r#""name":"next""#), "{with}");
    let (own, _) = run(
        &["--aliases", aliases.to_str().expect("a path")],
        r#"{"text": "what foo bar is it"}"#,
    );
    assert!(own.contains(r#""name":"time""#), "{own}");
}

#[test]
fn the_context_request_reads_the_table_named_and_the_others_the_words_said() {
    let dir = Scratch::new("intents-command-context").expect("a scratch directory");
    let aliases = dir.join("aliases.json");
    std::fs::write(&aliases, r#"{"replace": {"wam": "warm"}}"#).expect("an alias file");
    let focus = r#"{"op": "context", "text": "wam", "subject": "lamp"}"#;
    let (own, _) = run(&["--aliases", aliases.to_str().expect("a path")], focus);
    assert!(own.contains(r#""name":"lamp_look""#), "{own}");
    let (built_in, _) = run(&[], focus);
    assert_eq!(built_in, "null\n", "the built-in table has no such row");
    let input = concat!(
        r#"{"op": "alias", "text": "chilly more"}"#,
        "\n",
        r#"{"op": "context", "text": "chilly more", "subject": "lamp"}"#,
        "\n",
        r#"{"op": "heard", "text": "or all", "playing": true}"#,
        "\n",
        r#"{"op": "heard", "text": "Or the songs.", "playing": true}"#,
        "\n",
        r#"{"text": "remind me in 5 minutes to feed the lamb"}"#,
        "\n",
    );
    let (out, _) = run(&[], input);
    let lines: Vec<&str> = out.lines().collect();
    assert_eq!(lines[0], r#""chill mode""#, "the table is applied twice");
    assert!(lines[1].contains(r#""mode":"chill""#), "{}", lines[1]);
    assert_eq!(lines[2], "null", "no media word was said");
    assert!(lines[3].contains(r#""name":"pause""#), "{}", lines[3]);
    assert!(
        lines[4].contains(r#""what":"feed the lamb""#),
        "{}",
        lines[4]
    );
}

#[test]
fn help_prints_the_usage_and_exits_zero() {
    for flag in ["--help", "-h"] {
        let (out, code) = run(&[flag], "");
        assert_eq!(code, 0);
        assert!(out.starts_with("usage: iris-intents-match"), "{out}");
        for option in ["--aliases FILE", "--learned FILE", "vocabulary"] {
            assert!(out.contains(option), "{option}");
        }
    }
}

#[test]
fn an_unknown_option_is_a_usage_error() {
    let (out, code) = run(&["--nope", "x"], "");
    assert_eq!((out.as_str(), code), ("", 2));
    let (_, code) = run(&["--learned"], "");
    assert_eq!(code, 2);
}
