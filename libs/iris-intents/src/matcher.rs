//! The relay's matcher, `match` in `iris_intents.py`: a transcript becomes an [`Intent`] when
//! the whole utterance is one of the plain commands, and `None` for everything else, which
//! goes to Hermes. The rows and their patterns are the grammar's (`grammar.rs`); what this
//! module adds is the relay's order of attempts:
//!
//! 1. the spoken-word aliases are applied and the result matched, but an intent that takes free
//!    text (a song or artist name, what a reminder is about: [`FREE_TEXT`]) is taken from the
//!    words as heard, so "play lamb of god" is never a search for "lamp of god" and "remind me
//!    to feed the lamb" never stores "feed the lamp";
//! 2. the words as heard are matched, then read as a lamp phrase with a look name one edit away
//!    repaired (`lamp.rs`);
//! 3. a "bent" command (a command with its first sound lost) counts only while music plays;
//! 4. last, the learned aliases, which share that one `playing` answer.

use crate::aliases::Aliases;
use crate::context::{context_with, Subject};
use crate::grammar::{exact_row, Args, HEARD_IN_CONTEXT, HEARD_OK, WAKE_ONLY};
use crate::lamp::match_repaired_lamp;
use crate::learned::{LearnedAliases, LearnedEntry};
use crate::text::normalize;
use crate::{Origin, MEDIA_WORDS};

/// The arguments that are free text (the relay's `FREE_TEXT`): a song or artist name (`q`), what
/// a reminder is about (`what`). An intent with one is never matched on aliased words, so the
/// words are the ones that were said. Every other argument is a fixed alternation (a number, a
/// unit, a look, a party mode) that the aliases are meant to repair.
pub const FREE_TEXT: &[&str] = &["q", "what"];

/// A command the matcher recognised: the relay's `Intent`.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Intent {
    /// The row name: `time`, `set_volume`, `lamp_look`, ...
    pub name: &'static str,
    /// The named groups of the pattern that matched, as the relay's `groupdict()`: a group that
    /// took no part is present and `None`.
    pub args: Args,
    /// The normalised utterance the pattern matched (aliased, or with a look name repaired for
    /// the lamp).
    pub text: String,
}

impl Intent {
    pub(crate) fn new(name: &'static str, args: Args, text: &str) -> Intent {
        Intent {
            name,
            args,
            text: text.to_string(),
        }
    }

    /// The value of the group `key`, when it took part.
    pub fn arg(&self, key: &str) -> Option<&str> {
        self.args.get(key)?.as_deref()
    }

    /// The seconds a timer intent asks for ([`crate::duration_seconds`]).
    pub fn duration_seconds(&self) -> Option<u64> {
        crate::listener::duration_seconds(|k| self.arg(k))
    }

    /// The minutes a `call_start` intent asks for ([`crate::call_minutes`]).
    pub fn call_minutes(&self) -> Option<u64> {
        crate::listener::call_minutes(|k| self.arg(k))
    }

    /// What the relay runs for this intent: `Local.do_<handler>`. The row name, except that
    /// `play_music` is `play`.
    pub fn handler(&self) -> &'static str {
        if self.name == "play_music" {
            "play"
        } else {
            self.name
        }
    }
}

/// The first row that covers all of `core`, as an intent (the relay's `first_intent`). A bare
/// "play" needs a wake session and so does call mode ("room talk in a follow window must not
/// start call mode"). When no row covers it the text is read as a lamp phrase whose look name
/// may be one edit off.
pub(crate) fn first_intent(core: &str, origin: Origin) -> Option<Intent> {
    if core.is_empty() || (WAKE_ONLY.contains(&core) && origin != Origin::Wake) {
        return None;
    }
    let toks: Vec<&str> = core.split(' ').collect();
    match exact_row(&toks, |_| true) {
        Some(("call_start", _)) if origin != Origin::Wake => None,
        Some((name, args)) => Some(Intent::new(name, args, core)),
        None => match_repaired_lamp(core),
    }
}

/// Whether a session of this `origin` may run `intent` locally: one without a wake phrase
/// (`Heard`, `Armed`; maybe the TV) runs only the music and volume intents of [`HEARD_OK`], and
/// the ones of [`HEARD_IN_CONTEXT`] while `in_context` says music is going.
pub fn allowed(intent: &Intent, origin: Origin, in_context: bool) -> bool {
    !matches!(origin, Origin::Heard | Origin::Armed)
        || HEARD_OK.contains(&intent.name)
        || (in_context && HEARD_IN_CONTEXT.contains(&intent.name))
}

