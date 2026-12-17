//! The real `iris-matrix-send` binary against a fake outbox on a temporary socket: every flag,
//! every exit status, a message that starts with a dash, stdin, the size limit, a socket that is
//! absent, refuses or never answers, `--ping` and `--text-only`.

mod common;

use common::{scratch, Answer, Cmd, FakeOutbox, Scratch};
use std::os::unix::net::UnixListener;
use std::time::Duration;

const ROOM: &str = "matrix:!room:example.org:$thread";

/// The request line of a post to `target` with the already-escaped message `escaped`.
fn post(target: &str, escaped: &str) -> String {
    format!("{{\"target\": \"{target}\", \"message\": \"{escaped}\"}}\n")
}

/// Run `args` against a fresh fake outbox that answers `answer`.
fn run_against(answer: Answer, args: &[&str]) -> (common::Ran, FakeOutbox) {
    let server = FakeOutbox::start(answer);
    let ran = Cmd::new(args).against(&server);
    (ran, server)
}

#[test]
fn a_message_after_the_separator_is_posted_as_it_is() {
    let (ran, server) = run_against(Answer::ok(), &["-t", ROOM, "--", "-dash first"]);
    ran.expect(0, "sent\n", "");
    assert_eq!(server.requests(), [post(ROOM, "-dash first")]);
}

#[test]
fn quiet_prints_nothing_and_a_missing_message_is_read_from_stdin() {
    let server = FakeOutbox::start(Answer::ok());
    let ran = Cmd::new(&["-q"]).stdin(b"from stdin\n").against(&server);
    ran.expect(0, "", "");
    assert_eq!(server.requests(), [post("matrix", "from stdin\\n")]);
}

#[test]
fn a_refusal_is_exit_1_with_the_reason_on_stderr() {
    let (ran, server) = run_against(Answer::refuse("boom"), &["-q", "hi"]);
    ran.expect(1, "", "iris-matrix-send: boom\n");
    assert_eq!(ran.stderr, "iris-matrix-send: boom\n");
    assert_eq!(server.requests().len(), 1);
}

const QUEUED: &str =
    r#"{"ok": true, "queued": true, "result": {"queued": true, "id": "1-1-x.json"}}"#;
const QUEUED_STDERR: &str = "queued: the homeserver is unreachable; the gateway will retry\n";

#[test]
fn a_queued_post_is_exit_0_with_one_stderr_line_and_nothing_on_stdout() {
    // not "sent": a caller that reads stdout for "sent" must not take it for a delivery
    let (ran, server) = run_against(Answer::Line(QUEUED.to_owned()), &["-t", ROOM, "hi"]);
    ran.expect(0, "", QUEUED_STDERR);
    assert_eq!(server.requests(), [post(ROOM, "hi")]);
    // quiet silences success, not the news that the post has not gone out yet
    let (ran, _) = run_against(Answer::Line(QUEUED.to_owned()), &["-q", "hi"]);
    ran.expect(0, "", QUEUED_STDERR);
}

#[test]
fn a_queued_reply_does_not_change_a_ping_or_the_other_exit_codes() {
    let (ran, _) = run_against(Answer::Line(QUEUED.to_owned()), &["--ping"]);
    ran.expect(0, "ready\n", "");
    let (ran, _) = run_against(Answer::refuse("boom"), &["hi"]);
    ran.expect(1, "", "iris-matrix-send: boom\n");
}

#[test]
fn a_request_that_is_not_valid_never_reaches_the_server() {
    let cases: [(&[&str], &[u8], &str); 6] = [
        (
            &["-t", "Telegram:1", "hi"],
            b"",
            "the target must be 'matrix', 'matrix:<room>[:<thread>]', 'push', '<platform>' or '<platform>:<chat_id>'\n",
        ),
        (&[], b"  ", "the message is empty\n"),
        (&[""], b"", "the message is empty\n"),
        (&["  \t"], b"", "the message is empty\n"),
        (&["--bogus"], b"", "unrecognized arguments: --bogus\n"),
        (
            &["--timeout", "abc", "hi"],
            b"",
            "argument --timeout: invalid float value: 'abc'\n",
        ),
    ];
    for (args, stdin, reason) in cases {
        let server = FakeOutbox::start(Answer::ok());
        let ran = Cmd::new(args).stdin(stdin).against(&server);
        ran.expect(2, "", &format!("iris-matrix-send: {reason}"));
        assert!(server.requests().is_empty(), "{args:?} reached the server");
    }
}

