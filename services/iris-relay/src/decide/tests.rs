//! The decision tables: a session in, the expected line out.
//!
//! Each row names the fields it pins; the others are not asserted, so a row says exactly what it
//! is about. Sequences (`Rig`) carry the model from one session to the next. The decisions are
//! the Python relay's, which the `engine_parity` test of the crate compares with the real relay.

use super::*;
use crate::model::{CallFile, Model, World};
use iris_intents::LearnedAliases;
use iris_spool::{parse, ParseError};
use std::collections::HashMap;

const T0: f64 = 1_000_000.0;

/// The fields of a rendered line, by name.
struct Fields {
    line: String,
    map: HashMap<String, String>,
}

impl Fields {
    fn of(line: &ShadowLine) -> Fields {
        let line_text = line.render();
        let map = line_text
            .strip_prefix("shadow: ")
            .unwrap_or_default()
            .split(' ')
            .filter_map(|kv| kv.split_once('='))
            .map(|(k, v)| (k.to_string(), v.to_string()))
            .collect();
        Fields {
            line: line_text,
            map,
        }
    }

    fn get(&self, key: &str) -> &str {
        self.map.get(key).map_or("<missing>", String::as_str)
    }

    /// Every `(field, value)` must hold.
    fn is(&self, want: &[(&str, &str)]) {
        for (key, value) in want {
            assert_eq!(self.get(key), *value, "{key} in {}", self.line);
        }
    }
}

/// A session json.
fn body(text: &str, origin: &str, more: &str) -> String {
    let comma = if more.is_empty() { "" } else { "," };
    format!(
        r#"{{"text":{},"audio":"1.wav","origin":"{origin}"{comma}{more}}}"#,
        serde_json::Value::from(text)
    )
}

fn engine(env: &[(&str, &str)]) -> Engine {
    let mut all = vec![
        ("HOME", "/home/u"),
        ("IRIS_DATA_DIR", "/srv/iris-test"),
        ("XDG_STATE_HOME", "/srv/state"),
    ];
    all.extend_from_slice(env);
    let settings =
        Settings::from_env(&iris_core::paths::Env::from_pairs(all, Some(1000))).expect("settings");
    Engine::new(settings, Matcher::builtin(LearnedAliases::none()))
}

/// An engine, a model and a clock, fed one file at a time.
struct Rig {
    engine: Engine,
    model: Model,
    ms: u64,
    now: f64,
    world: World,
}

impl Rig {
    fn new(env: &[(&str, &str)]) -> Rig {
        Rig {
            engine: engine(env),
            model: Model::default(),
            ms: 1_700_000_000_000,
            now: T0,
            world: World::default(),
        }
    }

    /// The decision for a file with this content, `after` seconds after the last one.
    fn after(&mut self, after: f64, content: &str) -> Fields {
        self.ms += 1;
        self.now += after;
        let obs = Observation {
            ms: self.ms,
            taken_at: self.now,
            bad: false,
            kept: parse(content.as_bytes()),
        };
        Fields::of(&self.engine.decide(&mut self.model, &obs, &self.world))
    }

    fn feed(&mut self, content: &str) -> Fields {
        self.after(1.0, content)
    }

    /// One session of `text` and `origin`, with extra json keys.
    fn say(&mut self, text: &str, origin: &str, more: &str) -> Fields {
        self.feed(&body(text, origin, more))
    }
}

fn once(text: &str, origin: &str, more: &str) -> Fields {
    Rig::new(&[]).say(text, origin, more)
}

