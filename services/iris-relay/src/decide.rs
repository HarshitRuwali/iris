//! What the relay would decide for one session, step by step, without acting on any of it.
//!
//! The steps are those of `take_job` and `on_session` in the Python relay, in its order. Each
//! is named here with the function it mirrors; a step that needs something the shadow cannot see
//! stops the decision there and says so in the line.
//!
//! | # | Python | Decision here | Not visible to the shadow |
//! |---|---|---|---|
//! | 1 | `take_job`: a file that does not parse | `unreadable:<why>` | |
//! | 2 | `take_job`: `{"announce": ...}` | `announce` (or why it is dropped) | |
//! | 3 | `handle_test` (`"test": true`), before everything below | `test:` before the route | |
//! | 4 | `VoiceprintGate.reason` / `rejects` for `wake` and `follow`, and `rejects_no_wake` for a `heard` or `armed` session that would run a playlist request | `gate=<reason>`, never a score | the score, so whether the session is then dropped; a hold the gate sets for a dropped request; the `after-drop` state a drop leaves for the follow-ups after it |
//! | 5 | `FollowChain.heard` | `chain=<n>` | when a reply to a follow session was spoken (`FollowChain.answered`, which is what counts); a wake or a local command starts it again here as there, so the value compared is what sessions alone leave of it |
//! | 6 | `route_session`: call mode, only "call's over" passes | `dropped:call` | the `.call` file at that moment (its change time stands in) |
//! | 7 | `new_input`: filler only | `skipped:filler` | |
//! | 8 | `resolve_local`: the focus, the listener's intent, a compound request, the matcher | `local` or `compound` | whether music plays (both answers are given) |
//! | 9 | `handle_no_wake`: a `heard` or `armed` session | `local`, else `dropped:no-command` | whether an open question takes an `armed` answer |
//! | 10 | `ask_again`: a garbled follow-up while a subject is in focus | `ask` | |
//! | 11 | `start_run`: the fast tier takes the request when it is on | `fast` or `gateway` | what the model replies, and whether the tier is off after a failure |
//!
//! After a session the model is updated as the relay would: the focus after a local command or a
//! Hermes request, call mode after "I'm on a call" and "call's over", the follow chain (a wake
//! or a local command starts it again, a follow session adds nothing), the busy room.

use crate::line::{one_word, ShadowLine};
use crate::model::{Model, World};
use crate::phrases::{
    classify_yes_no, filler_words, has_compound_word, is_filler_only, skip_slip, split_compound,
    word_count, Answer,
};
use crate::settings::Settings;
use iris_intents::matcher::FREE_TEXT;
use iris_intents::{
    has_media_word, listener_intent, normalize, repeatable_subject, short_unmatched, subject_of,
    Intent, Matcher, Origin, Subject, HEARD_IN_CONTEXT, MUSIC_CONTEXT_INTENTS,
};
use iris_spool::{Kept, NameAt, ParseError, Session};
use serde_json::{Map, Value};

/// The most words an `armed` session may have to answer a question (`ANSWER_MAX_WORDS`).
const ANSWER_MAX_WORDS: usize = 6;

/// The phrase an alias-free "skip" is run as (`SKIP_PHRASE`).
const SKIP_PHRASE: &str = "skip the song";

/// One file of `voice-notes/` as the shadow found it.
pub struct Observation {
    /// The milliseconds in its name.
    pub ms: u64,
    /// Unix seconds at which the relay took the file (its change time).
    pub taken_at: f64,
    /// A `<ms>.json.bad`: the relay could not read it and moved it aside.
    pub bad: bool,
    /// What the file holds, or why the relay cannot read it.
    pub kept: Result<Kept, ParseError>,
}

/// The voiceprint gate's reason to judge a session.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Gate {
    /// Not judged.
    None,
    /// The gate is switched off (`IRIS_VOICEPRINT_SOCKET=off`).
    Off,
    /// The room is busy.
    Busy,
    /// A sound-alike wake.
    Weak,
    /// Her name stands first.
    NameFirst,
    /// Her name stands last.
    NameLast,
    /// No wake phrase, and the session would run a playlist request (`HEARD_IN_CONTEXT`): it
    /// must be his voice (`VoiceprintGate.rejects_no_wake`).
    NoWake,
}

