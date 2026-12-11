//! Invariants of the listener that the code relies on without stating them (catalogue:
//! `docs/invariants.md`): the wake decision over every short utterance made of the token classes
//! that matter, the edit distance, what a weak wake may do out loud, and the duck worker over
//! every short sequence of events and faults.

use iris_core::enumerate::{sequences, strings};
use iris_core::probe::{answers, hex, repo_root};
use iris_core::scratch::Scratch;
use iris_listen::duck::{parse_original, DuckCfg, DuckWorker, NowState, Player, DUCK_FILE};
use iris_listen::{
    lev, match_wake, name_position, plan_bare_wake, NamePos, WakeInfo, WakeRule, WakeStrength,
};
use std::cell::RefCell;
use std::path::Path;
use std::rc::Rc;

/// One word of each class the wake rules tell apart: her name, an address word, a filler, the
/// "a" of "a iris", an ordinary word, a sound-alike phrase word, "Friday" (capitalised, so case
/// is covered), the two words of the slow "It is", and a word that lower-cases to two characters.
const TOKENS: &[&str] = &[
    "iris",
    "hey",
    "so",
    "a",
    "play",
    "alice",
    "Friday",
    "it",
    "is",
    "\u{130}ris",
];

/// What stands between two words: a space, a comma, a full stop. Utterances of four tokens use
/// the first two only, to keep the run short.
const SEPARATORS: &[&str] = &[" ", ", ", ". "];

/// Every utterance of one to `max` tokens with every choice of separator between them.
fn utterances(max: usize) -> Vec<String> {
    let mut all = Vec::new();
    for words in sequences(TOKENS, max).into_iter().filter(|w| !w.is_empty()) {
        let seps_of = if words.len() < 4 {
            SEPARATORS
        } else {
            &SEPARATORS[..2]
        };
        for seps in sequences(seps_of, words.len() - 1) {
            if seps.len() + 1 != words.len() {
                continue;
            }
            let mut text = words[0].to_string();
            for (sep, word) in seps.iter().zip(&words[1..]) {
                text.push_str(sep);
                text.push_str(word);
            }
            all.push(text);
        }
    }
    all
}

/// For every utterance of up to four tokens (bounded; four-token ones with a space or a comma
/// between words): `match_wake` does not panic and its
/// command is never longer than the utterance; her name in the middle of a sentence never wakes;
/// a match has `Name` strength exactly when her name stands alone, first or last or the rule is
/// "Friday"; and a match never reports her name in the middle.
#[test]
fn every_short_utterance_wakes_by_the_rules() {
    for text in utterances(4) {
        let pos = name_position(&text);
        let Some(m) = match_wake(&text) else {
            continue;
        };
        assert!(m.command.len() <= text.len(), "{text:?}: {m:?}");
        assert_ne!(
            pos,
            Some(NamePos::Mid),
            "{text:?} woke with her name mid-sentence"
        );
        assert_ne!(m.name_at, Some(NamePos::Mid), "{text:?}");
        let by_name = m.name_at.is_some() || m.rule == WakeRule::Friday;
        assert_eq!(m.strength == WakeStrength::Name, by_name, "{text:?}: {m:?}");
        assert_eq!(m.name_at.is_some(), pos.is_some(), "{text:?}: {m:?}");
    }
}

/// A wake by her name standing first, or alone by position, stays a `Name` wake, first, whatever
/// word is added after it, for every utterance of up to three tokens and every added token
/// (bounded; argument: a word added at the end changes neither the leading words nor the index of
/// the first name, so `locate` still gives `First`, and a name among the words after the fillers
/// makes the rule list match). A short utterance the loose rule took for the bare name is one of
/// these: the words in front of her name are a misspelled greeting and count as leading words
/// (see [`a_misspelled_greeting_before_her_name_wakes_with_or_without_a_command`]). It does not
/// hold for every `Name` wake: a name last, and a lone "Friday", lose their wake when a word
/// follows (by design: the name is then in the middle, "Friday" is then followed by a word that
/// is not a request).
#[test]
fn words_after_a_name_first_never_weaken_the_wake() {
    let mut dropped = Vec::new();
    for text in utterances(3) {
        let Some(m) = match_wake(&text).filter(|m| m.strength == WakeStrength::Name) else {
            continue;
        };
        let first = matches!(m.name_at, Some(NamePos::Alone | NamePos::First));
        for word in TOKENS {
            let longer = format!("{text} {word}");
            match (first, match_wake(&longer)) {
                (true, after) => {
                    let after = after.unwrap_or_else(|| panic!("{longer:?} lost its wake"));
                    assert_eq!(after.strength, WakeStrength::Name, "{longer:?}");
                    assert_eq!(after.name_at, Some(NamePos::First), "{longer:?}");
                }
                (false, None) => dropped.push((m.rule, m.name_at, longer)),
                (false, Some(_)) => {}
            }
        }
    }
    let lost = |rule, at, text: &str| dropped.contains(&(rule, at, text.to_string()));
    assert!(lost(
        WakeRule::NameAnywhere,
        Some(NamePos::Last),
        "play iris so"
    ));
    assert!(lost(WakeRule::Friday, None, "Friday it"));
    assert!(match_wake("a hey iris play").is_some());
}