#[test]
fn a_local_command_of_each_origin_runs_or_is_dropped_by_the_rules_of_its_origin() {
    // (text, origin, route, intent)
    for (text, origin, route, intent) in [
        ("what time is it", "wake", "local", "time"),
        ("what time is it", "follow", "local", "time"),
        ("what time is it", "armed", "dropped:no-command", "none"),
        ("what time is it", "heard", "dropped:no-command", "none"),
        // the media word "music" is in what was said
        ("pause the music", "heard", "local", "pause"),
        ("pause", "heard", "dropped:no-command", "none"),
        ("stop the song", "heard", "local", "pause"),
        ("stop the song", "armed", "local", "pause"),
        ("louder", "heard", "local", "volume_up"),
        ("turn on the lamp", "armed", "dropped:no-command", "none"),
        ("thanks", "heard", "dropped:no-command", "none"),
        ("play", "wake", "local", "play_music"),
        ("play", "follow", "fast", "none"),
        ("i'm on a call", "wake", "local", "call_start"),
        ("i'm on a call", "follow", "fast", "none"),
        ("hello there", "wake", "fast", "none"),
        ("hello there", "armed", "dropped:no-command", "none"),
        ("hello there", "heard", "dropped:no-command", "none"),
        // a missing or unknown origin is the least trusted
        ("what time is it", "nope", "dropped:no-command", "none"),
        ("what time is it", "Wake", "dropped:no-command", "none"),
    ] {
        let f = once(text, origin, "");
        f.is(&[("route", route), ("intent", intent)]);
        if origin == "nope" || origin == "Wake" {
            f.is(&[("origin", "heard")]);
        }
    }
}

#[test]
fn a_missing_origin_is_heard_and_a_test_files_is_wake() {
    let mut rig = Rig::new(&[]);
    rig.feed(r#"{"text":"what time is it"}"#)
        .is(&[("origin", "heard"), ("route", "dropped:no-command")]);
    rig.feed(r#"{"text":"what time is it","test":true}"#).is(&[
        ("origin", "wake"),
        ("route", "test:local"),
        ("test", "yes"),
    ]);
}

