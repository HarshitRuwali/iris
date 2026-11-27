//! The optional second recogniser for commands (`COMMAND_ASR_DIR`): which utterances it
//! decodes, how its text replaces the main recogniser's, and the padding it needs.
//!
//! The main recogniser (Parakeet TDT v3 with the "Iris" hotword boost) decodes every
//! utterance and decides the route: wake, follow-up, lone media command or ignored. Only an
//! utterance routed as one of the first three is decoded again by the command recogniser, so
//! room speech that is dropped never costs a second decode. Nothing here touches a model: the
//! recognisers are the [`Decode`] trait, so the rules are unit tested with fakes.

use crate::{
    heard_command, non_negative, route_utterance_kws, wake_command, Decision, KwsGate, OpenSession,
    Route, RouteLimits, Window, SR,
};
use std::time::Instant;

/// `COMMAND_PAD_S` when unset: seconds of digital silence put before and after an utterance
/// for the command recogniser. The Unified model returns nothing for some very short clips
/// ("Good night.", "Yeah.") without it.
pub const PAD_S: f64 = 0.5;

/// The files a Parakeet transducer directory must hold for the recogniser to load.
pub const MODEL_FILES: [&str; 4] = [
    "encoder.int8.onnx",
    "decoder.int8.onnx",
    "joiner.int8.onnx",
    "tokens.txt",
];

/// A recogniser: audio (16 kHz mono samples) in, the transcript out, as the model wrote it.
pub trait Decode {
    /// Transcribe a complete utterance.
    fn decode(&self, audio: &[f32]) -> String;
}

/// `audio` with `pad_s` seconds of digital silence before and after it.
pub fn padded(audio: &[f32], pad_s: f64) -> Vec<f32> {
    let pad = (pad_s.max(0.0) * f64::from(SR)).round() as usize;
    let mut out = vec![0.0; pad];
    out.extend_from_slice(audio);
    out.resize(out.len() + pad, 0.0);
    out
}

/// The command recogniser and the padding it is fed with.
pub struct CommandAsr<D> {
    dec: D,
    pad_s: f64,
}

impl<D: Decode> CommandAsr<D> {
    /// `dec` decoding every utterance with `pad_s` seconds of silence on both ends.
    pub fn new(dec: D, pad_s: f64) -> Self {
        CommandAsr { dec, pad_s }
    }

    /// Transcribe `audio` padded with silence.
    pub fn decode(&self, audio: &[f32]) -> String {
        self.dec.decode(&padded(audio, self.pad_s))
    }
}

/// What a decode by the command recogniser took and whether its text was the one used.
#[derive(Clone, Copy, Debug, PartialEq)]
pub struct CmdNote {
    /// Seconds the command recogniser's decode took.
    pub secs: f64,
    /// Its text was acted on; false when it was empty or unusable and the main text stood.
    pub used: bool,
}

impl CmdNote {
    /// The event line fields: ` asr=cmd cmd_decode_s=0.31` when its text was used, ` asr=main
    /// cmd_decode_s=0.31` when it was decoded but the main text stood.
    pub fn log_fields(&self) -> String {
        let asr = if self.used { "cmd" } else { "main" };
        format!(" asr={asr} cmd_decode_s={:.2}", self.secs)
    }
}

/// [`CmdNote::log_fields`], or nothing when the command recogniser did not run.
pub fn note_fields(note: Option<CmdNote>) -> String {
    note.map(|n| n.log_fields()).unwrap_or_default()
}

/// An utterance after the command recogniser has had its say.
#[derive(Clone, Debug, PartialEq)]
pub struct Refined {
    /// The route the main recogniser's transcript decided, with the command of a
    /// [`Route::WakeCommand`] taken from the command recogniser when its text was usable.
    pub route: Route,
    /// The transcript to act on: the command recogniser's for a follow-up or a lone media
    /// command when it was usable, else the main recogniser's. For a wake command it is always the
    /// main transcript (the wake phrase as the main recogniser heard it).
    pub text: String,
    /// Set when the command recogniser decoded this utterance.
    pub note: Option<CmdNote>,
}