/// True when the normalised text holds a player or volume word.
pub fn has_media_word(core: &str) -> bool {
    core.split_whitespace().any(|w| MEDIA_WORDS.contains(&w))
}

/// Whether a learned `entry` may run for a session of `origin`: with `while_playing` only while
/// music plays, otherwise only for the wake and follow origins.
fn entry_applies(entry: &LearnedEntry, origin: Origin, playing: bool) -> bool {
    if entry.while_playing {
        playing
    } else {
        matches!(origin, Origin::Wake | Origin::Follow)
    }
}

/// The matcher: the alias table and the learned aliases it reads. The relay builds one and
/// asks it about every utterance.
pub struct Matcher {
    aliases: Aliases,
    learned: LearnedAliases,
}

impl Matcher {
    /// A matcher with the alias table `aliases` and the learned aliases `learned`.
    pub fn new(aliases: Aliases, learned: LearnedAliases) -> Matcher {
        Matcher { aliases, learned }
    }

    /// The matcher the relay runs: the embedded `aliases.json` and the learned aliases of
    /// `learned`.
    pub fn builtin(learned: LearnedAliases) -> Matcher {
        Matcher::new(Aliases::builtin(), learned)
    }

    /// The intent for a whole-utterance command, or `None` (send it to Hermes). `origin` is the
    /// session's origin from the listener; `playing` says whether music is playing, which only
    /// a "bent" command and a learned alias tied to playing music ask.
    pub fn matches(&self, text: &str, origin: Origin, playing: bool) -> Option<Intent> {
        let core = normalize(text);
        let aliased = first_intent(&self.aliases.apply(&core), origin);
        if let Some(found) = aliased.filter(|i| !FREE_TEXT.iter().any(|k| i.args.contains_key(k))) {
            return Some(found);
        }
        first_intent(&core, origin)
            .or_else(|| self.bent_intent(&core, origin, playing))
            .or_else(|| self.learned_intent(&core, origin, playing))
    }

    /// The intent of the "bent" command that is the whole of `core`, while music plays.
    fn bent_intent(&self, core: &str, origin: Origin, playing: bool) -> Option<Intent> {
        let command = self.aliases.bent_command(core).filter(|c| !c.is_empty())?;
        if playing {
            first_intent(command, origin)
        } else {
            None
        }
    }

    /// The intent of the learned alias whose `heard` is the whole of `core`. The first entry
    /// that applies decides, even when its command does not run for this origin.
    fn learned_intent(&self, core: &str, origin: Origin, playing: bool) -> Option<Intent> {
        let entries = self.learned.entries();
        let entry = entries
            .iter()
            .find(|e| e.heard == core && entry_applies(e, origin, playing))?;
        first_intent(&entry.to, origin)
    }

    /// The intent a session without a wake phrase (`Heard`, `Armed`) may run, or `None` (drop
    /// it): an intent of [`HEARD_OK`] when the words that were said hold a media word, or one of
    /// [`HEARD_IN_CONTEXT`] while `in_context` says music is going. The test is on what was said,
    /// not on the intent's text: an alias rewrites "or all" into "pause the music", and that
    /// "music" is not something that was said.
    pub fn heard_command(&self, text: &str, playing: bool, in_context: bool) -> Option<Intent> {
        let intent = self.matches(text, Origin::Heard, playing)?;
        (allowed(&intent, Origin::Heard, in_context) && has_media_word(&normalize(text)))
            .then_some(intent)
    }

    /// The relay's `context_match`: the follow-up a short utterance means after the last
    /// action, or `None`. A lamp phrase is read through the alias table this matcher holds (the
    /// free function [`context_match`](crate::context_match) reads the embedded one).
    pub fn context_match(
        &self,
        text: &str,
        origin: Origin,
        subject: Subject,
        lamp_party: bool,
        last_step: Option<&str>,
    ) -> Option<Intent> {
        context_with(&self.aliases, text, origin, subject, lamp_party, last_step)
    }

    /// The learned aliases this matcher reads.
    pub fn learned(&self) -> &LearnedAliases {
        &self.learned
    }

    /// The text of the alias table as it applies to a normalised utterance (the relay's `alias`).
    pub fn alias(&self, core: &str) -> String {
        self.aliases.apply(core)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn matcher() -> Matcher {
        Matcher::builtin(LearnedAliases::none())
    }

    fn name(text: &str, origin: Origin, playing: bool) -> Option<&'static str> {
        matcher().matches(text, origin, playing).map(|i| i.name)
    }