impl Gate {
    /// The word in the line.
    pub fn as_str(self) -> &'static str {
        match self {
            Gate::None => "none",
            Gate::Off => "off",
            Gate::Busy => "busy",
            Gate::Weak => "weak",
            Gate::NameFirst => "name-first",
            Gate::NameLast => "name-last",
            Gate::NoWake => "no-wake",
        }
    }
}

/// Where a session goes.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Route {
    /// One local command.
    Local,
    /// Several local commands in one request.
    Compound,
    /// A garbled follow-up gets one short question.
    Ask,
    /// The fast tier takes it.
    Fast,
    /// Straight to Hermes.
    Gateway,
    /// Dropped in call mode.
    DroppedCall,
    /// A `heard` or `armed` session that is no command.
    DroppedNoCommand,
    /// Only filler: skipped.
    SkippedFiller,
}

impl Route {
    /// Every route, for the documentation check.
    pub const ALL: [Route; 8] = [
        Route::Local,
        Route::Compound,
        Route::Ask,
        Route::Fast,
        Route::Gateway,
        Route::DroppedCall,
        Route::DroppedNoCommand,
        Route::SkippedFiller,
    ];

    /// The word in the line.
    pub fn as_str(self) -> &'static str {
        match self {
            Route::Local => "local",
            Route::Compound => "compound",
            Route::Ask => "ask",
            Route::Fast => "fast",
            Route::Gateway => "gateway",
            Route::DroppedCall => "dropped:call",
            Route::DroppedNoCommand => "dropped:no-command",
            Route::SkippedFiller => "skipped:filler",
        }
    }
}

/// What the listener's own intent came to.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Listener {
    /// The session carries none.
    None,
    /// A valid one, by name.
    Valid(&'static str),
    /// The relay ignores it, for this reason.
    Ignored(&'static str),
    /// It carries one that was not looked at: the focus decided first.
    Skipped,
}

/// Where a local command came from, in the relay's order of asking.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Source {
    Context,
    Listener,
    Compound,
    Matched,
}

/// What a session means as a local command (`LocalCommand`).
#[derive(Clone, Debug)]
enum Local {
    One(Intent),
    Several(Vec<Intent>),
}

impl Local {
    fn intents(&self) -> Vec<Intent> {
        match self {
            Local::One(i) => vec![i.clone()],
            Local::Several(all) => all.clone(),
        }
    }
}

/// The result of one reading of a session, for one answer to "does music play".
#[derive(Clone, Debug)]
struct Outcome {
    route: Route,
    intents: Vec<Intent>,
    /// The session means a local command, whatever becomes of it later (the gate asks this).
    is_local: bool,
    listener: Listener,
    agree: Option<bool>,
}

/// What the focus and the lamp say about the session, taken once.
struct Context {
    /// The subject word and when it began, while in force.
    focus: Option<(String, f64)>,
    last_step: Option<String>,
    lamp_party: bool,
    /// A wake or follow session ran a music command lately (`Focus.music_recent`).
    music_recent: bool,
}

/// The decision engine: settings and the phrase matcher.
pub struct Engine {
    settings: Settings,
    matcher: Matcher,
}

/// Whether the origin carries a wake phrase (`WAKE_ORIGINS`).
fn wake_origin(origin: Origin) -> bool {
    matches!(origin, Origin::Wake | Origin::Follow)
}

/// The arguments of `intent` as an object: a group that took no part is left out, and a free-text
/// value shows only its length in characters.
fn args_json(intent: &Intent) -> Value {
    let mut shown = Map::new();
    for (key, value) in &intent.args {
        let Some(value) = value else { continue };
        if FREE_TEXT.contains(key) {
            shown.insert((*key).to_string(), Value::from(value.chars().count()));
        } else {
            shown.insert((*key).to_string(), Value::from(value.clone()));
        }
    }
    Value::Object(shown)
}

/// JSON with no space in it: a space inside a string is written as its escape, so a line splits on
/// spaces.
fn compact(value: &Value) -> String {
    value.to_string().replace(' ', "\\u0020")
}

impl Engine {
    /// An engine for `settings` and `matcher`.
    pub fn new(settings: Settings, matcher: Matcher) -> Engine {
        Engine { settings, matcher }
    }

    /// The settings.
    pub fn settings(&self) -> &Settings {
        &self.settings
    }