/// Decode `audio` with `cmd`, with the seconds it took.
fn timed<D: Decode>(cmd: &CommandAsr<D>, audio: &[f32]) -> (String, f64) {
    let t = Instant::now();
    let heard = cmd.decode(audio);
    (heard, t.elapsed().as_secs_f64())
}

/// Let the command recogniser re-decode an utterance the main recogniser (`text`) routed as
/// `route`. Only a wake command, a follow-up and a lone media command are decoded again; a
/// bare wake and ignored speech never are. `cmd` of `None` returns everything as it was.
///
/// - Wake command: its wake phrase is taken off the command recogniser's text with the same
///   rules as for the main one ([`wake_command`], so "Iris", "Irish", "It is," and the other
///   spellings count). The command is what is left. When that text holds no wake phrase, or
///   nothing after it, the main recogniser's command stands.
/// - Follow-up: the command recogniser's text, when it is not empty.
/// - Lone media command: its text, when it is still one ([`heard_command`]).
pub fn refine<D: Decode>(
    route: Route,
    text: &str,
    audio: &[f32],
    cmd: Option<&CommandAsr<D>>,
    limits: &RouteLimits,
) -> Refined {
    let Some(cmd) = cmd else {
        return Refined {
            route,
            text: text.to_string(),
            note: None,
        };
    };
    let audio_s = audio.len() as f64 / f64::from(SR);
    match route {
        Route::Ignored | Route::BareWake => Refined {
            route,
            text: text.to_string(),
            note: None,
        },
        Route::WakeCommand(main_cmd) => {
            let (heard, secs) = timed(cmd, audio);
            let better = wake_command(&heard).filter(|c| !c.trim().is_empty());
            let note = CmdNote {
                secs,
                used: better.is_some(),
            };
            Refined {
                route: Route::WakeCommand(better.unwrap_or(main_cmd)),
                text: text.to_string(),
                note: Some(note),
            }
        }
        Route::FollowUp | Route::Heard => {
            let (heard, secs) = timed(cmd, audio);
            let said = heard.trim();
            let usable = match route {
                Route::Heard => {
                    heard_command(said, audio_s, limits.heard_max_words, limits.heard_max_s)
                }
                _ => !said.is_empty(),
            };
            Refined {
                text: if usable { said } else { text }.to_string(),
                route,
                note: Some(CmdNote { secs, used: usable }),
            }
        }
    }
}

/// What routing an utterance needs besides its audio.
pub struct Ctx<'a> {
    /// Seconds of audio in the utterance.
    pub audio_s: f64,
    /// Audio time at which it began.
    pub started_at: f64,
    /// The follow or answer window.
    pub window: &'a Window,
    /// The open session, if any.
    pub open: Option<OpenSession>,
    /// The limits on a lone media command and a session.
    pub limits: &'a RouteLimits,
    /// What the keyword spotter may decide.
    pub gate: KwsGate,
}

/// An utterance decoded and routed.
#[derive(Debug)]
pub struct Heard {
    /// The main recogniser's transcript, which decided the route.
    pub text: String,
    /// Seconds the main recogniser's decode took.
    pub main_s: f64,
    /// How the main transcript was routed.
    pub decision: Decision,
    /// What to act on: the route and text after the command recogniser.
    pub refined: Refined,
}

