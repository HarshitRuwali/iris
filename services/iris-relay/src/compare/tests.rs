//! `compare` over made-up journals written in the exact shapes of the Python relay's log lines
//! (each wording is copied from `iris_voice_relay.py`), and the shadow's lines to match.
//! The `engine_parity` test feeds it the real relay's lines too.

use super::*;

/// A shadow line for a `wake` session of `text_len` characters that went to the model.
fn shadow(session: u64, text_len: u64) -> ShadowLine {
    let mut line = ShadowLine::bare(session, 1_700_000_000, "fast");
    line.origin = "wake".into();
    line.test = "no".into();
    line.wake = "name".into();
    line.name_at = "none".into();
    line.call = "off".into();
    line.gate = "none".into();
    line.text_len = text_len;
    line.words = 3;
    line
}

fn local(session: u64, text_len: u64, intent: &str) -> ShadowLine {
    let mut line = shadow(session, text_len);
    line.route = "local".into();
    line.intent = intent.into();
    line
}

fn render(lines: &[ShadowLine]) -> String {
    lines.iter().map(|l| format!("{}\n", l.render())).collect()
}

fn run(shadow_lines: &[ShadowLine], journal: &str) -> String {
    compare(&render(shadow_lines), journal, false)
}

fn row(report: &str, session: u64) -> &str {
    let key = format!("compare: session={session} ");
    report
        .lines()
        .find(|l| l.starts_with(&key))
        .unwrap_or("<no row>")
}

fn totals(report: &str) -> &str {
    report
        .lines()
        .find(|l| l.starts_with("compare: totals"))
        .unwrap_or("<no totals>")
}

#[test]
fn a_handled_session_agrees_when_the_route_and_command_are_the_same() {
    let journal = "\
10:00:00 session (15 chars)
10:00:00 local time (3 ms)
10:00:05 session (30 chars)
10:00:05 fast: route hermes
10:00:06 run r1 (1 in parallel) on claude-haiku-5-5
10:00:09 latency: first_text=1.2 first_audio=2.0 synth=0.4 run=3.1 path=hermes listen=0.5 fast=0.3
";
    let report = run(&[local(1, 15, "time"), shadow(2, 30)], journal);
    assert_eq!(row(&report, 1), "compare: session=1 agree", "{report}");
    assert_eq!(row(&report, 2), "compare: session=2 agree", "{report}");
    assert!(
        totals(&report).contains("agree=2 differ=0 cannot-compare=0 journal-only=0"),
        "{report}"
    );
}

#[test]
fn a_route_or_a_command_that_differs_is_named() {
    let journal = "\
10:00:00 session (15 chars)
10:00:00 local pause (3 ms)
10:00:05 session (30 chars)
10:00:05 fast: route hermes
";
    let report = run(&[local(1, 15, "time"), local(2, 30, "time")], journal);
    let first = row(&report, 1);
    assert!(first.contains("differ fields=intent"), "{report}");
    assert!(
        first.contains("shadow=[route=local intent=time")
            && first.contains("python=[route=local intent=pause"),
        "{report}"
    );
    // the shadow says a command, the relay sent it to the fast tier
    let second = row(&report, 2);
    assert!(second.contains("differ fields=route"), "{report}");
    assert!(second.contains("python=[route=fast"), "{report}");
}

#[test]
fn a_lone_local_line_after_a_session_for_the_model_is_not_called_a_difference() {
    // a heard session that ran a command has no opening line, and the fast tier's lines come
    // late: the line may be the next session's
    let mut heard = local(2, 11, "pause");
    heard.origin = "heard".into();
    let journal = "\
10:00:00 session (30 chars)
10:00:01 local pause (3 ms)
";
    let report = run(&[shadow(1, 30), heard], journal);
    assert!(
        row(&report, 1).contains("agree unchecked=route"),
        "{report}"
    );
    assert!(row(&report, 2).contains("cannot-compare"), "{report}");
}