    /// The relay's `matched_intent` and `slip_intent`: what its own matcher finds, and failing
    /// that the skip a recogniser bent while music plays.
    fn matched(&self, text: &str, origin: Origin, playing: bool, recent: bool) -> Option<Intent> {
        let found = if wake_origin(origin) {
            self.matcher.matches(text, origin, playing)
        } else {
            // the music context (`music_in_context`): a music command lately, or music playing
            self.matcher.heard_command(text, playing, recent || playing)
        };
        found.or_else(|| self.slip(text, origin, playing))
    }

    fn slip(&self, text: &str, origin: Origin, playing: bool) -> Option<Intent> {
        if has_compound_word(text) {
            return None;
        }
        let said_media = has_media_word(&normalize(text));
        if !wake_origin(origin) && !said_media {
            return None;
        }
        if skip_slip(text) && playing {
            return self.matcher.matches(SKIP_PHRASE, Origin::Wake, false);
        }
        None
    }

    /// The relay's `compound_intents`: two or three commands said as one request, each a command
    /// on its own.
    fn compound(
        &self,
        text: &str,
        origin: Origin,
        playing: bool,
        recent: bool,
    ) -> Option<Vec<Intent>> {
        if !wake_origin(origin) {
            return None;
        }
        let parts = split_compound(text);
        let found: Vec<Option<Intent>> = parts
            .iter()
            .map(|part| self.matched(part, origin, playing, recent))
            .collect();
        if found.is_empty() || found.iter().any(Option::is_none) {
            return None;
        }
        Some(found.into_iter().flatten().collect())
    }

    /// The relay's `resolve_local`: the focus, then the listener's intent, then a compound
    /// request, then the matcher.
    fn resolve(
        &self,
        session: &Session,
        ctx: &Context,
        playing: bool,
    ) -> (Option<(Source, Local)>, Listener) {
        let origin = session.origin;
        let text = session.text.as_str();
        let listened = session
            .intent
            .as_ref()
            .map(|raw| listener_intent(raw, text, origin, ctx.music_recent || playing));
        if wake_origin(origin) {
            let subject = ctx
                .focus
                .as_ref()
                .and_then(|(word, _)| Subject::parse(word));
            let context = subject.and_then(|subject| {
                self.matcher.context_match(
                    text,
                    origin,
                    subject,
                    ctx.lamp_party,
                    ctx.last_step.as_deref(),
                )
            });
            if let Some(intent) = context {
                let listener = if listened.is_some() {
                    Listener::Skipped
                } else {
                    Listener::None
                };
                return (Some((Source::Context, Local::One(intent))), listener);
            }
        }
        let (listener, valid) = match listened {
            None => (Listener::None, None),
            Some(Ok(intent)) => (Listener::Valid(intent.name), Some(intent)),
            Some(Err(why)) => (Listener::Ignored(why), None),
        };
        if let Some(intent) = valid {
            return (Some((Source::Listener, Local::One(intent))), listener);
        }
        if let Some(parts) = self.compound(text, origin, playing, ctx.music_recent) {
            return (Some((Source::Compound, Local::Several(parts))), listener);
        }
        let found = self
            .matched(text, origin, playing, ctx.music_recent)
            .map(|intent| (Source::Matched, Local::One(intent)));
        (found, listener)
    }

    /// Whether the relay finds "call's over" in the session (`is_call_end`): the listener's intent
    /// when it is valid, else the matcher.
    fn is_call_end(&self, session: &Session) -> bool {
        if !wake_origin(session.origin) {
            return false;
        }
        let text = session.text.as_str();
        let listened = session
            .intent
            .as_ref()
            .and_then(|raw| listener_intent(raw, text, session.origin, false).ok());
        let intent = listened.or_else(|| self.matcher.matches(text, session.origin, false));
        intent.is_some_and(|i| i.name == "call_end")
    }

    /// Whether the relay's own matcher finds the listener's intent, for a session that runs it
    /// (the drift note of `note_drift`); `None` for any other.
    fn listener_agrees(
        &self,
        session: &Session,
        ctx: &Context,
        local: &Option<(Source, Local)>,
        playing: bool,
    ) -> Option<bool> {
        let Some((Source::Listener, Local::One(intent))) = local else {
            return None;
        };
        let found = self.matched(&session.text, session.origin, playing, ctx.music_recent);
        Some(found.is_some_and(|f| f.name == intent.name))
    }