    #[test]
    fn a_playlist_without_a_wake_phrase_runs_only_in_a_music_context() {
        let m = Matcher::builtin(LearnedAliases::none());
        let said = "play from the playlist abc";
        assert!(m.heard_command(said, false, false).is_none());
        assert!(m.heard_command(said, true, false).is_none());
        let got = m.heard_command(said, false, true).expect("in a context");
        assert_eq!((got.name, got.arg("q")), ("play_playlist", Some("abc")));
        // the context lets in the playlist and nothing else, and the media word is still needed
        assert!(m.heard_command("what time is it", false, true).is_none());
        assert!(m
            .heard_command("set a timer for 5 minutes", false, true)
            .is_none());
        assert!(m.heard_command("play the abc", false, true).is_none());
        let at = |name: &'static str| Intent::new(name, Default::default(), "x");
        assert!(allowed(&at("play_playlist"), Origin::Wake, false));
        assert!(!allowed(&at("play_playlist"), Origin::Armed, false));
        assert!(allowed(&at("play_playlist"), Origin::Armed, true));
        assert!(!allowed(&at("timer_set"), Origin::Heard, true));
    }

    #[test]
    fn a_command_is_matched_with_its_slots_and_the_text_it_matched() {
        let found = matcher()
            .matches("Set a timer for 10 minutes.", Origin::Wake, false)
            .expect("a timer");
        assert_eq!(found.name, "timer_set");
        assert_eq!(found.text, "set a timer for 10 minutes");
        assert_eq!(found.arg("n"), Some("10"));
        assert_eq!(found.arg("u"), Some("minutes"));
        assert_eq!(
            found.args.get("half"),
            Some(&None),
            "a group that took no part is None"
        );
        assert_eq!(found.handler(), "timer_set");
        let play = matcher()
            .matches("play some music", Origin::Wake, false)
            .expect("play");
        assert_eq!((play.name, play.handler()), ("play_music", "play"));
    }

    #[test]
    fn a_bare_play_and_call_mode_need_a_wake_session() {
        assert_eq!(name("play", Origin::Wake, false), Some("play_music"));
        assert_eq!(name("play", Origin::Follow, false), None);
        assert_eq!(
            name("I'm on a call", Origin::Wake, false),
            Some("call_start")
        );
        assert_eq!(name("I'm on a call", Origin::Follow, false), None);
        assert_eq!(name("call's over", Origin::Follow, false), Some("call_end"));
    }

    #[test]
    fn aliases_apply_to_commands_but_never_to_a_play_request() {
        assert_eq!(
            name("turn on the lamb", Origin::Wake, false),
            Some("lamp_on")
        );
        let found = matcher()
            .matches("play lamb of god", Origin::Wake, false)
            .expect("a name");
        assert_eq!(
            (found.name, found.arg("q")),
            ("play_named", Some("lamb of god"))
        );
        assert_eq!(found.text, "play lamb of god");
        let found = matcher()
            .matches("play some music from sponifier", Origin::Wake, false)
            .expect("play");
        assert_eq!(
            (found.name, found.text.as_str()),
            ("play_music", "play some music from spotify")
        );
    }

    #[test]
    fn a_bent_command_needs_the_music_and_the_whole_utterance() {
        for said in ["Or the songs.", "Yeah it is all songs.", "was all"] {
            assert_eq!(name(said, Origin::Wake, true), Some("pause"), "{said}");
            assert_eq!(name(said, Origin::Wake, false), None, "{said}");
        }
        assert_eq!(name("all songs by Coldplay", Origin::Wake, true), None);
        let heard = matcher()
            .heard_command("Yeah it is all songs.", true, false)
            .expect("a bent pause");
        assert_eq!(
            (heard.name, heard.text.as_str()),
            ("pause", "pause the music")
        );
        assert!(matcher()
            .heard_command("Yeah it is all songs.", false, false)
            .is_none());
    }

    #[test]
    fn a_session_without_a_wake_phrase_runs_music_with_a_media_word_only() {
        let m = matcher();
        for said in ["stop the song", "louder", "volume 40", "what song is this"] {
            assert!(m.heard_command(said, false, false).is_some(), "{said}");
        }
        for said in [
            "pause",
            "next",
            "turn it up",
            "play some music",
            "thanks",
            "turn off the lights",
        ] {
            assert!(m.heard_command(said, false, false).is_none(), "{said}");
        }
    }