#[test]
fn a_heard_session_that_ran_a_command_is_known_from_its_local_line_alone() {
    let mut heard = local(1, 13, "pause");
    heard.origin = "heard".into();
    let mut armed = local(2, 9, "volume_up");
    armed.origin = "armed".into();
    let journal = "\
10:00:00 local pause (3 ms)
10:00:03 local volume_up (3 ms)
";
    let report = run(&[heard, armed], journal);
    assert_eq!(row(&report, 1), "compare: session=1 agree", "{report}");
    assert_eq!(row(&report, 2), "compare: session=2 agree", "{report}");
    // a wake session with its opening line and a heard one after it stay apart
    let mut heard = local(2, 13, "next");
    heard.origin = "heard".into();
    let journal = "\
10:00:00 session (15 chars)
10:00:00 local time (3 ms)
10:00:03 local next (3 ms)
";
    let report = run(&[local(1, 15, "time"), heard], journal);
    assert!(totals(&report).contains("agree=2 differ=0"), "{report}");
}

#[test]
fn the_voiceprint_gate_is_compared_by_its_reason() {
    let mut busy = local(1, 15, "time");
    busy.gate = "busy".into();
    let journal = "\
10:00:00 voiceprint: wake score 0.31 busy room: his voice reason=busy
10:00:00 session (15 chars)
10:00:00 local time (3 ms)
";
    assert_eq!(
        row(&run(&[busy.clone()], journal), 1),
        "compare: session=1 agree"
    );
    // another reason
    let other = journal.replace("reason=busy", "reason=weak");
    assert!(row(&run(&[busy.clone()], &other), 1).contains("differ fields=gate"));
    // the shadow says judged and the relay logged no voiceprint line: the scorer was silent or
    // off, which proves nothing
    let none = "10:00:00 session (15 chars)\n10:00:00 local time (3 ms)\n";
    let report = run(&[busy.clone()], none);
    assert!(row(&report, 1).contains("agree unchecked=gate"), "{report}");
    // the relay judged and the shadow did not
    let quiet = local(1, 15, "time");
    assert!(row(&run(&[quiet], journal), 1).contains("differ fields=gate"));
    // an older relay's line has no reason, and the shadow's judging is then enough
    let older = "\
10:00:00 voiceprint: wake score 0.31 busy room: his voice
10:00:00 session (15 chars)
10:00:00 local time (3 ms)
";
    assert_eq!(
        row(&run(&[busy.clone()], older), 1),
        "compare: session=1 agree"
    );
    // no answer from the scorer means it was judged
    let silent = "\
10:00:00 voiceprint: no answer (FileNotFoundError)
10:00:00 session (15 chars)
10:00:00 local time (3 ms)
";
    assert_eq!(row(&run(&[busy], silent), 1), "compare: session=1 agree");
}

#[test]
fn a_session_the_gate_dropped_has_only_the_gates_line() {
    let mut judged = shadow(1, 15);
    judged.gate = "name-last".into();
    let journal = "\
10:00:00 voiceprint: wake score -0.22 busy room: dropped, not his voice reason=name-last
10:00:04 session (30 chars)
10:00:04 fast: route hermes
";
    let report = run(&[judged, shadow(2, 30)], journal);
    assert_eq!(row(&report, 1), "compare: session=1 agree", "{report}");
    assert_eq!(row(&report, 2), "compare: session=2 agree", "{report}");
}

#[test]
fn drops_skips_and_call_mode_are_paired_by_their_kind_origin_and_words() {
    let mut dropped = ShadowLine::bare(1, 5, "dropped:no-command");
    dropped.origin = "heard".into();
    dropped.test = "no".into();
    dropped.words = 4;
    let mut skipped = shadow(2, 4);
    skipped.route = "skipped:filler".into();
    skipped.words = 2;
    let mut call = shadow(3, 20);
    call.route = "dropped:call".into();
    call.words = 5;
    call.call = "on".into();
    let journal = "\
10:00:00 heard session dropped (no media command, 4 words)
10:00:02 session skipped (filler only, 2 words)
10:00:04 call mode: wake session dropped (5 words)
";
    let report = run(&[dropped, skipped, call], journal);
    assert!(
        totals(&report).contains("agree=3 differ=0 cannot-compare=0 journal-only=0"),
        "{report}"
    );
    // a drop with another origin or word count is not that session
    let other = "10:00:00 armed session dropped (no media command, 4 words)\n";
    let mut dropped = ShadowLine::bare(1, 5, "dropped:no-command");
    dropped.origin = "heard".into();
    dropped.test = "no".into();
    dropped.words = 4;
    let report = run(&[dropped], other);
    assert!(totals(&report).contains("agree=0"), "{report}");
    assert!(
        report.contains("journal-only event=dropped origin=armed words=4"),
        "{report}"
    );
}