    /// Where a wake or follow session goes when call mode does not drop it: skipped as filler, run
    /// as a command, asked about, or handed to the fast tier or Hermes.
    fn wake_route(&self, session: &Session, ctx: &Context, local_route: Option<Route>) -> Route {
        if is_filler_only(&filler_words(&session.text)) {
            return Route::SkippedFiller;
        }
        if let Some(route) = local_route {
            return route;
        }
        if self.asks_again(session, ctx) {
            return Route::Ask;
        }
        if self.settings.fast_on {
            Route::Fast
        } else {
            Route::Gateway
        }
    }

    /// Where the session goes (`handle_test`, `route_session`, `new_input`, `handle_no_wake`).
    fn route_of(
        &self,
        session: &Session,
        ctx: &Context,
        call_on: bool,
        local_route: Option<Route>,
    ) -> Route {
        if session.test {
            // a local command only logs, a session with no wake phrase would be dropped, anything
            // else is a silent run through Hermes (never the fast tier)
            let otherwise = if wake_origin(session.origin) {
                Route::Gateway
            } else {
                Route::DroppedNoCommand
            };
            return local_route.unwrap_or(otherwise);
        }
        if call_on && !self.is_call_end(session) {
            return Route::DroppedCall;
        }
        if wake_origin(session.origin) {
            return self.wake_route(session, ctx, local_route);
        }
        local_route.unwrap_or(Route::DroppedNoCommand)
    }

    /// The route and local commands of the session for one answer to "does music play".
    fn outcome(&self, session: &Session, ctx: &Context, call_on: bool, playing: bool) -> Outcome {
        let (local, listener) = self.resolve(session, ctx, playing);
        let local_route = match &local {
            Some((_, Local::Several(_))) => Some(Route::Compound),
            Some(_) => Some(Route::Local),
            None => None,
        };
        let route = self.route_of(session, ctx, call_on, local_route);
        let runs = matches!(route, Route::Local | Route::Compound);
        let intents = match &local {
            Some((_, found)) if runs => found.intents(),
            _ => Vec::new(),
        };
        // the drift note is made after a local command was dispatched (`try_local`), so only a
        // session that ran the listener's intent has one
        let agree = self
            .listener_agrees(session, ctx, &local, playing)
            .filter(|_| route == Route::Local);
        Outcome {
            route,
            intents,
            is_local: local.is_some(),
            listener,
            agree,
        }
    }

    /// The relay's `focus_prompt`: a garbled follow-up while the lamp, the music or a timer is the
    /// focus gets one short question.
    fn asks_again(&self, session: &Session, ctx: &Context) -> bool {
        ctx.focus
            .as_ref()
            .and_then(|(word, _)| Subject::parse(word))
            .is_some_and(|subject| short_unmatched(&session.text, subject).is_some())
    }

    /// The relay's `spoken_answer`: a yes or no in what was said, unless it is a media command.
    fn answer(&self, session: &Session) -> Option<Answer> {
        if self
            .matcher
            .heard_command(&session.text, false, false)
            .is_some()
        {
            return None;
        }
        classify_yes_no(&session.text)
    }

    /// The gate's reason for the session (`VoiceprintGate.rejects` and `reason`), with its hold on
    /// the room. `is_local` says whether the session is a local command, which exempts a name
    /// that stands first.
    fn gate(&self, model: &mut Model, session: &Session, t: f64, is_local: bool) -> Gate {
        let settings = &self.settings;
        if session.origin == Origin::Wake && session.busy >= settings.voiceprint_busy {
            model.busy_until = t + settings.voiceprint_hold_s as f64;
        }
        let reason = if t < model.busy_until {
            Gate::Busy
        } else if session.origin != Origin::Wake {
            Gate::None
        } else if session.weak {
            Gate::Weak
        } else {
            match session.name_at {
                Some(NameAt::First) if settings.voiceprint_name && !is_local => Gate::NameFirst,
                Some(NameAt::Last) if settings.voiceprint_name => Gate::NameLast,
                _ => Gate::None,
            }
        };
        if reason != Gate::None && settings.voiceprint_off {
            Gate::Off
        } else {
            reason
        }
    }