/// One or two words in front of her name that, read with it, are within the loose spelling of
/// "hey iris" or "hi iris" are the greeting misspelled, and count as leading words. So "I iris"
/// is her name alone, and "I iris, play music" (a "Hi Iris, play music" written with "I") is her
/// name first with the command after it; before, the second was her name mid-sentence and was
/// dropped. A word that is no misspelled greeting keeps her name in the middle.
#[test]
fn a_misspelled_greeting_before_her_name_wakes_with_or_without_a_command() {
    let bare = match_wake("I iris").expect("a bare wake");
    assert_eq!(
        (bare.rule, bare.strength, bare.name_at),
        (
            WakeRule::LooseBare,
            WakeStrength::Name,
            Some(NamePos::Alone)
        )
    );
    assert_eq!(name_position("I iris"), Some(NamePos::Alone));
    for (heard, command) in [
        ("I iris, play music", "play music"),
        ("A iris play music", "play music"),
        ("Hay Iris, what time is it?", "what time is it?"),
        ("A hey iris, stop", "stop"),
        ("Um, he iris, lamp on", "lamp on"),
    ] {
        let m = match_wake(heard).unwrap_or_else(|| panic!("{heard:?} did not wake"));
        assert_eq!(
            (m.command.as_str(), m.strength, m.name_at),
            (command, WakeStrength::Name, Some(NamePos::First)),
            "{heard:?}"
        );
    }
    for heard in [
        "The iris, play music",
        "Is iris playing music",
        "Ask iris to play music",
        "I think iris is here",
        "A big hey iris, play music",
    ] {
        assert_eq!(name_position(heard), Some(NamePos::Mid), "{heard:?}");
        assert_eq!(match_wake(heard), None, "{heard:?}");
    }
}

/// The edit distance against the textbook table (every prefix pair, filled in full), symmetric
/// and zero only for equal strings, for every pair of strings of up to four letters of `i`, `r`,
/// `s`, `x` (bounded); and the triangle inequality for every triple of up to three
/// letters of `i`, `r`, `x`.
#[test]
fn the_edit_distance_is_a_metric_on_short_strings() {
    fn reference(a: &[char], b: &[char]) -> usize {
        let mut d: Vec<Vec<usize>> = (0..=a.len())
            .map(|i| {
                (0..=b.len())
                    .map(|j| if i == 0 { j } else { i * usize::from(j == 0) })
                    .collect()
            })
            .collect();
        for i in 1..=a.len() {
            for j in 1..=b.len() {
                let swap = d[i - 1][j - 1] + usize::from(a[i - 1] != b[j - 1]);
                d[i][j] = swap.min(d[i - 1][j] + 1).min(d[i][j - 1] + 1);
            }
        }
        d[a.len()][b.len()]
    }
    let words = strings(&["i", "r", "s", "x"], 4);
    for a in &words {
        let ca: Vec<char> = a.chars().collect();
        for b in &words {
            let d = lev(a, b);
            assert_eq!(d, lev(b, a), "{a:?} {b:?}");
            assert_eq!(d == 0, a == b, "{a:?} {b:?}");
            let cb: Vec<char> = b.chars().collect();
            assert_eq!(d, reference(&ca, &cb), "{a:?} {b:?}");
        }
    }
    let short = strings(&["i", "r", "x"], 3);
    for a in &short {
        for b in &short {
            for c in &short {
                assert!(lev(a, c) <= lev(a, b) + lev(b, c), "{a:?} {b:?} {c:?}");
            }
        }
    }
}