#[test]
fn a_session_the_relay_deleted_is_the_shadows_gone_and_the_journals_drop() {
    let gone = ShadowLine::bare(1, 0, "gone");
    let journal = "10:00:00 heard session dropped (no media command, 4 words)\n";
    let report = run(std::slice::from_ref(&gone), journal);
    assert_eq!(row(&report, 1), "compare: session=1 agree", "{report}");
    // a drop the shadow never saw is a journal-only event, with the reason
    let report = run(&[], journal);
    assert!(
        report.contains("journal-only event=dropped origin=heard words=4"),
        "{report}"
    );
    assert!(report.contains("deletes a session it drops"), "{report}");
    // a gone file with no drop in the journal cannot be compared
    let report = run(&[gone], "");
    assert!(row(&report, 1).contains("cannot-compare"), "{report}");
}

#[test]
fn a_request_said_as_several_commands_is_compared_by_how_many() {
    let mut two = shadow(1, 30);
    two.route = "compound".into();
    two.intent = "lamp_on+next".into();
    let journal = "\
10:00:00 session (30 chars)
10:00:00 local: 2 commands in one request
10:00:00 local: 2 commands done (4 ms)
";
    assert_eq!(
        row(&run(&[two.clone()], journal), 1),
        "compare: session=1 agree"
    );
    let three = journal.replace("2 commands in", "3 commands in");
    assert!(row(&run(&[two], &three), 1).contains("differ fields=intent"));
}

#[test]
fn the_focus_and_the_listener_intent_lines_belong_to_the_session_after_them() {
    // the relay resolves a session before it routes it: these lines come first
    let mut line = local(2, 12, "lamp_look");
    line.listener = "ignored:unknown-name".into();
    let journal = "\
10:00:00 session (15 chars)
10:00:00 local time (3 ms)
10:00:05 listener intent ignored (unknown name)
10:00:05 focus lamp: lamp_look
10:00:05 session (12 chars)
10:00:05 local lamp_look (3 ms)
";
    let report = run(&[local(1, 15, "time"), line], journal);
    assert_eq!(row(&report, 1), "compare: session=1 agree", "{report}");
    assert_eq!(row(&report, 2), "compare: session=2 agree", "{report}");
    // the shadow says the intent was ignored for another reason
    let mut other = local(2, 12, "lamp_look");
    other.listener = "ignored:bad-n".into();
    assert!(
        row(&run(&[local(1, 15, "time"), other], journal), 2).contains("differ fields=listener")
    );
    // the shadow says it was valid and the relay says it was ignored
    let report = run(&[local(1, 15, "time"), local(2, 12, "lamp_look")], journal);
    assert!(
        row(&report, 2).contains("differ fields=listener"),
        "{report}"
    );
}

#[test]
fn the_relays_drift_note_is_the_shadows_disagreement() {
    let mut off = local(1, 15, "time");
    off.listener = "time".into();
    off.agree = "no".into();
    let noted = "\
10:00:00 session (15 chars)
10:00:00 local time (3 ms)
10:00:00 listener intent differs (listener=time relay=none)
";
    assert_eq!(
        row(&run(&[off.clone()], noted), 1),
        "compare: session=1 agree"
    );
    let mut same = off.clone();
    same.agree = "yes".into();
    assert!(row(&run(&[same], noted), 1).contains("differ fields=agree"));
    // an older relay never wrote the note, which proves nothing
    let older = "10:00:00 session (15 chars)\n10:00:00 local time (3 ms)\n";
    assert!(row(&run(&[off], older), 1).contains("unchecked=agree"));
}

#[test]
fn a_bent_command_means_the_relay_saw_music_play() {
    let mut line = shadow(1, 9);
    line.if_playing = "local:pause".into();
    let journal = "\
10:00:00 local: a bent pause while music plays
10:00:00 session (9 chars)
10:00:00 local pause (3 ms)
";
    assert_eq!(
        row(&run(&[line.clone()], journal), 1),
        "compare: session=1 agree"
    );
    // with no music the shadow's first answer is the one
    let silent = "10:00:00 session (9 chars)\n10:00:00 fast: route hermes\n";
    assert_eq!(row(&run(&[line], silent), 1), "compare: session=1 agree");
}