    /// The model after the session ran as `outcome` says (`Local.run`, `focus_after`, `CallMode`,
    /// `launch_run`).
    fn advance(&self, model: &mut Model, session: &Session, outcome: &Outcome, t: f64) {
        match outcome.route {
            Route::Local | Route::Compound => {
                model.chain = 0;
                for intent in &outcome.intents {
                    if let Some(subject) = subject_of(intent) {
                        let step = repeatable_subject(intent.name).map(|_| intent.name);
                        model.note_focus(subject.as_str(), step, t);
                    }
                    // a wake or follow session's music command opens the music context
                    if wake_origin(session.origin) && MUSIC_CONTEXT_INTENTS.contains(&intent.name) {
                        model.note_music(t);
                    }
                    match intent.name {
                        "call_start" => {
                            let minutes = intent
                                .call_minutes()
                                .unwrap_or(self.settings.call_default_min);
                            model.call_until = Some((t + minutes as f64 * 60.0).round());
                        }
                        "call_end" => {
                            model.call_until = None;
                            model.call_ended_at = Some(t);
                        }
                        _ => {}
                    }
                }
            }
            Route::Gateway => model.note_focus("hermes", None, t),
            // the fast tier's decision decides whether Hermes is asked; the focus is left as it was
            Route::Fast
            | Route::Ask
            | Route::DroppedCall
            | Route::DroppedNoCommand
            | Route::SkippedFiller => {}
        }
    }

    /// What the relay would decide for `obs`, as the line to print. The model moves on as the
    /// relay's own state would.
    pub fn decide(&self, model: &mut Model, obs: &Observation, world: &World) -> ShadowLine {
        let taken = if obs.taken_at.is_finite() && obs.taken_at > 0.0 {
            obs.taken_at as u64
        } else {
            0
        };
        if obs.bad {
            let why = match &obs.kept {
                Err(e) => e.reason(),
                Ok(_) => "relay-quarantined",
            };
            return ShadowLine::bare(obs.ms, taken, &format!("unreadable:{why}"));
        }
        match &obs.kept {
            Err(e) => ShadowLine::bare(obs.ms, taken, &format!("unreadable:{}", e.reason())),
            Ok(Kept::Announce(a)) => {
                let route = if a.test {
                    "announce:test".to_string()
                } else {
                    match a.problem() {
                        Some(p) => format!("announce:dropped:{}", one_word(p.reason())),
                        None => "announce".to_string(),
                    }
                };
                let mut line = ShadowLine::bare(obs.ms, taken, &route);
                line.text_len = a.chars() as u64;
                line
            }
            Ok(Kept::Session(session)) => self.session(model, obs, world, session, taken),
        }
    }

    /// What the focus and the lamp say about a session taken at `t`.
    fn context(&self, model: &Model, world: &World, t: f64) -> Context {
        let focus = model.focus_active(t, world, self.settings.context_s);
        let last_step = focus.as_ref().and_then(|(subject, at)| {
            model.last_step(subject, *at, |step| {
                repeatable_subject(step).map(Subject::as_str)
            })
        });
        Context {
            focus,
            last_step,
            lamp_party: world.lamp_party,
            music_recent: model.music_recent(t, self.settings.music_context_s),
        }
    }

    /// The gate's reason for a session of this kind: a test file is never judged, nor a session
    /// without a wake phrase, nor "call's over" while call mode is on.
    fn gate_of(
        &self,
        model: &mut Model,
        session: &Session,
        t: f64,
        call_on: bool,
        is_local: bool,
        runs_playlist: bool,
    ) -> Gate {
        if !session.test && !wake_origin(session.origin) && runs_playlist {
            // `no_wake_needs_voice`: scored in any room, whatever the scorer says is not seen here
            return if self.settings.voiceprint_off {
                Gate::Off
            } else {
                Gate::NoWake
            };
        }
        let exempt =
            session.test || !wake_origin(session.origin) || (call_on && self.is_call_end(session));
        if exempt {
            Gate::None
        } else {
            self.gate(model, session, t, is_local)
        }
    }

    /// The yes or no the session may be, when the relay would take it for an answer: any wake or
    /// follow session, or a short `armed` one.
    fn possible_answer(&self, session: &Session) -> Option<Answer> {
        let short_armed =
            session.origin == Origin::Armed && word_count(&session.text) <= ANSWER_MAX_WORDS;
        if wake_origin(session.origin) || short_armed {
            self.answer(session)
        } else {
            None
        }
    }