/// Only a `Name` wake outside call mode plays the acknowledgement or turns the music down, for
/// every strength, call state, room count and name position (a finite domain, enumerated whole),
/// and a session that has seen a `Name` wake stays a `Name` session whatever wake joins it
/// (`WakeInfo::merged` is the maximum of the strengths).
#[test]
fn a_weak_wake_is_never_answered_out_loud() {
    let positions = [
        None,
        Some(NamePos::Alone),
        Some(NamePos::First),
        Some(NamePos::Last),
    ];
    let mut infos = Vec::new();
    for strength in [WakeStrength::Weak, WakeStrength::Name] {
        for (busy, spoken) in [(0, 0), (1, 0), (3, 3), (9, 2)] {
            for at in positions {
                let info = WakeInfo::of(Some(strength), busy).with_spoken(spoken);
                infos.push(info.with_name_at(at));
            }
        }
    }
    for info in &infos {
        for call in [false, true] {
            let plan = plan_bare_wake(call, info);
            let aloud = !call && info.strength == WakeStrength::Name;
            assert_eq!(
                (plan.ack, plan.duck),
                (aloud, aloud),
                "{info:?} call {call}"
            );
        }
        for next in &infos {
            let merged = WakeInfo::merged(Some(*info), *next);
            let name = info.strength == WakeStrength::Name || next.strength == WakeStrength::Name;
            assert_eq!(
                merged.strength == WakeStrength::Name,
                name,
                "{info:?} {next:?}"
            );
        }
    }
    assert_eq!(WakeInfo::of(None, 0).strength, WakeStrength::Weak);
}

/// The volume the music has before any duck, and the duck level.
const START: u32 = 60;
const LEVEL: u32 = 20;
/// What the relay sets when it applies his volume command, and what another player app sets.
const RELAY_SETS: u32 = 35;
const OTHER_SETS: u32 = 45;

/// How the fake daemon answers a `set_volume`.
#[derive(Clone, Copy, PartialEq)]
enum SetMode {
    Works,
    Refuses,
    /// Applies the volume and then reports a failure (a timeout after it applied).
    AppliesThenFails,
}

/// The fake daemon's state: its volume, whether `now` fails, how `set_volume` answers, and every
/// volume the worker asked for.
struct State {
    volume: u32,
    now_fails: bool,
    set: SetMode,
    asked: Vec<u32>,
}

#[derive(Clone)]
struct Daemon(Rc<RefCell<State>>);

impl Player for Daemon {
    fn now(&self) -> Result<NowState, String> {
        let state = self.0.borrow();
        if state.now_fails {
            return Err("timed out".into());
        }
        Ok(NowState {
            playing: true,
            volume: Some(state.volume),
            active: true,
        })
    }

    fn set_volume(&self, percent: u32) -> Result<(), String> {
        let mut state = self.0.borrow_mut();
        state.asked.push(percent);
        if state.set != SetMode::Refuses {
            state.volume = percent;
        }
        match state.set {
            SetMode::Works => Ok(()),
            SetMode::Refuses => Err("exit 1".into()),
            SetMode::AppliesThenFails => Err("timed out after 2s".into()),
        }
    }
}

/// One thing that can happen to a duck.
#[derive(Clone, Copy, Debug, PartialEq)]
enum Event {
    Duck,
    Restore,
    /// The relay applies his volume command: it deletes `.duck` and sets the volume.
    RelaySets,
    /// Another app sets the volume and leaves `.duck` alone.
    OtherSets,
    NowFails,
    SetRefuses,
    SetAppliesThenFails,
    Heals,
}

const EVENTS: &[Event] = &[
    Event::Duck,
    Event::Restore,
    Event::RelaySets,
    Event::OtherSets,
    Event::NowFails,
    Event::SetRefuses,
    Event::SetAppliesThenFails,
    Event::Heals,
];

/// Apply one event that is not a call into the worker to the daemon (and the record).
fn disturb(event: Event, state: &mut State, record: &Path) {
    match event {
        Event::RelaySets => {
            let _ = std::fs::remove_file(record);
            state.volume = RELAY_SETS;
        }
        Event::OtherSets => state.volume = OTHER_SETS,
        Event::NowFails => state.now_fails = true,
        Event::SetRefuses => state.set = SetMode::Refuses,
        Event::SetAppliesThenFails => state.set = SetMode::AppliesThenFails,
        Event::Heals | Event::Duck | Event::Restore => {
            (state.now_fails, state.set) = (false, SetMode::Works);
        }
    }
}