/// Decode an utterance with the main recogniser, route it by that transcript, then let the
/// command recogniser (if there is one) re-decode it when the route calls for it ([`refine`]).
pub fn hear<M: Decode, C: Decode>(
    main: &M,
    cmd: Option<&CommandAsr<C>>,
    audio: &[f32],
    ctx: &Ctx,
) -> Heard {
    let t = Instant::now();
    let text = main.decode(audio);
    let main_s = t.elapsed().as_secs_f64();
    let decision = route_utterance_kws(
        &text,
        ctx.audio_s,
        ctx.started_at,
        ctx.window,
        ctx.open,
        ctx.limits,
        ctx.gate,
    );
    let refined = refine(decision.route.clone(), &text, audio, cmd, ctx.limits);
    Heard {
        text,
        main_s,
        decision,
        refined,
    }
}

/// Which recognisers decode the open capture for a partial transcript at this chunk.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct PartialPlan {
    /// The main recogniser (barge-in needs her name as the hotword boost spells it).
    pub main: bool,
    /// The command recogniser.
    pub cmd: bool,
}

/// Who decodes a partial: barge-in (`barge`) always takes the main recogniser. The early close
/// (`early`) takes the command recogniser when there is one (`has_cmd`) and the capture belongs to
/// his own wake or follow conversation (`conversation`), where the text is a command; outside
/// one the partial only looks for a wake phrase, which is the main recogniser's job.
pub fn partial_plan(barge: bool, early: bool, conversation: bool, has_cmd: bool) -> PartialPlan {
    let cmd = early && conversation && has_cmd;
    PartialPlan {
        main: barge || (early && !cmd),
        cmd,
    }
}

/// What `COMMAND_ASR_DIR` and `COMMAND_PAD_S` ask for.
#[derive(Clone, Debug, PartialEq)]
pub enum Plan {
    /// `COMMAND_ASR_DIR` is unset (or empty): one recogniser, as before.
    Unset,
    /// Load the model in `dir` and pad with `pad_s` seconds of silence.
    On {
        /// The Parakeet transducer directory.
        dir: String,
        /// Seconds of silence before and after each utterance.
        pad_s: f64,
    },
    /// Set but unusable, with the reason: the listener runs on the main recogniser alone.
    Off(String),
}

impl Plan {
    /// The event line printed once at start; `None` when the setting is unset, so the output
    /// of a listener without it does not change.
    pub fn log_line(&self) -> Option<String> {
        match self {
            Plan::Unset => None,
            Plan::On { dir, pad_s } => Some(format!("COMMAND_ASR on dir={dir} pad_s={pad_s:.2}")),
            Plan::Off(why) => Some(format!("COMMAND_ASR off ({why}), main recogniser only")),
        }
    }
}