    fn session(
        &self,
        model: &mut Model,
        obs: &Observation,
        world: &World,
        session: &Session,
        taken: u64,
    ) -> ShadowLine {
        let t = obs.taken_at;
        let call_on = model.call_on(t, world);
        let ctx = self.context(model, world, t);
        let primary = self.outcome(session, &ctx, call_on, false);
        let playing = self.outcome(session, &ctx, call_on, true);
        // `no_wake_needs_voice`: what the text would be inside a music context, whether or not
        // there is one, so the gate does not depend on whether music plays
        let runs_playlist = !wake_origin(session.origin)
            && self
                .matched(&session.text, session.origin, false, true)
                .is_some_and(|i| HEARD_IN_CONTEXT.contains(&i.name));
        let gate = self.gate_of(model, session, t, call_on, primary.is_local, runs_playlist);
        if !session.test {
            if wake_origin(session.origin) {
                let origin = session.origin;
                model.heard(origin == Origin::Wake);
            }
            self.advance(model, session, &primary, t);
        }
        let facts = Facts {
            ms: obs.ms,
            taken,
            session,
            primary: &primary,
            playing: &playing,
            gate,
            call_on,
            chain: model.chain,
            answer: self.possible_answer(session),
        };
        facts.line()
    }
}

/// What is known of one session once it has been decided, to be written as its line.
struct Facts<'a> {
    ms: u64,
    taken: u64,
    session: &'a Session,
    primary: &'a Outcome,
    playing: &'a Outcome,
    gate: Gate,
    call_on: bool,
    chain: u64,
    answer: Option<Answer>,
}

/// The command names of an outcome joined by `+`, `none` for no command.
fn names_of(outcome: &Outcome) -> String {
    if outcome.intents.is_empty() {
        return "none".to_string();
    }
    let names: Vec<&str> = outcome.intents.iter().map(|i| i.name).collect();
    names.join("+")
}

/// The arguments of the commands as one JSON value without spaces, `-` for none.
fn args_of(outcome: &Outcome) -> String {
    match outcome.intents.as_slice() {
        [] => "-".to_string(),
        [one] => compact(&args_json(one)),
        many => compact(&Value::Array(many.iter().map(args_json).collect())),
    }
}

/// The word of the line for the listener's own intent.
fn listener_text(listener: Listener) -> String {
    match listener {
        Listener::None => "none".to_string(),
        Listener::Valid(name) => name.to_string(),
        Listener::Ignored(why) => format!("ignored:{}", one_word(why)),
        Listener::Skipped => "skipped".to_string(),
    }
}

/// `yes`, `no` or `-` for an optional verdict.
fn verdict_text(verdict: Option<bool>) -> &'static str {
    match verdict {
        Some(true) => "yes",
        Some(false) => "no",
        None => "-",
    }
}

impl Facts<'_> {
    /// What changes while music plays: `same`, or the route and commands it becomes.
    fn if_playing(&self) -> String {
        let same = self.primary.route == self.playing.route
            && names_of(self.primary) == names_of(self.playing);
        if same {
            "same".to_string()
        } else {
            format!("{}:{}", self.playing.route.as_str(), names_of(self.playing))
        }
    }

    /// The route of the line: a test file has `test:` before the kind of route.
    fn route(&self) -> String {
        let route = self.primary.route.as_str();
        if self.session.test {
            format!("test:{}", route.split(':').next().unwrap_or("local"))
        } else {
            route.to_string()
        }
    }

    /// `name`, `weak` or `-` (not a wake session).
    fn wake(&self) -> &'static str {
        match (self.session.origin, self.session.weak) {
            (Origin::Wake, true) => "weak",
            (Origin::Wake, false) => "name",
            _ => "-",
        }
    }

    /// The line.
    fn line(&self) -> ShadowLine {
        let session = self.session;
        ShadowLine {
            session: self.ms,
            taken: self.taken,
            origin: session.origin.as_str().to_string(),
            test: if session.test { "yes" } else { "no" }.to_string(),
            wake: self.wake().to_string(),
            name_at: session.name_at.map_or("none", NameAt::as_str).to_string(),
            busy: session.busy,
            call: if self.call_on { "on" } else { "off" }.to_string(),
            gate: self.gate.as_str().to_string(),
            chain: self.chain,
            route: self.route(),
            intent: names_of(self.primary),
            args: args_of(self.primary),
            if_playing: self.if_playing(),
            listener: listener_text(self.primary.listener),
            agree: verdict_text(self.primary.agree).to_string(),
            answer: self.answer.map_or("none", Answer::as_str).to_string(),
            text_len: session.text.chars().count() as u64,
            words: word_count(&session.text) as u64,
        }
    }
}

#[cfg(test)]
mod tests;