#[test]
fn a_usage_error_prints_the_usage_before_the_reason() {
    let ran = Cmd::new(&["--bogus"]).run();
    assert!(
        ran.stderr
            .starts_with("usage: iris-matrix-send [-h] [-q] [-t TARGET] [--socket SOCKET]\n"),
        "{}",
        ran.stderr
    );
}

#[test]
fn help_prints_the_options_on_stdout_and_exits_0() {
    for flag in ["--help", "-h"] {
        let ran = Cmd::new(&[flag]).run();
        assert_eq!((ran.code, ran.stderr.as_str()), (0, ""));
        for option in [
            "--socket SOCKET",
            "--timeout TIMEOUT",
            "--text-only",
            "--ping",
            "-q, --quiet",
            "-t, --to TARGET",
        ] {
            assert!(ran.stdout.contains(option), "{flag}: {option}");
        }
    }
}

#[test]
fn a_missing_socket_is_exit_3_and_hermes_is_never_run() {
    let dir = scratch();
    let bin = dir.join("bin");
    std::fs::create_dir_all(&bin).unwrap();
    let marker = dir.join("hermes-ran");
    let trap = bin.join("hermes");
    std::fs::write(&trap, format!("#!/bin/sh\ntouch {}\n", marker.display())).unwrap();
    std::fs::set_permissions(&trap, std::os::unix::fs::PermissionsExt::from_mode(0o755)).unwrap();
    let socket = dir.join("none.sock");
    let path = format!("{}:/usr/bin:/bin", bin.display());
    let ran = Cmd::new(&["hi"])
        .env("PATH", &path)
        .env("HERMES_MATRIX_OUTBOX", socket.to_str().unwrap())
        .run();
    assert_eq!(ran.code, 3, "{}", ran.stderr);
    assert!(
        ran.stderr.contains(&format!(
            "no gateway at {} (FileNotFoundError)",
            socket.display()
        )),
        "{}",
        ran.stderr
    );
    assert!(
        ran.stderr.contains("`hermes send`") && ran.stderr.contains("matrix-outbox"),
        "{}",
        ran.stderr
    );
    assert_eq!(ran.stdout, "");
    assert!(!marker.exists(), "hermes was run");
}

/// A socket file that exists and has nobody listening on it.
fn dead_socket(dir: &Scratch) -> String {
    let path = dir.join("dead.sock");
    drop(UnixListener::bind(&path).unwrap());
    path.to_str().unwrap().to_owned()
}

#[test]
fn a_socket_nobody_listens_on_is_exit_3_for_a_post_and_for_a_ping() {
    let dir = scratch();
    let dead = dead_socket(&dir);
    for args in [
        &["--socket", &dead, "hi"][..],
        &["--socket", &dead, "--ping"],
    ] {
        let ran = Cmd::new(args).run();
        assert_eq!(ran.code, 3, "{args:?}: {}", ran.stderr);
        assert!(
            ran.stderr.contains("(ConnectionRefusedError)") && !ran.stderr.trim().is_empty(),
            "{}",
            ran.stderr
        );
    }
    let missing = dir.join("absent.sock");
    let ran = Cmd::new(&["--ping"])
        .env("HERMES_MATRIX_OUTBOX", missing.to_str().unwrap())
        .run();
    assert_eq!(ran.code, 3);
    assert!(ran.stderr.contains("no gateway"), "{}", ran.stderr);
}

#[test]
fn the_socket_comes_from_the_environment_when_it_is_not_given() {
    let server = FakeOutbox::start(Answer::ok());
    Cmd::new(&["one"]).via_env(&server).expect(0, "sent\n", "");
    // the variable wins over the runtime directory
    let other = scratch();
    let ran = Cmd::new(&["two"])
        .env("HERMES_MATRIX_OUTBOX", server.socket_str())
        .env("XDG_RUNTIME_DIR", other.path().to_str().unwrap())
        .run();
    ran.expect(0, "sent\n", "");
    assert_eq!(
        server.requests(),
        [post("matrix", "one"), post("matrix", "two")]
    );
    // the runtime directory holds the socket under its own name
    let dir = scratch();
    let socket = dir.join("hermes-matrix-outbox.sock");
    let runtime = dir.path().to_str().unwrap().to_owned();
    let by_runtime = FakeOutbox::start_in(dir, socket, Answer::ok());
    Cmd::new(&["three"])
        .env("XDG_RUNTIME_DIR", &runtime)
        .run()
        .expect(0, "sent\n", "");
    assert_eq!(by_runtime.requests(), [post("matrix", "three")]);
    // an empty variable counts as unset, and --socket beats both
    let ran = Cmd::new(&["--socket", server.socket_str(), "four"])
        .env("HERMES_MATRIX_OUTBOX", "/nonexistent/x")
        .run();
    ran.expect(0, "sent\n", "");
}