    #[test]
    fn the_media_word_is_tested_on_the_words_that_were_said() {
        let m = matcher();
        for said in ["or all", "was all", "paws all", "pose all"] {
            let found = m
                .matches(said, Origin::Heard, true)
                .expect("the alias is a pause");
            assert_eq!(
                (found.name, found.text.as_str()),
                ("pause", "pause the music"),
                "{said}"
            );
            assert!(
                m.heard_command(said, true, false).is_none(),
                "{said} said no media"
            );
        }
        for (said, want) in [
            ("Or the songs.", "pause"),
            ("all this music", "pause"),
            ("Pause the music", "pause"),
            ("next song", "next"),
            ("louder", "volume_up"),
        ] {
            let got = m.heard_command(said, true, false).map(|i| i.name);
            assert_eq!(got, Some(want), "{said} said a media word");
        }
        // an alias can supply the media word as well: "pause sponifier" is "pause spotify"
        assert!(m.matches("pause sponifier", Origin::Heard, false).is_some());
        assert!(m.heard_command("pause sponifier", false, false).is_none());
        assert!(m.heard_command("pause spotify", false, false).is_some());
    }

    #[test]
    fn what_a_reminder_is_about_is_taken_from_the_words_as_heard() {
        let m = matcher();
        for (said, what) in [
            ("remind me in 5 minutes to feed the lamb", "feed the lamb"),
            ("Remind me to feed the lamb in 5 minutes.", "feed the lamb"),
            ("in an hour remind me to call lump", "call lump"),
            (
                "remind me in 10 minutes to book party more",
                "book party more",
            ),
            (
                "remind me in 2 minutes to turn on the lamb",
                "turn on the lamb",
            ),
        ] {
            let found = m.matches(said, Origin::Wake, false).expect("a reminder");
            assert_eq!(found.name, "timer_set", "{said}");
            assert_eq!(found.arg("what"), Some(what), "{said}");
        }
        let none = Matcher::new(Aliases::none(), LearnedAliases::none());
        let found = none.matches(
            "remind me in 5 minutes to feed the lamb",
            Origin::Wake,
            false,
        );
        assert_eq!(
            found
                .and_then(|i| i.arg("what").map(str::to_string))
                .as_deref(),
            Some("feed the lamb")
        );
    }

    #[test]
    fn without_an_alias_table_nothing_is_repaired() {
        let none = Matcher::new(Aliases::none(), LearnedAliases::none());
        for said in [
            "turn on the lamb",
            "turn on the lump",
            "turn the laps off",
            "change the lamp to party more",
            "change the lamp to chilled",
        ] {
            assert_eq!(none.matches(said, Origin::Wake, false), None, "{said}");
        }
        let lamps = none.matches("turn on the lamps", Origin::Wake, false);
        assert_eq!(
            lamps.map(|i| i.name),
            Some("lamp_on"),
            "a plural is a lamp name"
        );
    }

    #[test]
    fn the_matcher_reads_a_follow_up_through_its_own_table() {
        let follow = |m: &Matcher, said| {
            m.context_match(said, Origin::Wake, Subject::Lamp, false, None)
                .map(|i| i.name)
        };
        let mine = Aliases::from_json(r#"{"replace": {"wam": "warm"}}"#).unwrap();
        let mine = Matcher::new(mine, LearnedAliases::none());
        assert_eq!(follow(&mine, "wam"), Some("lamp_look"));
        assert_eq!(follow(&matcher(), "wam"), None);
        assert_eq!(follow(&matcher(), "chilly more"), Some("lamp_party"));
    }

    #[test]
    fn learned_aliases_come_last_and_share_the_playing_answer() {
        let dir = iris_core::scratch::Scratch::new("matcher-learned").unwrap();
        let path = dir.join("aliases.learned.json");
        std::fs::write(
            &path,
            r#"{"learned": [
                {"heard": "zork the bar", "to": "skip the song", "while_playing": true},
                {"heard": "lights please now", "to": "louder"},
                {"heard": "pause the music", "to": "louder"}
            ]}"#,
        )
        .unwrap();
        let m = Matcher::builtin(LearnedAliases::new(path, None));
        assert_eq!(
            m.matches("Zork the bar.", Origin::Wake, true)
                .map(|i| i.name),
            Some("next")
        );
        assert_eq!(m.matches("Zork the bar.", Origin::Wake, false), None);
        assert_eq!(m.matches("zork the bar and more", Origin::Wake, true), None);
        assert_eq!(
            m.matches("Lights please now!", Origin::Follow, false)
                .map(|i| i.name),
            Some("volume_up")
        );
        assert_eq!(m.matches("lights please now", Origin::Heard, false), None);
        assert_eq!(
            m.matches("pause the music", Origin::Wake, false)
                .map(|i| i.name),
            Some("pause")
        );
    }
}