#[test]
fn a_test_session_and_the_questions_and_failures_have_lines_of_their_own() {
    let mut test = shadow(1, 15);
    test.test = "yes".into();
    test.route = "test:local".into();
    test.intent = "time".into();
    let journal = "\
10:00:00 test session
10:00:00 test: local time would run do_time, not run [1700000000123]
10:00:03 answer yes to confirm
10:00:06 error: ValueError: boom
10:00:06 unreadable session moved to /x/1.json.bad
";
    let mut answered = shadow(2, 3);
    answered.answer = "yes".into();
    let bad = ShadowLine::bare(3, 5, "unreadable:not-json");
    let report = run(&[test, answered, bad], journal);
    assert!(
        totals(&report).contains("agree=3 differ=0 cannot-compare=0 journal-only=0"),
        "{report}"
    );
    // the test would be dropped
    let mut dropped = shadow(1, 15);
    dropped.test = "yes".into();
    dropped.route = "test:dropped".into();
    let journal = "10:00:00 test session\n10:00:00 test: heard session would be dropped\n";
    assert_eq!(
        row(&run(&[dropped], journal), 1),
        "compare: session=1 agree"
    );
}

#[test]
fn a_session_one_side_lacks_is_stepped_over() {
    // the relay logged nothing for the second (an older build, or the journal was cut), and the
    // fourth has no shadow line
    let journal = "\
10:00:00 session (11 chars)
10:00:01 fast: route hermes
10:00:20 session (44 chars)
10:00:21 fast: route hermes
10:00:30 session (55 chars)
10:00:31 fast: route hermes
";
    let report = run(
        &[
            shadow(1, 11),
            shadow(2, 22),
            shadow(3, 33),
            shadow(4, 44),
            shadow(5, 55),
        ],
        journal,
    );
    assert!(row(&report, 1).ends_with("agree"), "{report}");
    assert!(row(&report, 2).contains("cannot-compare"), "{report}");
    assert!(row(&report, 3).contains("cannot-compare"), "{report}");
    assert!(row(&report, 4).ends_with("agree"), "{report}");
    assert!(row(&report, 5).ends_with("agree"), "{report}");
    // and a journal event with no shadow session in the middle
    let journal = "\
10:00:00 session (11 chars)
10:00:10 session (77 chars)
10:00:20 session (33 chars)
";
    let report = run(&[shadow(1, 11), shadow(3, 33)], journal);
    assert!(totals(&report).contains("journal-only=1"), "{report}");
    assert!(
        report.contains("journal-only event=session chars=77"),
        "{report}"
    );
}

#[test]
fn a_journal_the_relay_wrote_in_an_older_version_is_never_an_error() {
    // no route line at all: nothing to compare but the pairing
    let report = run(&[shadow(1, 15)], "10:00:00 session (15 chars)\n");
    assert!(
        row(&report, 1).contains("agree unchecked=route"),
        "{report}"
    );
    // lines this version does not know are counted, not fatal
    let journal = "\
10:00:00 relay up, spool /x, speaker device id found
10:00:00 something a later version logs
10:00:00 session (15 chars)
10:00:00 and another new line
10:00:01 local time (3 ms)
";
    let report = run(&[local(1, 15, "time")], journal);
    assert_eq!(row(&report, 1), "compare: session=1 agree", "{report}");
    assert!(totals(&report).contains("unknown-lines=3"), "{report}");
    // a journal with nothing the parser knows leaves every session unpaired, with a reason
    let report = run(&[shadow(1, 15)], "garbage\n\n   \n");
    assert!(row(&report, 1).contains("cannot-compare"), "{report}");
    assert!(totals(&report).contains("unparsed-lines=1"), "{report}");
}