#[test]
fn a_ping_asks_whether_the_gateway_could_send_and_sends_nothing() {
    let server = FakeOutbox::start(Answer::Line(r#"{"ok": true}"#.to_owned()));
    Cmd::new(&["--ping"])
        .against(&server)
        .expect(0, "ready\n", "");
    Cmd::new(&["-q", "--ping"])
        .against(&server)
        .expect(0, "", "");
    // the message, the target and stdin are ignored by a ping
    Cmd::new(&["--ping", "-t", "Telegram:1", ""])
        .against(&server)
        .expect(0, "ready\n", "");
    assert_eq!(server.requests(), ["{\"type\": \"ping\"}\n"; 3]);
}

#[test]
fn a_ping_that_is_not_ready_is_exit_1_with_the_reason_on_stderr() {
    let reason = "the gateway's Matrix adapter is not connected";
    let (ran, _) = run_against(Answer::refuse(reason), &["--ping"]);
    ran.expect(1, "", &format!("iris-matrix-send: {reason}\n"));
    let (ran, _) = run_against(Answer::Line(r#"{"ok": false}"#.to_owned()), &["--ping"]);
    ran.expect(1, "", "iris-matrix-send: not ready\n");
}

#[test]
fn text_only_is_a_field_of_the_request_and_nothing_else_changes() {
    let server = FakeOutbox::start(Answer::ok());
    Cmd::new(&["--text-only", "MEDIA:/etc/hostname"])
        .against(&server)
        .expect(0, "sent\n", "");
    Cmd::new(&["MEDIA:/etc/hostname"])
        .against(&server)
        .expect(0, "sent\n", "");
    let plain = post("matrix", "MEDIA:/etc/hostname");
    let only = plain.replace("\"}\n", "\", \"text_only\": true}\n");
    assert_eq!(server.requests(), [only, plain]);
}

#[test]
fn a_dash_reads_stdin_even_for_text_that_looks_like_a_flag() {
    let server = FakeOutbox::start(Answer::ok());
    let ran = Cmd::new(&["-q", "--text-only", "-"])
        .stdin(b"--not-a-flag\n")
        .against(&server);
    ran.expect(0, "", "");
    assert_eq!(
        server.requests(),
        [post("matrix", "--not-a-flag\\n").replace("\"}\n", "\", \"text_only\": true}\n")]
    );
    let ran = Cmd::new(&["-q", "-"]).stdin(b"  ").against(&server);
    ran.expect(2, "", "iris-matrix-send: the message is empty\n");
    assert_eq!(server.requests().len(), 1);
}

#[test]
fn text_is_json_escaped_like_python_and_line_ends_are_kept() {
    let server = FakeOutbox::start(Answer::ok());
    Cmd::new(&["-q"])
        .stdin("caf\u{e9} \u{1f600}\r\nq\"b\\t\t\u{7f}".as_bytes())
        .against(&server)
        .expect(0, "", "");
    assert_eq!(
        server.requests(),
        [post(
            "matrix",
            "caf\\u00e9 \\ud83d\\ude00\\r\\nq\\\"b\\\\t\\t\\u007f"
        )]
    );
}

/// A message of `chars` copies of `c`, sent on stdin to a target of `matrix`.
fn send_filler(c: char, chars: usize) -> (common::Ran, FakeOutbox) {
    let server = FakeOutbox::start(Answer::ok());
    let text: String = std::iter::repeat_n(c, chars).collect();
    let ran = Cmd::new(&["-q"]).stdin(text.as_bytes()).against(&server);
    (ran, server)
}

#[test]
fn a_message_at_the_size_limit_is_sent_and_one_byte_over_is_not() {
    const LIMIT: usize = 256 * 1024;
    const FRAME: usize = 36; // the request for the home room with an empty message
    let (ran, server) = send_filler('x', LIMIT - FRAME);
    ran.expect(0, "", "");
    assert_eq!(server.request_sizes(), [LIMIT]);
    let (ran, server) = send_filler('x', LIMIT - FRAME + 1);
    ran.expect(
        2,
        "",
        "iris-matrix-send: the message is too large (256 KiB once JSON-encoded)\n",
    );
    assert!(server.requests().is_empty());
}

#[test]
fn the_limit_counts_the_json_escaped_size_not_the_utf8_size() {
    // 43684 of U+00E9 is 262104 bytes escaped (6 each) plus the frame: under the limit
    let (ran, server) = send_filler('\u{e9}', 43_684);
    ran.expect(0, "", "");
    assert_eq!(server.request_sizes(), [262_140]);
    // 50 000 of U+0928 is 150 KB as UTF-8 and 300 KB escaped
    let (ran, server) = send_filler('\u{928}', 50_000);
    ran.expect(
        2,
        "",
        "iris-matrix-send: the message is too large (256 KiB once JSON-encoded)\n",
    );
    assert!(server.requests().is_empty());
    // a plain 200 KB message is fine
    let (ran, _) = send_filler('a', 200_000);
    ran.expect(0, "", "");
}

#[test]
fn a_message_far_over_the_limit_is_refused_without_reading_all_of_stdin() {
    let (ran, server) = send_filler('x', 3 * 1024 * 1024);
    ran.expect(
        2,
        "",
        "iris-matrix-send: the message is too large (256 KiB once JSON-encoded)\n",
    );
    assert!(server.requests().is_empty());
}

#[test]
fn a_gateway_that_accepts_and_never_answers_ends_in_a_timeout() {
    let server = FakeOutbox::start(Answer::Silent(Duration::from_secs(4)));
    let ran = Cmd::new(&["--timeout", "0.3", "hi"]).against(&server);
    ran.expect(
        1,
        "",
        "iris-matrix-send: send failed (TimeoutError: timed out)\n",
    );
    assert!(ran.took < Duration::from_secs(3), "took {:?}", ran.took);
    let ran = Cmd::new(&["--timeout", "0.3", "--ping"]).against(&server);
    ran.expect(
        1,
        "",
        "iris-matrix-send: send failed (TimeoutError: timed out)\n",
    );
}

#[test]
fn a_reply_that_is_not_an_answer_is_a_failure_that_says_so() {
    let cases: [(Answer, i32, &str); 6] = [
        (
            Answer::Close,
            1,
            "iris-matrix-send: the gateway closed the connection without a reply\n",
        ),
        (
            Answer::Raw(b"garbage\n".to_vec()),
            1,
            "iris-matrix-send: the gateway sent a reply that is not JSON\n",
        ),
        (
            Answer::Raw(b"[1]\n".to_vec()),
            1,
            "iris-matrix-send: unexpected reply\n",
        ),
        (
            Answer::Line(r#"{"ok": false}"#.to_owned()),
            1,
            "iris-matrix-send: send failed\n",
        ),
        (Answer::Line(r#"{"ok": 1}"#.to_owned()), 0, ""),
        (Answer::Raw(b"{\"ok\": true}".to_vec()), 0, ""),
    ];
    for (answer, code, stderr) in cases {
        let (ran, _) = run_against(answer, &["-q", "hi"]);
        ran.expect(code, "", stderr);
    }
}

#[test]
fn the_argument_grammar_is_argparses() {
    let to_room = post("matrix:!r:x", "hi");
    let cases: [(&[&str], String); 9] = [
        (
            &["--tex", "hi"],
            post("matrix", "hi").replace("\"}\n", "\", \"text_only\": true}\n"),
        ),
        (&["--to=matrix:!r:x", "hi"], to_room.clone()),
        (&["-t=matrix:!r:x", "hi"], to_room.clone()),
        (&["-tmatrix:!r:x", "hi"], to_room.clone()),
        (&["-qt", "matrix:!r:x", "hi"], to_room.clone()),
        (&["hi", "-t", "matrix:!r:x"], to_room.clone()),
        (&["--ti", "5", "hi"], post("matrix", "hi")),
        (&["--", "hi"], post("matrix", "hi")),
        (&["-5"], post("matrix", "-5")),
    ];
    for (args, want) in cases {
        let (ran, server) = run_against(Answer::ok(), args);
        ran.expect(
            0,
            if args.contains(&"-q") || args.contains(&"-qt") {
                ""
            } else {
                "sent\n"
            },
            "",
        );
        assert_eq!(server.requests(), [want], "{args:?}");
    }
}

#[test]
fn a_timeout_that_is_not_a_positive_number_is_a_usage_error() {
    for bad in ["0", "-1", "nan", "inf", "1e300"] {
        let (ran, server) = run_against(Answer::ok(), &["--timeout", bad, "hi"]);
        assert_eq!(ran.code, 2, "{bad}: {}", ran.stderr);
        assert!(
            ran.stderr.contains("the timeout must be above zero"),
            "{bad}: {}",
            ran.stderr
        );
        assert!(server.requests().is_empty());
    }
}

#[test]
fn stdin_that_is_not_utf8_is_refused_without_a_send() {
    let server = FakeOutbox::start(Answer::ok());
    let ran = Cmd::new(&[]).stdin(b"a\xffb").against(&server);
    ran.expect(2, "", "iris-matrix-send: the message is not valid UTF-8\n");
    assert!(server.requests().is_empty());
}

const FELL_BACK: &str = r#"{"ok": true, "result": {"success": true, "fallback": "matrix", "reason": "the push adapter is not connected"}}"#;
const FELL_BACK_QUEUED: &str = r#"{"ok": true, "queued": true, "result": {"queued": true, "id": "1-1-x.json", "fallback": "matrix", "reason": "the push adapter is not connected"}}"#;
const FELL_BACK_STDERR: &str = "fell back to Matrix: the push adapter is not connected\n";

#[test]
fn a_push_is_a_post_to_the_push_target_and_prints_sent() {
    let (ran, server) = run_against(Answer::ok(), &["-t", "push", "hi"]);
    ran.expect(0, "sent\n", "");
    assert_eq!(server.requests(), [post("push", "hi")]);
}

#[test]
fn a_push_that_fell_back_is_exit_0_sent_and_one_stderr_line() {
    let (ran, _) = run_against(Answer::Line(FELL_BACK.to_owned()), &["-t", "push", "hi"]);
    ran.expect(0, "sent\n", FELL_BACK_STDERR);
    // quiet silences the success, not the news that it went elsewhere
    let (ran, _) = run_against(
        Answer::Line(FELL_BACK.to_owned()),
        &["-q", "-t", "push", "hi"],
    );
    ran.expect(0, "", FELL_BACK_STDERR);
}

#[test]
fn a_push_that_fell_back_into_the_retry_queue_says_queued_not_sent() {
    let (ran, _) = run_against(
        Answer::Line(FELL_BACK_QUEUED.to_owned()),
        &["-t", "push", "hi"],
    );
    ran.expect(0, "", &format!("{QUEUED_STDERR}{FELL_BACK_STDERR}"));
}

#[test]
fn a_push_that_both_paths_refused_is_exit_1() {
    let (ran, _) = run_against(Answer::refuse("both down"), &["-t", "push", "hi"]);
    ran.expect(1, "", "iris-matrix-send: both down\n");
}

#[test]
fn a_channel_post_and_ping_name_the_platform_and_chat() {
    let (ran, server) = run_against(Answer::ok(), &["-t", "telegram:-100123", "hi"]);
    ran.expect(0, "sent\n", "");
    assert_eq!(server.requests(), [post("telegram:-100123", "hi")]);
    let server = FakeOutbox::start(Answer::Line(r#"{"ok": true}"#.to_owned()));
    Cmd::new(&["--ping", "-t", "discord"])
        .against(&server)
        .expect(0, "ready\n", "");
    assert_eq!(
        server.requests(),
        ["{\"type\": \"ping\", \"target\": \"discord\"}\n"]
    );
    // a target of the wrong shape never reaches the gateway
    let (ran, server) = run_against(Answer::ok(), &["-t", "telegram:", "hi"]);
    assert_eq!(ran.code, 2);
    assert!(server.requests().is_empty());
}

#[test]
fn a_push_ping_names_the_target_and_reports_a_fallback() {
    let server = FakeOutbox::start(Answer::Line(r#"{"ok": true}"#.to_owned()));
    Cmd::new(&["--ping", "-t", "push"])
        .against(&server)
        .expect(0, "ready\n", "");
    assert_eq!(
        server.requests(),
        ["{\"type\": \"ping\", \"target\": \"push\"}\n"]
    );
    let fell =
        r#"{"ok": true, "fallback": "matrix", "reason": "the push adapter is not connected"}"#;
    let (ran, _) = run_against(Answer::Line(fell.to_owned()), &["--ping", "-t", "push"]);
    ran.expect(0, "ready\n", FELL_BACK_STDERR);
    let (ran, _) = run_against(Answer::refuse("neither"), &["--ping", "-t", "push"]);
    ran.expect(1, "", "iris-matrix-send: neither\n");
}

#[test]
fn an_uncertain_push_is_exit_0_sent_with_one_stderr_line() {
    let reply = r#"{"ok": true, "result": {"success": true, "platform": "push", "uncertain": true, "reason": "push send still running after 20s"}}"#;
    let stderr = "push unconfirmed: push send still running after 20s\n";
    let (ran, _) = run_against(Answer::Line(reply.to_owned()), &["-t", "push", "hi"]);
    ran.expect(0, "sent\n", stderr);
    let (ran, _) = run_against(Answer::Line(reply.to_owned()), &["-q", "-t", "push", "hi"]);
    ran.expect(0, "", stderr);
}