/// The plan from `COMMAND_ASR_DIR` and `COMMAND_PAD_S` (`exists` says whether a file does).
/// `COMMAND_PAD_S` is read only when the directory is set, and a bad value (not a number of 0
/// or more) is an error naming it. A directory without the model files is [`Plan::Off`], like
/// missing hotword files: the voice loop keeps running on the main recogniser.
pub fn plan(
    dir: Option<&str>,
    pad: Option<&str>,
    exists: impl Fn(&str) -> bool,
) -> Result<Plan, String> {
    let Some(dir) = dir.map(str::trim).filter(|d| !d.is_empty()) else {
        return Ok(Plan::Unset);
    };
    let pad_s = non_negative(pad, "COMMAND_PAD_S", PAD_S)?;
    for file in MODEL_FILES {
        if !exists(&format!("{dir}/{file}")) {
            return Ok(Plan::Off(format!("COMMAND_ASR_DIR {dir} has no {file}")));
        }
    }
    Ok(Plan::On {
        dir: dir.to_string(),
        pad_s,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{KwsMode, WakeStrength};
    use std::cell::{Cell, RefCell};

    /// A recogniser that says `text` and remembers every audio it was given.
    struct Fake {
        text: RefCell<String>,
        seen: RefCell<Vec<Vec<f32>>>,
        calls: Cell<usize>,
    }

    impl Fake {
        fn says(text: &str) -> Fake {
            Fake {
                text: RefCell::new(text.to_string()),
                seen: RefCell::new(Vec::new()),
                calls: Cell::new(0),
            }
        }

        fn calls(&self) -> usize {
            self.calls.get()
        }
    }

    impl Decode for &Fake {
        fn decode(&self, audio: &[f32]) -> String {
            self.calls.set(self.calls.get() + 1);
            self.seen.borrow_mut().push(audio.to_vec());
            self.text.borrow().clone()
        }
    }

    fn limits() -> RouteLimits {
        RouteLimits {
            heard_max_words: 6,
            heard_max_s: 4.0,
            session_max_s: 30.0,
        }
    }

    fn clip() -> Vec<f32> {
        vec![0.25; 8000]
    }

    /// `CommandAsr` over a fake with the default padding.
    fn asr(fake: &Fake) -> CommandAsr<&Fake> {
        CommandAsr::new(fake, PAD_S)
    }

    /// Decode and route a clip: the main fake says `main`, the command fake `cmd`. `window`
    /// and `open` are the state routing starts from.
    fn run(
        main: &str,
        cmd: Option<&str>,
        window: Window,
        open: Option<OpenSession>,
    ) -> (Heard, Fake, Fake) {
        let (m, c) = (Fake::says(main), Fake::says(cmd.unwrap_or("")));
        let audio = clip();
        let limits = limits();
        let ctx = Ctx {
            audio_s: 0.5,
            started_at: 10.0,
            window: &window,
            open,
            limits: &limits,
            gate: KwsGate::OFF,
        };
        let a = asr(&c);
        let heard = hear(&&m, cmd.map(|_| &a), &audio, &ctx);
        (heard, m, c)
    }

    fn follow_window() -> Window {
        let mut w = Window::closed();
        w.wake(10.0, 8.0);
        w
    }

    #[test]
    fn padding_puts_silence_on_both_ends_and_keeps_the_audio() {
        let audio = clip();
        let out = padded(&audio, 0.5);
        assert_eq!(out.len(), audio.len() + 2 * 8000);
        assert!(out[..8000].iter().all(|&x| x == 0.0));
        assert_eq!(&out[8000..8000 + audio.len()], &audio[..]);
        assert!(out[8000 + audio.len()..].iter().all(|&x| x == 0.0));
        assert_eq!(padded(&audio, 0.0), audio);
        assert_eq!(padded(&audio, -1.0), audio, "a negative pad is none");
    }

    #[test]
    fn the_command_recogniser_decodes_the_padded_audio() {
        let fake = Fake::says("turn off the lamp");
        let a = CommandAsr::new(&fake, 0.5);
        assert_eq!(a.decode(&clip()), "turn off the lamp");
        let seen = fake.seen.borrow();
        assert_eq!(seen.len(), 1);
        assert_eq!(seen[0].len(), clip().len() + 16000, "0.5 s on each end");
        assert!(seen[0][..8000].iter().all(|&x| x == 0.0));
        assert!(seen[0][seen[0].len() - 8000..].iter().all(|&x| x == 0.0));
    }

    #[test]
    fn the_pad_follows_the_setting() {
        let fake = Fake::says("x");
        CommandAsr::new(&fake, 0.25).decode(&clip());
        assert_eq!(fake.seen.borrow()[0].len(), clip().len() + 2 * 4000);
    }

    #[test]
    fn ignored_speech_is_never_decoded_again() {
        // no wake phrase, no window, no session, no media word
        let (h, m, c) = run(
            "they said it was fine",
            Some("they said it was fine"),
            Window::closed(),
            None,
        );
        assert_eq!(h.decision.route, Route::Ignored);
        assert_eq!(h.refined.route, Route::Ignored);
        assert_eq!(h.refined.note, None);
        assert_eq!((m.calls(), c.calls()), (1, 0));
    }

    #[test]
    fn a_bare_wake_is_never_decoded_again() {
        let (h, m, c) = run("Iris.", Some("Iris."), Window::closed(), None);
        assert_eq!(h.refined.route, Route::BareWake);
        assert_eq!((m.calls(), c.calls()), (1, 0));
    }

    #[test]
    fn every_utterance_is_decoded_by_the_main_recogniser_first() {
        for (main, window) in [
            ("they said it was fine", Window::closed()),
            ("Iris, turn out the", Window::closed()),
            ("Don't the", follow_window()),
        ] {
            let (h, m, _) = run(main, Some("anything"), window, None);
            assert_eq!(m.calls(), 1, "{main}");
            assert_eq!(h.text, main);
        }
    }

    #[test]
    fn a_wake_command_takes_its_command_from_the_command_recogniser() {
        let (h, m, c) = run(
            "Iris, turn out the",
            Some("Iris, turn off the lamp."),
            Window::closed(),
            None,
        );
        assert_eq!(h.decision.route, Route::WakeCommand("turn out the".into()));
        assert_eq!(
            h.refined.route,
            Route::WakeCommand("turn off the lamp.".into())
        );
        assert_eq!(
            h.refined.text, "Iris, turn out the",
            "the wake text is the main one"
        );
        let note = h.refined.note.expect("the command recogniser ran");
        assert!(note.used);
        assert_eq!((m.calls(), c.calls()), (1, 1));
        assert_eq!(
            h.decision.strength,
            Some(WakeStrength::Name),
            "the wake strength is the main recogniser's"
        );
    }

    #[test]
    fn the_wake_phrase_is_stripped_in_every_spelling_the_main_lists_know() {
        for said in [
            "Iris, turn off the lamp.",
            "Irish turn off the lamp.",
            "Hey Iris, turn off the lamp.",
            "Hey Irish, turn off the lamp.",
            "It is, turn off the lamp.",
            "Yeah it is, turn off the lamp.",
            "Here it is turn off the lamp.",
            "Alice turn off the lamp.",
            "Okay Iris turn off the lamp.",
        ] {
            let (h, _, _) = run("Iris, turn out the", Some(said), Window::closed(), None);
            assert_eq!(
                h.refined.route,
                Route::WakeCommand("turn off the lamp.".into()),
                "{said}"
            );
            assert!(h.refined.note.unwrap().used, "{said}");
        }
    }

    #[test]
    fn a_wake_command_falls_back_to_the_main_text_when_the_new_one_is_unusable() {
        for said in [
            "",                   // nothing
            "   ",                // blanks
            "Turn off the lamp.", // no wake phrase heard
            "Iris.",              // only the wake phrase
            "Iris,",              // ditto
        ] {
            let (h, m, c) = run("Iris, turn out the", Some(said), Window::closed(), None);
            assert_eq!(
                h.refined.route,
                Route::WakeCommand("turn out the".into()),
                "{said:?}"
            );
            let note = h.refined.note.expect("it was decoded");
            assert!(!note.used, "{said:?}");
            assert_eq!(note.log_fields().split(' ').nth(1), Some("asr=main"));
            assert_eq!((m.calls(), c.calls()), (1, 1));
        }
    }

    #[test]
    fn a_follow_up_is_decoded_again_and_takes_the_new_text() {
        let (h, m, c) = run(
            "Change the lamb to party more.",
            Some("  Change the lamp to party mode. "),
            follow_window(),
            None,
        );
        assert_eq!(h.decision.route, Route::FollowUp);
        assert_eq!(h.refined.route, Route::FollowUp);
        assert_eq!(h.refined.text, "Change the lamp to party mode.");
        assert!(h.refined.note.unwrap().used);
        assert_eq!((m.calls(), c.calls()), (1, 1));
    }

    #[test]
    fn the_next_phrase_of_an_open_session_is_a_follow_up_too() {
        let open = OpenSession {
            woke: true,
            opened_in_follow: false,
            audio_s: 3.0,
        };
        let (h, _, c) = run(
            "default warmlet",
            Some("default warm light"),
            Window::closed(),
            Some(open),
        );
        assert_eq!(h.refined.route, Route::FollowUp);
        assert_eq!(h.refined.text, "default warm light");
        assert_eq!(c.calls(), 1);
    }

    #[test]
    fn an_empty_command_text_leaves_the_follow_up_as_the_main_recogniser_heard_it() {
        let (h, _, c) = run("Don't the", Some("  "), follow_window(), None);
        assert_eq!(h.refined.text, "Don't the");
        assert!(!h.refined.note.unwrap().used);
        assert_eq!(c.calls(), 1);
    }

    #[test]
    fn empty_speech_in_a_window_is_not_a_follow_up_and_costs_no_second_decode() {
        let (h, _, c) = run("", Some("Good night."), follow_window(), None);
        assert_eq!(h.refined.route, Route::Ignored);
        assert_eq!(c.calls(), 0);
    }

    #[test]
    fn a_lone_media_command_is_decoded_again_and_kept_only_while_it_is_one() {
        let (h, _, c) = run(
            "stop the song",
            Some("Stop the song."),
            Window::closed(),
            None,
        );
        assert_eq!(h.decision.route, Route::Heard);
        assert_eq!(h.refined.text, "Stop the song.");
        assert!(h.refined.note.unwrap().used);
        assert_eq!(c.calls(), 1);
        // the new text lost the media word: the main text stands
        let (h, _, _) = run(
            "stop the song",
            Some("Stop the sun."),
            Window::closed(),
            None,
        );
        assert_eq!(h.refined.route, Route::Heard);
        assert_eq!(h.refined.text, "stop the song");
        assert!(!h.refined.note.unwrap().used);
    }

    #[test]
    fn without_a_command_recogniser_nothing_changes() {
        let main = "Iris, turn out the";
        let (h, m, _) = run(main, None, Window::closed(), None);
        assert_eq!(h.refined.route, h.decision.route);
        assert_eq!(h.refined.route, Route::WakeCommand("turn out the".into()));
        assert_eq!(h.refined.text, main);
        assert_eq!(h.refined.note, None);
        assert_eq!(m.calls(), 1);
        assert_eq!(note_fields(h.refined.note), "");
        // and for each other route
        for (text, window) in [
            ("Don't the", follow_window()),
            ("stop the song", Window::closed()),
            ("nothing here", Window::closed()),
            ("Iris.", Window::closed()),
        ] {
            let (h, _, _) = run(text, None, window, None);
            assert_eq!(h.refined.route, h.decision.route, "{text}");
            assert_eq!(h.refined.text, text);
            assert_eq!(h.refined.note, None);
        }
    }

    #[test]
    fn the_keyword_gate_still_decides_on_the_main_transcript() {
        // enforce: a weak wake without a spotter hit is not a wake, so it is routed as speech
        // without one (here: ignored) and the command recogniser never runs
        let (m, c) = (
            Fake::says("Alice turn on the lamp"),
            Fake::says("Iris, turn on the lamp"),
        );
        let (window, limits) = (Window::closed(), limits());
        let ctx = Ctx {
            audio_s: 0.5,
            started_at: 10.0,
            window: &window,
            open: None,
            limits: &limits,
            gate: KwsGate {
                mode: KwsMode::Enforce,
                hit: false,
            },
        };
        let a = asr(&c);
        let h = hear(&&m, Some(&a), &clip(), &ctx);
        assert!(h.decision.dropped);
        assert_eq!(h.refined.route, Route::Ignored);
        assert_eq!(c.calls(), 0);
    }

    #[test]
    fn a_note_prints_the_recogniser_and_the_decode_time() {
        let used = CmdNote {
            secs: 0.314,
            used: true,
        };
        assert_eq!(used.log_fields(), " asr=cmd cmd_decode_s=0.31");
        let kept = CmdNote {
            secs: 0.5,
            used: false,
        };
        assert_eq!(kept.log_fields(), " asr=main cmd_decode_s=0.50");
        assert_eq!(note_fields(None), "");
        assert_eq!(note_fields(Some(used)), " asr=cmd cmd_decode_s=0.31");
    }

    #[test]
    fn a_partial_is_decoded_by_the_recogniser_its_user_needs() {
        let plan = |barge, early, conv, cmd| partial_plan(barge, early, conv, cmd);
        let (main, cmd) = (
            PartialPlan {
                main: true,
                cmd: false,
            },
            PartialPlan {
                main: false,
                cmd: true,
            },
        );
        let none = PartialPlan {
            main: false,
            cmd: false,
        };
        // the early close in a conversation: the command recogniser, when there is one
        assert_eq!(plan(false, true, true, true), cmd);
        assert_eq!(plan(false, true, true, false), main);
        // outside a conversation the partial looks for a wake phrase: the main recogniser
        assert_eq!(plan(false, true, false, true), main);
        // barge-in always needs the main one; with an early close in a conversation both run
        assert_eq!(plan(true, false, true, true), main);
        assert_eq!(
            plan(true, true, true, true),
            PartialPlan {
                main: true,
                cmd: true
            }
        );
        assert_eq!(plan(true, true, false, true), main);
        // nothing wants a partial
        assert_eq!(plan(false, false, true, true), none);
        assert_eq!(plan(false, false, false, false), none);
    }

    #[test]
    fn the_plan_is_off_without_a_directory() {
        let any = |_: &str| true;
        assert_eq!(plan(None, None, any), Ok(Plan::Unset));
        assert_eq!(plan(Some(""), None, any), Ok(Plan::Unset));
        assert_eq!(plan(Some("  "), Some("x"), any), Ok(Plan::Unset));
        // the pad is not read when the directory is unset, so a stray value cannot stop start
        assert_eq!(plan(None, Some("junk"), any), Ok(Plan::Unset));
        assert_eq!(Plan::Unset.log_line(), None);
    }

    #[test]
    fn the_plan_reads_the_directory_and_the_pad() {
        let any = |_: &str| true;
        let on = plan(Some("/m/unified"), None, any).unwrap();
        assert_eq!(
            on,
            Plan::On {
                dir: "/m/unified".into(),
                pad_s: 0.5
            }
        );
        assert_eq!(
            on.log_line().as_deref(),
            Some("COMMAND_ASR on dir=/m/unified pad_s=0.50")
        );
        let Plan::On { pad_s, .. } = plan(Some("/m/u"), Some("0.25"), any).unwrap() else {
            panic!("on");
        };
        assert_eq!(pad_s, 0.25);
        let Plan::On { pad_s, .. } = plan(Some("/m/u"), Some("0"), any).unwrap() else {
            panic!("on");
        };
        assert_eq!(pad_s, 0.0, "0 turns the padding off");
    }

    #[test]
    fn a_bad_pad_stops_the_start_naming_the_variable() {
        for bad in ["-1", "abc", "inf", ""] {
            let err = plan(Some("/m/u"), Some(bad), |_| true).unwrap_err();
            assert!(err.contains("COMMAND_PAD_S"), "{bad:?}: {err}");
        }
    }

    #[test]
    fn a_directory_without_the_model_files_is_off_with_the_reason() {
        for missing in MODEL_FILES {
            let have = |p: &str| !p.ends_with(missing);
            let Ok(Plan::Off(why)) = plan(Some("/m/u"), None, have) else {
                panic!("{missing}: off");
            };
            assert!(why.contains(missing) && why.contains("/m/u"), "{why}");
            let line = Plan::Off(why).log_line().unwrap();
            assert!(line.starts_with("COMMAND_ASR off ("), "{line}");
            assert!(line.ends_with("main recogniser only"), "{line}");
        }
    }
}