#[test]
fn nothing_in_either_input_stops_it() {
    let nasty = [
        "",
        "\n\n",
        "]: ",
        "]: 10:00:00",
        "]: 10:00:00 ",
        "10:00:00",
        "10:00:00 ",
        "10:00:00 session (",
        "10:00:00 session ( chars)",
        "10:00:00 session (18446744073709551616 chars)",
        "10:00:00 session (-5 chars)",
        "10:00:00 local ",
        "10:00:00 local  (1 ms)",
        "10:00:00 local: ",
        "10:00:00 local: x commands in one request",
        "10:00:00 call mode: ",
        "10:00:00 call mode: wake session dropped (",
        "10:00:00  session dropped (",
        "10:00:00 voiceprint: ",
        "10:00:00 voiceprint: wake score",
        "10:00:00 focus ",
        "10:00:00 focus lamp: ",
        "10:00:00 listener intent ignored (",
        "10:00:00 latency: ",
        "10:00:00 \u{0}\u{1}\u{2}",
        "99:99:99 session (5 chars)",
        "10:00:00 session (5 chars) trailing",
        "dd:dd:dd session (5 chars)",
        "shadow: ",
        "shadow: session=1",
        "shadow: session=a taken=b",
        "\u{feff}10:00:00 session (5 chars)",
        "10:00:00 session \u{e9}\u{4e2d} (5 chars)",
    ];
    let long = "x".repeat(100_000);
    for line in nasty.iter().copied().chain([long.as_str()]) {
        for journal in [
            line.to_string(),
            format!("{line}\n{line}\n10:00:00 session (5 chars)\n"),
        ] {
            let report = compare(&format!("{line}\n"), &journal, false);
            assert!(report.contains("compare: totals"), "{line:?}");
        }
    }
}

#[test]
fn the_shadow_lines_may_come_in_the_journal_stream_itself() {
    let mixed = format!(
        "{}\n10:00:00 session (15 chars)\n10:00:00 local time (3 ms)\n",
        local(1, 15, "time").render()
    );
    let together = compare("", &mixed, false);
    assert_eq!(row(&together, 1), "compare: session=1 agree", "{together}");
    // both inputs may hold the same line: a session is counted once
    let twice = compare(&render(&[local(1, 15, "time")]), &mixed, false);
    assert!(totals(&twice).contains("sessions=1 agree=1"), "{twice}");
}

#[test]
fn only_differ_leaves_out_the_agreeing_sessions_and_keeps_the_totals() {
    let journal = "\
10:00:00 session (15 chars)
10:00:00 local time (3 ms)
10:00:05 session (16 chars)
10:00:05 local pause (3 ms)
";
    let all = run(&[local(1, 15, "time"), local(2, 16, "next")], journal);
    let few = compare(
        &render(&[local(1, 15, "time"), local(2, 16, "next")]),
        journal,
        true,
    );
    assert!(all.contains("session=1 agree") && all.contains("session=2 differ"));
    assert!(
        !few.contains("session=1 agree") && few.contains("session=2 differ"),
        "{few}"
    );
    assert_eq!(totals(&all), totals(&few));
}

#[test]
fn journal_formats_with_a_prefix_are_read_after_it() {
    let journal = "\
Dec 02 10:00:00 deskbox python3[123]: 10:00:00 session (15 chars)
Dec 02 10:00:00 deskbox python3[123]: 10:00:00 local time (3 ms)
Dec 02 10:00:01 deskbox systemd[1]: some unrelated line
";
    let report = run(&[local(1, 15, "time")], journal);
    assert_eq!(row(&report, 1), "compare: session=1 agree", "{report}");
    assert!(totals(&report).contains("unparsed-lines=1"), "{report}");
}

#[test]
fn a_test_session_the_journal_has_no_evidence_for_is_not_called_a_difference() {
    let mut test = shadow(1, 15);
    test.test = "yes".into();
    test.route = "test:gateway".into();
    // a silent test run through Hermes logs nothing of its own
    let report = run(&[test], "10:00:00 test session\n");
    assert!(
        row(&report, 1).contains("agree unchecked=route"),
        "{report}"
    );
}

#[test]
fn the_report_says_how_it_paired() {
    let report = run(
        &[local(1, 15, "time")],
        "10:00:00 session (15 chars)\n10:00:00 local time (3 ms)\n",
    );
    assert!(
        report.contains("compare: pairing paired=1 keyed-by-length=1"),
        "{report}"
    );
}