#[test]
fn arguments_are_shown_with_free_text_as_its_length() {
    let f = once("set a timer for 5 minutes", "wake", "");
    f.is(&[
        ("route", "local"),
        ("intent", "timer_set"),
        ("args", r#"{"n":"5","u":"minutes"}"#),
    ]);
    let f = once("play bohemian rhapsody", "wake", "");
    f.is(&[("intent", "play_named"), ("args", r#"{"q":17}"#)]);
    let f = once("remind me in 5 minutes to feed the cat", "wake", "");
    f.is(&[("intent", "timer_set")]);
    assert!(!f.get("args").contains("cat"), "{}", f.line);
    assert!(f.get("args").contains(r#""what":12"#), "{}", f.line);
    once("what time is it", "wake", "").is(&[("args", "{}")]);
    once("hello there", "wake", "").is(&[("args", "-")]);
}

#[test]
fn a_line_never_holds_a_word_of_the_transcript() {
    for text in [
        "play zebraunicorn",
        "tell me about zebraunicorn",
        "remind me to polish zebraunicorn",
        "zebraunicorn",
    ] {
        for origin in ["wake", "follow", "armed", "heard"] {
            let f = once(text, origin, "");
            assert!(!f.line.contains("zebra"), "{}", f.line);
        }
    }
    // not even in a test file, a bad file, an announcement
    let mut rig = Rig::new(&[]);
    for content in [
        r#"{"text":"zebraunicorn","test":true}"#,
        r#"{"announce":"zebraunicorn"}"#,
        r#"{"text":5,"audio":"zebraunicorn"}"#,
        r#"{"text":"zebraunicorn","audio":5}"#,
    ] {
        assert!(!rig.feed(content).line.contains("zebra"), "{content}");
    }
}

#[test]
fn the_fast_tier_takes_a_request_unless_it_is_off_and_then_it_is_the_gateway() {
    once("what is the weather", "wake", "").is(&[("route", "fast")]);
    once("what is the weather", "follow", "").is(&[("route", "fast")]);
    let mut off = Rig::new(&[("IRIS_FAST", "0")]);
    off.say("what is the weather", "wake", "")
        .is(&[("route", "gateway")]);
    let mut empty = Rig::new(&[("IRIS_FAST_URL", "")]);
    empty
        .say("what is the weather", "wake", "")
        .is(&[("route", "gateway")]);
    // the tier never changes what a local command is
    off.say("what time is it", "wake", "")
        .is(&[("route", "local")]);
}

#[test]
fn filler_only_text_is_skipped_for_a_wake_or_follow_session() {
    for origin in ["wake", "follow"] {
        for text in ["okay", "um yeah", "so and right", "", "..."] {
            once(text, origin, "").is(&[("route", "skipped:filler")]);
        }
        once("okay lamp", origin, "").is(&[("route", "fast")]);
    }
    // a session with no wake phrase is judged as a command, not as filler
    once("okay", "heard", "").is(&[("route", "dropped:no-command")]);
}

#[test]
fn requests_said_together_are_a_compound_when_every_part_is_a_command() {
    let f = once("turn on the lamp and skip the song", "wake", "");
    f.is(&[
        ("route", "compound"),
        ("intent", "lamp_on+next"),
        ("args", "[{},{}]"),
    ]);
    once(
        "turn on the lamp, then pause the music, and next song",
        "follow",
        "",
    )
    .is(&[("route", "compound"), ("intent", "lamp_on+pause+next")]);
    // one part is no command: the whole sentence goes on
    once("turn on the lamp and tell me a joke", "wake", "").is(&[("route", "fast")]);
    // four parts are too many
    once("lamp on and next song and pause and resume", "wake", "").is(&[("route", "fast")]);
    // a session with no wake phrase is never a compound
    once("pause the music and skip the song", "heard", "").is(&[("route", "dropped:no-command")]);
    // "play rock and roll" is one request, not two commands
    once("play rock and roll", "wake", "").is(&[("route", "local"), ("intent", "play_named")]);
}

#[test]
fn the_listeners_intent_is_trusted_as_far_as_the_relay_checks_it() {
    let intent = |json: &str| format!(r#""intent":{json}"#);
    // valid and agreeing
    once(
        "what time is it",
        "wake",
        &intent(r#"{"name":"time","args":{}}"#),
    )
    .is(&[
        ("listener", "time"),
        ("agree", "yes"),
        ("route", "local"),
        ("intent", "time"),
    ]);
    // valid, and the relay's own matcher finds another command: the listener's wins, and the
    // drift is noted
    once(
        "set a timer for 5 minutes",
        "wake",
        &intent(r#"{"name":"time"}"#),
    )
    .is(&[("listener", "time"), ("agree", "no"), ("intent", "time")]);
    // valid, and the matcher finds nothing
    once("hello there", "wake", &intent(r#"{"name":"time"}"#)).is(&[
        ("listener", "time"),
        ("agree", "no"),
        ("route", "local"),
    ]);
    // invalid: ignored with the reason, and the matcher decides
    for (json, why) in [
        (r#"{"name":"nope"}"#, "unknown-name"),
        (r#"{}"#, "unknown-name"),
        (r#""time""#, "not-an-object"),
        (r#"[]"#, "not-an-object"),
        (r#"{"name":"time","args":{"x":"1"}}"#, "unexpected-arg"),
        (r#"{"name":"time","args":5}"#, "args-not-an-object"),
        (r#"{"name":"set_volume","args":{"n":"900"}}"#, "bad-n"),
    ] {
        let f = once("what time is it", "wake", &intent(json));
        f.is(&[
            ("listener", &format!("ignored:{why}")),
            ("intent", "time"),
            ("agree", "-"),
        ]);
    }
    // the origin rules still apply to a listener intent
    once("what time is it", "heard", &intent(r#"{"name":"time"}"#)).is(&[
        ("listener", "ignored:origin"),
        ("route", "dropped:no-command"),
    ]);
    once("play", "follow", &intent(r#"{"name":"play_music"}"#))
        .is(&[("listener", "ignored:origin")]);
    once("pause", "armed", &intent(r#"{"name":"pause"}"#))
        .is(&[("listener", "ignored:no-media-word")]);
    // null is no intent
    once("what time is it", "wake", &intent("null")).is(&[("listener", "none")]);
}

#[test]
fn files_the_relay_cannot_read_and_files_that_are_no_session() {
    let mut rig = Rig::new(&[]);
    for (content, route) in [
        ("[]", "unreadable:not-an-object"),
        ("", "unreadable:not-json"),
        ("{", "unreadable:not-json"),
        (r#"{"audio":5}"#, "unreadable:audio-not-a-string"),
        (r#"{"text":5}"#, "unreadable:text-not-a-string"),
        (r#"{"announce":"Tea is ready"}"#, "announce"),
        (r#"{"announce":""}"#, "announce:dropped:empty"),
        (r#"{"announce":5}"#, "announce:dropped:not-a-string"),
        (r#"{"announce":"hi","test":true}"#, "announce:test"),
    ] {
        let f = rig.feed(content);
        f.is(&[("route", route), ("origin", "-"), ("intent", "none")]);
    }
    let long = format!(r#"{{"announce":"{}"}}"#, "x".repeat(301));
    rig.feed(&long)
        .is(&[("route", "announce:dropped:too-long"), ("text_len", "301")]);
    // a .json.bad is unreadable whatever it holds
    let obs = Observation {
        ms: 9,
        taken_at: T0,
        bad: true,
        kept: parse(b"{"),
    };
    let mut model = Model::default();
    let line = rig.engine.decide(&mut model, &obs, &World::default());
    assert_eq!(line.route, "unreadable:not-json");
    let obs = Observation {
        kept: Err(ParseError::NotUtf8),
        ..obs
    };
    assert_eq!(
        rig.engine.decide(&mut model, &obs, &World::default()).route,
        "unreadable:not-utf8"
    );
}

#[test]
fn a_test_session_only_says_what_would_run_and_changes_no_state() {
    let mut rig = Rig::new(&[]);
    rig.say("what time is it", "wake", r#""test":true"#).is(&[
        ("route", "test:local"),
        ("gate", "none"),
        ("test", "yes"),
    ]);
    rig.say("turn on the lamp and next song", "wake", r#""test":true"#)
        .is(&[("route", "test:compound")]);
    rig.say("what is the weather", "wake", r#""test":true"#)
        .is(&[("route", "test:gateway")]);
    rig.say("hello", "heard", r#""test":true"#)
        .is(&[("route", "test:dropped")]);
    // a test run never reaches the fast tier, and no focus or chain came of any of it
    assert_eq!(rig.model, Model::default());
    // not even the gate or call mode sees it
    rig.world.call_file = Some(CallFile {
        until: T0 + 9999.0,
        written: T0 - 5.0,
    });
    rig.say("lamp on", "wake", r#""test":true,"busy":9,"wake":"weak""#)
        .is(&[("route", "test:local"), ("gate", "none"), ("call", "on")]);
}

fn call_file(until: f64) -> World {
    World {
        call_file: Some(CallFile {
            until,
            written: T0 - 10.0,
        }),
        ..World::default()
    }
}

#[test]
fn in_call_mode_only_calls_over_runs() {
    let mut rig = Rig::new(&[]);
    rig.world = call_file(T0 + 3600.0);
    for (text, origin) in [
        ("turn on the lamp", "wake"),
        ("turn on the lamp", "follow"),
        ("what is the weather", "wake"),
        ("stop the song", "heard"),
        ("yes", "armed"),
        ("okay", "wake"),
    ] {
        rig.say(text, origin, "").is(&[
            ("call", "on"),
            ("route", "dropped:call"),
            ("intent", "none"),
        ]);
    }
    // call's over from a session with no wake phrase is dropped like the rest
    rig.say("call's over", "heard", "")
        .is(&[("route", "dropped:call")]);
    for (text, origin, more) in [
        ("call's over", "wake", ""),
        ("the call is over", "follow", ""),
        ("call over", "wake", ""),
        // the listener says it is "call's over" and the relay checks
        ("whatever", "wake", r#""intent":{"name":"call_end"}"#),
    ] {
        let mut fresh = Rig::new(&[]);
        fresh.world = call_file(T0 + 3600.0);
        fresh.say(text, origin, more).is(&[
            ("call", "on"),
            ("route", "local"),
            ("intent", "call_end"),
            ("gate", "none"),
        ]);
    }
    // a file whose time has passed is not call mode
    let mut late = Rig::new(&[]);
    late.world = call_file(T0 - 1.0);
    late.say("turn on the lamp", "wake", "")
        .is(&[("call", "off"), ("route", "local")]);
}

#[test]
fn the_shadow_follows_call_mode_through_the_sessions_it_sees() {
    let mut rig = Rig::new(&[]);
    rig.say("i'm on a call", "wake", "")
        .is(&[("call", "off"), ("intent", "call_start")]);
    rig.say("turn on the lamp", "wake", "")
        .is(&[("call", "on"), ("route", "dropped:call")]);
    rig.say("call's over", "wake", "")
        .is(&[("call", "on"), ("intent", "call_end")]);
    rig.say("turn on the lamp", "wake", "")
        .is(&[("call", "off"), ("route", "local")]);
    // for N minutes
    let mut timed = Rig::new(&[]);
    timed
        .say("i'm on a call for 2 minutes", "wake", "")
        .is(&[("intent", "call_start")]);
    timed
        .after(100.0, &body("lamp on", "wake", ""))
        .is(&[("call", "on"), ("route", "dropped:call")]);
    timed
        .after(30.0, &body("lamp on", "wake", ""))
        .is(&[("call", "off"), ("route", "local")]);
    // with no length the default applies
    let mut def = Rig::new(&[("IRIS_CALL_MAX_MIN", "1")]);
    def.say("i'm on a call", "wake", "");
    def.after(59.0, &body("lamp on", "wake", ""))
        .is(&[("call", "on")]);
    def.after(2.0, &body("lamp on", "wake", ""))
        .is(&[("call", "off")]);
    // a .call that the shadow saw written before a session, but that a "call's over" ended
    let mut ended = Rig::new(&[]);
    ended.world = call_file(T0 + 3600.0);
    ended.say("call's over", "wake", "");
    ended
        .say("lamp on", "wake", "")
        .is(&[("call", "off"), ("route", "local")]);
}

#[test]
fn the_gate_judges_a_session_for_the_first_reason_that_applies() {
    for (more, text, origin, gate) in [
        // a quiet room, her name or a sound-alike
        (r#""wake":"name""#, "what is the weather", "wake", "none"),
        (
            r#""wake":"name","name_at":"alone""#,
            "what is the weather",
            "wake",
            "none",
        ),
        (
            r#""wake":"name","name_at":"first""#,
            "what is the weather",
            "wake",
            "name-first",
        ),
        (
            r#""wake":"name","name_at":"last""#,
            "what is the weather",
            "wake",
            "name-last",
        ),
        (r#""wake":"weak""#, "what is the weather", "wake", "weak"),
        (
            r#""wake":"weak","name_at":"first""#,
            "what is the weather",
            "wake",
            "weak",
        ),
        // a name that stands first and is a local command is let through, one that stands last is not
        (
            r#""wake":"name","name_at":"first""#,
            "what time is it",
            "wake",
            "none",
        ),
        (
            r#""wake":"name","name_at":"last""#,
            "what time is it",
            "wake",
            "name-last",
        ),
        // a busy room, by the count
        (
            r#""wake":"name","busy":3"#,
            "what time is it",
            "wake",
            "busy",
        ),
        (
            r#""wake":"weak","busy":5"#,
            "what is the weather",
            "wake",
            "busy",
        ),
        (
            r#""wake":"name","busy":2"#,
            "what time is it",
            "wake",
            "none",
        ),
        // a follow-up is judged only when the room is busy
        (r#""busy":9"#, "what is the weather", "follow", "none"),
        (
            r#""name_at":"last""#,
            "what is the weather",
            "follow",
            "none",
        ),
        // a session with no wake phrase is never judged
        (
            r#""busy":9,"wake":"weak""#,
            "stop the song",
            "heard",
            "none",
        ),
        (r#""busy":9"#, "yes", "armed", "none"),
        // except one that would run a playlist request: his voice decides, in any room
        (
            r#""busy":9"#,
            "play from the playlist abc",
            "heard",
            "no-wake",
        ),
        ("", "play from the playlist abc", "armed", "no-wake"),
        ("", "play from the playlist abc", "wake", "none"),
        ("", "play from the playlist abc", "follow", "none"),
        // a missing key is a name wake with no position
        ("", "what is the weather", "wake", "none"),
    ] {
        let f = once(text, origin, more);
        f.is(&[("gate", gate)]);
    }
}

#[test]
fn the_room_stays_busy_for_the_hold_after_a_busy_wake() {
    let mut rig = Rig::new(&[]);
    rig.say("what is the weather", "wake", r#""busy":4"#)
        .is(&[("gate", "busy")]);
    // any wake or follow-up in the next ten minutes is judged for the busy room
    rig.after(30.0, &body("what is the weather", "follow", ""))
        .is(&[("gate", "busy")]);
    rig.after(30.0, &body("what time is it", "wake", r#""wake":"name""#))
        .is(&[("gate", "busy")]);
    // a session with no wake phrase is not
    rig.after(1.0, &body("stop the song", "heard", ""))
        .is(&[("gate", "none")]);
    // it ends 600 s after the busy wake (T0 + 1 + 600): this one is at T0 + 592, the next at T0 + 602
    rig.after(530.0, &body("what time is it", "follow", ""))
        .is(&[("gate", "busy")]);
    rig.after(10.0, &body("what time is it", "follow", ""))
        .is(&[("gate", "none")]);
    // the hold and the threshold are settings
    let mut short = Rig::new(&[
        ("IRIS_VOICEPRINT_HOLD_S", "10"),
        ("IRIS_VOICEPRINT_BUSY", "1"),
    ]);
    short
        .say("what is the weather", "wake", r#""busy":1"#)
        .is(&[("gate", "busy")]);
    short
        .after(9.0, &body("x y", "follow", ""))
        .is(&[("gate", "busy")]);
    short
        .after(2.0, &body("x y", "follow", ""))
        .is(&[("gate", "none")]);
}

#[test]
fn the_gate_switches_change_what_is_judged() {
    let by_name = r#""wake":"name","name_at":"last""#;
    Rig::new(&[("IRIS_VOICEPRINT_NAME", "0")])
        .say("what time is it", "wake", by_name)
        .is(&[("gate", "none")]);
    Rig::new(&[("IRIS_VOICEPRINT_NAME", "0")])
        .say("what is the weather", "wake", r#""wake":"weak""#)
        .is(&[("gate", "weak")]);
    // with the scorer off nothing is judged, and the line says it would have been
    let mut off = Rig::new(&[("IRIS_VOICEPRINT_SOCKET", "off")]);
    off.say("what time is it", "wake", by_name)
        .is(&[("gate", "off")]);
    off.say("what time is it", "wake", "")
        .is(&[("gate", "none")]);
}

#[test]
fn a_follow_session_adds_nothing_to_the_chain_and_a_local_command_starts_it_again() {
    // the relay counts a follow-up when its reply has been spoken, which the shadow never sees
    let mut rig = Rig::new(&[]);
    rig.say("what is the weather", "wake", "")
        .is(&[("chain", "0")]);
    rig.say("and tomorrow", "follow", "").is(&[("chain", "0")]);
    rig.say("and the day after", "follow", "")
        .is(&[("chain", "0")]);
    rig.say("what time is it", "follow", "")
        .is(&[("route", "local"), ("chain", "0")]);
    // the count the model carries over (a reply that ended, in a saved state) is started again
    // by a wake or a local command, and left alone by a follow session or a session with no wake
    rig.model.chain = 3;
    rig.say("and tomorrow", "follow", "").is(&[("chain", "3")]);
    rig.say("hello", "heard", "").is(&[("chain", "3")]);
    rig.say("stop the song", "heard", "")
        .is(&[("route", "local"), ("chain", "0")]);
    rig.model.chain = 3;
    rig.say("what is the weather", "wake", "")
        .is(&[("chain", "0")]);
}

#[test]
fn a_follow_up_means_what_the_last_action_makes_of_it_while_the_focus_lasts() {
    let mut rig = Rig::new(&[]);
    // with no focus "warm" is a question for the model
    rig.say("warm", "follow", "").is(&[("route", "fast")]);
    rig.say("turn on the lamp", "wake", "")
        .is(&[("intent", "lamp_on")]);
    rig.after(10.0, &body("warm", "follow", "")).is(&[
        ("route", "local"),
        ("intent", "lamp_look"),
        ("args", r#"{"look":"warm"}"#),
    ]);
    // the focus lasts 120 s from the last action, and an action renews it
    rig.after(119.0, &body("make it red", "follow", "")).is(&[
        ("route", "local"),
        ("intent", "lamp_look"),
        ("args", r#"{"look":"red"}"#),
    ]);
    rig.after(121.0, &body("warm", "follow", ""))
        .is(&[("route", "fast")]);
    // the listener's intent is not asked while the focus decides
    rig.say("turn on the lamp", "wake", "");
    rig.say("warm", "follow", r#""intent":{"name":"time"}"#)
        .is(&[("intent", "lamp_look"), ("listener", "skipped")]);
    // a session with no wake phrase has no follow-ups
    rig.say("warm", "heard", "")
        .is(&[("route", "dropped:no-command")]);
    rig.say("warm", "armed", "")
        .is(&[("route", "dropped:no-command")]);
}

#[test]
fn the_focus_window_is_a_setting_and_hermes_takes_it_over() {
    let mut rig = Rig::new(&[("IRIS_CONTEXT_S", "10"), ("IRIS_FAST", "0")]);
    rig.say("turn on the lamp", "wake", "");
    rig.after(9.0, &body("warm", "follow", ""))
        .is(&[("route", "local")]);
    rig.after(11.0, &body("warm", "follow", ""))
        .is(&[("route", "gateway")]);
    // a request that went to Hermes is the focus now, and nothing is read as a follow-up of it
    rig.say("turn on the lamp", "wake", "");
    rig.say("what is the weather", "wake", "")
        .is(&[("route", "gateway")]);
    rig.say("warm", "follow", "").is(&[("route", "gateway")]);
}

#[test]
fn a_playlist_without_the_wake_word_needs_a_music_context() {
    let ask = "play from the playlist abc";
    // no music command lately and nothing known to play: dropped, but it would run while music plays
    let mut rig = Rig::new(&[("IRIS_MUSIC_CONTEXT_S", "100")]);
    rig.say(ask, "heard", "").is(&[
        ("route", "dropped:no-command"),
        ("if_playing", "local:play_playlist"),
    ]);
    // a music command of a wake or follow session opens the context, for the setting's seconds
    rig.say("play some music", "wake", "")
        .is(&[("route", "local")]);
    for origin in ["heard", "armed"] {
        rig.after(40.0, &body(ask, origin, ""))
            .is(&[("route", "local"), ("intent", "play_playlist")]);
    }
    rig.after(30.0, &body(ask, "heard", ""))
        .is(&[("route", "dropped:no-command")]);
    // a lamp command, or a command of a session with no wake phrase, does not open it
    let mut rig = Rig::new(&[]);
    rig.say("turn on the lamp", "wake", "");
    rig.say("pause the music", "heard", "");
    rig.say(ask, "heard", "")
        .is(&[("route", "dropped:no-command")]);
    // a wake session gets it with or without the context
    rig.say("play from the playlist abc", "wake", "")
        .is(&[("route", "local"), ("intent", "play_playlist")]);
    // and the listener's intent obeys the same rule
    let mut rig = Rig::new(&[]);
    rig.say(
        ask,
        "heard",
        r#""intent":{"name":"play_playlist","args":{"q":"abc"}}"#,
    )
    .is(&[
        ("route", "dropped:no-command"),
        ("listener", "ignored:origin"),
    ]);
    rig.say("play some music", "follow", "");
    rig.say(
        ask,
        "heard",
        r#""intent":{"name":"play_playlist","args":{"q":"abc"}}"#,
    )
    .is(&[("route", "local"), ("listener", "play_playlist")]);
}

#[test]
fn a_garbled_follow_up_gets_one_short_question_while_a_subject_is_in_focus() {
    let mut rig = Rig::new(&[]);
    rig.say("blorp", "follow", "").is(&[("route", "fast")]);
    rig.say("turn on the lamp", "wake", "");
    rig.say("blorp", "follow", "").is(&[("route", "ask")]);
    rig.say("blorp blorp blorp blorp", "follow", "")
        .is(&[("route", "fast")]);
    rig.say("what is that", "follow", "")
        .is(&[("route", "fast")]);
    rig.say("blorp", "wake", "").is(&[("route", "ask")]);
    rig.say("blorp", "heard", "")
        .is(&[("route", "dropped:no-command")]);
}

#[test]
fn a_command_that_depends_on_the_music_gets_both_answers() {
    // "all songs" is a bent "pause" and only while music plays
    let f = once("all songs", "wake", "");
    f.is(&[
        ("route", "fast"),
        ("intent", "none"),
        ("if_playing", "local:pause"),
    ]);
    let f = once("ski the song", "wake", "");
    f.is(&[("route", "fast"), ("if_playing", "local:next")]);
    // a command that does not depend on it says so
    once("what time is it", "wake", "").is(&[("route", "local"), ("if_playing", "same")]);
    once("hello there", "wake", "").is(&[("if_playing", "same")]);
    // the same for a session with no wake phrase, which needs the media word it said
    once("or the songs", "heard", "").is(&[
        ("route", "dropped:no-command"),
        ("if_playing", "local:pause"),
    ]);
}

#[test]
fn a_yes_or_no_is_marked_as_a_possible_answer_to_an_open_question() {
    for (text, origin, answer) in [
        ("yes", "wake", "yes"),
        ("yes please", "follow", "yes"),
        ("no", "wake", "no"),
        ("stop", "follow", "no"),
        ("what is the weather", "wake", "none"),
        // a music command is a command, never an answer
        ("stop the song", "wake", "none"),
        // an armed session may answer, in six words or fewer
        ("yes", "armed", "yes"),
        ("yes please go ahead and do it now", "armed", "none"),
        ("yes", "heard", "none"),
    ] {
        once(text, origin, "").is(&[("answer", answer)]);
    }
}

#[test]
fn the_line_carries_what_the_json_said() {
    let f = once(
        "what time is it",
        "wake",
        r#""wake":"weak","busy":1,"name_at":"alone","heard_ms":5,"early":true"#,
    );
    f.is(&[
        ("origin", "wake"),
        ("wake", "weak"),
        ("name_at", "alone"),
        ("busy", "1"),
        ("text_len", "15"),
        ("words", "4"),
        ("test", "no"),
    ]);
    once("hello", "follow", "").is(&[("wake", "-"), ("name_at", "none"), ("busy", "0")]);
    once("hello", "wake", "").is(&[("wake", "name")]);
}

#[test]
fn the_taken_time_is_in_whole_seconds_and_zero_when_unknown() {
    let rig = Rig::new(&[]);
    let mut model = Model::default();
    let obs = |taken_at| Observation {
        ms: 1,
        taken_at,
        bad: false,
        kept: parse(br#"{"text":"hi"}"#),
    };
    let mut line = |at| {
        rig.engine
            .decide(&mut model, &obs(at), &World::default())
            .taken
    };
    assert_eq!(line(1_700_000_001.9), 1_700_000_001);
    assert_eq!(line(0.0), 0);
    assert_eq!(line(f64::NAN), 0);
    assert_eq!(line(-5.0), 0);
}

#[test]
fn a_learned_alias_is_read_through_the_matcher() {
    let dir = iris_core::scratch::Scratch::new("relay-learned").expect("scratch");
    let path = dir.join("aliases.learned.json");
    std::fs::write(
        &path,
        r#"{"learned":[{"heard":"zork the bar","to":"skip the song","while_playing":true},
                       {"heard":"lights please now","to":"louder"}]}"#,
    )
    .expect("write");
    let settings = engine(&[]).settings().clone();
    let learned = Matcher::builtin(LearnedAliases::new(path, None));
    let eng = Engine::new(settings, learned);
    let feed = |text: &str, origin: &str| {
        let obs = Observation {
            ms: 1,
            taken_at: T0,
            bad: false,
            kept: parse(body(text, origin, "").as_bytes()),
        };
        Fields::of(&eng.decide(&mut Model::default(), &obs, &World::default()))
    };
    feed("lights please now", "wake").is(&[("route", "local"), ("intent", "volume_up")]);
    feed("lights please now", "heard").is(&[("route", "dropped:no-command")]);
    feed("zork the bar", "wake").is(&[("route", "fast"), ("if_playing", "local:next")]);
}