/// Run `events` on a fresh worker, then heal the daemon, restore until the duck is over and, if
/// a record is left, start a new worker on it (a restart). The final volume, whether a record is
/// left, and every volume asked for.
fn run(events: &[Event], dir: &Path) -> (u32, bool, Vec<u32>) {
    let file = dir.join(DUCK_FILE);
    let _ = std::fs::remove_file(&file);
    let daemon = Daemon(Rc::new(RefCell::new(State {
        volume: START,
        now_fails: false,
        set: SetMode::Works,
        asked: Vec::new(),
    })));
    let cfg = DuckCfg::new(LEVEL, 1.0, 90.0, "unused".into());
    let mut worker = DuckWorker::new(daemon.clone(), cfg.clone(), file.clone());
    for (step, event) in events.iter().enumerate() {
        match event {
            Event::Duck => drop(worker.duck()),
            Event::Restore => drop(worker.restore(100.0 * (step as f64 + 1.0))),
            other => disturb(*other, &mut daemon.0.borrow_mut(), &file),
        }
    }
    disturb(Event::Heals, &mut daemon.0.borrow_mut(), &file);
    for _ in 0..10 {
        worker.restore(f64::INFINITY);
    }
    if file.exists() {
        DuckWorker::new(daemon.clone(), cfg, file.clone()).recover();
    }
    let state = daemon.0.borrow();
    (state.volume, file.exists(), state.asked.clone())
}

/// For every sequence of up to five events of [`EVENTS`] (bounded), followed by a healthy
/// daemon, the restores and a restart if a record is left: no record is left; the worker only
/// ever asks for the duck level or a volume the music had; with nobody else touching the volume
/// the music ends at the volume it started at; and when someone else set it, the music ends at
/// the last volume they set, never at the duck level.
#[test]
fn every_duck_is_undone_on_every_short_path() {
    let dir = Scratch::new("inv-duck-paths").expect("scratch");
    for events in sequences(EVENTS, 5) {
        let (volume, record, asked) = run(&events, dir.path());
        assert!(!record, "{events:?}: a record is left");
        let allowed = [LEVEL, START, RELAY_SETS, OTHER_SETS];
        assert!(
            asked.iter().all(|v| allowed.contains(v)),
            "{events:?}: {asked:?}"
        );
        let last_other = events.iter().rev().find_map(|e| match e {
            Event::RelaySets => Some(RELAY_SETS),
            Event::OtherSets => Some(OTHER_SETS),
            _ => None,
        });
        assert_eq!(volume, last_other.unwrap_or(START), "{events:?}: {asked:?}");
    }
}

/// The listener's reading of a `.duck` (`parse_original`) gives back every volume it writes
/// (`format!("{original}\n")`, 0 to 100: exhaustive), and so does the relay's own pattern. On
/// other text the two differ (bounded, every text of up to four pieces): the listener takes a
/// `+` sign and a fourth digit, the relay takes U+001C as white space and digits outside ASCII.
/// Only the listener writes `.duck`, so the difference is on text nobody writes.
#[test]
fn the_listener_reads_every_duck_it_writes() {
    let written: Vec<String> = (0..=100).map(|v| format!("{v}\n")).collect();
    for (v, text) in written.iter().enumerate() {
        assert_eq!(parse_original(text), Some(v as u32), "{text:?}");
    }
    let root = repo_root(env!("CARGO_MANIFEST_DIR"));
    let script = root
        .join("libs")
        .join("iris-spool")
        .join("tests")
        .join("control_probe.py");
    let relay = root
        .join("services")
        .join("iris-voice-relay")
        .join("iris_voice_relay.py");
    let pieces = ["5", "0", "+", " ", "\n", "\u{1c}", "\u{665}"];
    let mut texts = strings(&pieces, 4);
    texts.extend(written);
    let lines = texts
        .iter()
        .map(|t| format!("d:{}", hex(t.as_bytes())))
        .collect();
    let Some(out) = answers(&script, &[&relay], lines) else {
        return;
    };
    for (text, relay) in texts.iter().zip(&out) {
        let ours = parse_original(text).map_or("-".to_string(), |v| v.to_string());
        let explained = text.contains(['+', '\u{1c}', '\u{665}'])
            || text.chars().filter(char::is_ascii_digit).count() > 3;
        assert!(
            ours == *relay || explained,
            "{text:?}: listener {ours} relay {relay}"
        );
    }
}

/// The program never unmutes the microphone on its own: the only shell command it runs is
/// `MIC_UNMUTE_CMD`, read only from the environment (argument; the check reads the sources). That
/// the unit does not set it is checked from the repository's own tests, which may read the unit
/// files (`mic-unmute-test.sh`).
#[test]
fn nothing_unmutes_the_microphone_unless_the_unit_says_so() {
    let main = Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("src")
        .join("main.rs");
    let main = std::fs::read_to_string(main).expect("main");
    assert_eq!(
        main.matches("Command::new(\"sh\")").count(),
        1,
        "one shell command"
    );
    assert_eq!(main.matches("std::env::var(\"MIC_UNMUTE_CMD\")").count(), 1);
    assert!(main.contains("fn run_unmute(cmd: &str)"));
}
