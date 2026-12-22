//! The fast tier: a small model reads each request first. Its reply starts with a header that
//! says where the request goes: it answers a plain question itself, sends the rest to Hermes
//! (repaired when the recogniser garbled it), drops talk that was not meant for her, and guesses
//! at a garbled command. Whatever goes wrong here, the request is Hermes's.

use std::sync::{Arc, Mutex};
use std::time::Instant;

use iris_intents::Origin;
use serde_json::{json, Value};

use crate::chat::{self, FIRST};
use crate::clock::{lock, log, span, spawn, strftime};
use crate::fault::{Fault, Outcome};
use crate::header::{
    after_stall, ask_refusal, bridge_line, do_refusal, do_words, drop_refusal, guess_words,
    parse_header, Header, Heard, Route, Stall,
};
use crate::prompt;
use crate::records::{Exchange, Repair};
use crate::relay::{messages, Relay, State};
use crate::repair::{
    is_repair_local, label_text_of, merge, only_drops, parse_player, repaired_text, t3_terms,
    Context, Rebuild, VocabCache,
};
use crate::request::{is_wake, Bridge, Req, Spec};
use crate::rx;
use crate::stream::ReplyStream;
use crate::text::{has, squash};
use crate::work::{without_headers, HEADER_FRILLS};

/// After a failure the tier stays off this long (seconds).
const BREAK_S: f64 = 60.0;
const MAX_TOKENS: u64 = 200;
/// One keepalive request gets this long, and the loop never looks more often than this.
const KEEPALIVE_WAIT: std::time::Duration = std::time::Duration::from_secs(10);
const KEEPALIVE_LEAST_S: f64 = 5.0;

/// What the tier remembers.
#[derive(Default)]
pub struct FastTier {
    /// Off until then, and when the model was last asked (unix seconds).
    times: Mutex<(f64, f64)>,
    vocab: VocabCache,
}

/// What a piece of the reply decided.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Take {
    /// Nothing yet.
    Hold,
    /// It is being spoken.
    Speak,
    /// It goes elsewhere: stop reading.
    Elsewhere,
}

/// The reply to one request as it streams in.
struct Answer<'a> {
    relay: &'a Relay,
    req: &'a Req,
    context: Context,
    started: Instant,
    /// The reply so far, while it could still be a header.
    raw: String,
    /// What is spoken.
    text: String,
    route: Option<Route>,
    /// What Hermes is asked, and the bare repair in it.
    ask: Option<String>,
    repair: String,
    guess: String,
    say: String,
    speaking: Option<(String, Arc<ReplyStream>)>,
    /// Seconds until it chose a route or started to speak.
    decided_s: Option<f64>,
}

impl<'a> Answer<'a> {
    fn new(relay: &'a Relay, req: &'a Req) -> Answer<'a> {
        Answer {
            relay,
            req,
            context: Context::default(),
            started: Instant::now(),
            raw: String::new(),
            text: String::new(),
            route: None,
            ask: None,
            repair: String::new(),
            guess: String::new(),
            say: String::new(),
            speaking: None,
            decided_s: None,
        }
    }

    fn decided(&mut self) {
        let now = self.started.elapsed().as_secs_f64();
        self.decided_s.get_or_insert(now);
    }

    fn take(&mut self, delta: &str) -> Take {
        if let Some((_, stream)) = &self.speaking {
            self.text.push_str(delta);
            stream.feed(delta);
            return Take::Speak;
        }
        self.raw.push_str(delta);
        self.settle(false)
    }

    /// Decide from the text so far; `last` once the stream has ended.
    fn settle(&mut self, last: bool) -> Take {
        let head = self.raw.trim_start().to_string();
        let marked = head.trim_start_matches(|c| HEADER_FRILLS.contains(c));
        if "=>".starts_with(marked) || marked.starts_with("=>") {
            return self.read_header(&head, last);
        }
        const ESCALATE: &str = "ESCALATE";
        let probe = head.to_uppercase();
        if probe.starts_with(ESCALATE) {
            self.decided();
            log("fast: escalated");
            return Take::Elsewhere;
        }
        if ESCALATE.starts_with(&probe) {
            return Take::Hold;
        }
        let body = self.raw.clone();
        self.answer(&body, last, false)
    }

    fn read_header(&mut self, head: &str, last: bool) -> Take {
        let (line, rest) = match head.split_once('\n') {
            Some(parts) => parts,
            None if last => (head, ""),
            None => return Take::Hold,
        };
        let header = parse_header(line);
        if header.route != Route::Answer {
            return self.decide(&header);
        }
        let body = if header.request.is_empty() {
            rest.to_string()
        } else {
            format!("{}\n{rest}", header.request)
        };
        if without_headers(&body).is_empty() {
            return Take::Hold;
        }
        self.answer(&body, last, true)
    }

    /// Speak the answer once its first sentence is in, never a stall: the tier cannot act.
    fn answer(&mut self, body: &str, last: bool, routed: bool) -> Take {
        let body = match after_stall(&without_headers(body), last) {
            Stall::Wait => return Take::Hold,
            Stall::Only => {
                log("fast: stall dropped");
                return self.decide(&Header {
                    route: Route::Hermes,
                    request: String::new(),
                    say: String::new(),
                });
            }
            Stall::Rest(rest) => rest,
            Stall::None => body.to_string(),
        };
        if routed {
            log("fast: route answer");
        }
        self.decided();
        let spec = self.relay.stop_held(self.req).then_some(Spec::Stopped);
        let timed = Req {
            fast_s: self.decided_s,
            spec,
            route: "fast",
            ..self.req.clone()
        };
        self.speaking = self.relay.register_fast(&timed);
        if let Some((_, stream)) = &self.speaking {
            stream.feed(&body);
        }
        self.text = body;
        Take::Speak
    }

    /// The reply sends the request elsewhere: note where and what Hermes is asked. The log never
    /// holds his words.
    fn decide(&mut self, header: &Header) -> Take {
        self.decided();
        let heard = self.relay.heard(self.req);
        let (route, request) = (header.route, header.request.as_str());
        let refusal = match route {
            Route::Drop => drop_refusal(heard).map(str::to_string),
            Route::Do => {
                self.guess = do_words(request);
                let empty = || self.guess.is_empty().then(|| "no request".to_string());
                do_refusal(heard).or_else(empty)
            }
            Route::Ask => {
                self.guess = guess_words(request);
                let matcher = &self.relay.shared.matcher;
                let no_guess = || self.guess.is_empty().then(|| "no guess".to_string());
                let unusual = || {
                    let usual = matcher.reference_intent(&self.guess).is_some();
                    (!usual).then(|| "not a usual command".to_string())
                };
                ask_refusal(heard).or_else(no_guess).or_else(unusual)
            }
            Route::Unknown => Some(String::new()),
            Route::Answer | Route::Lookup | Route::Hermes => None,
        };
        let name = route.as_str();
        match refusal {
            Some(_) if route == Route::Unknown => {
                log("fast: route hermes (header not understood)");
                self.route = Some(Route::Hermes);
            }
            Some(why) => {
                log(&format!("fast: {name} refused ({why})"));
                self.route = Some(Route::Hermes);
            }
            None => {
                self.route = Some(route);
                if matches!(route, Route::Lookup | Route::Hermes) {
                    self.repair_with(request, &header.say);
                }
                let repaired = if self.ask.is_some() {
                    " (repaired)"
                } else {
                    ""
                };
                log(&match route {
                    Route::Drop => "fast: dropped".to_string(),
                    _ => format!("fast: route {name}{repaired}"),
                });
            }
        }
        Take::Elsewhere
    }

    fn repair_with(&mut self, request: &str, say: &str) {
        let matcher = &self.relay.shared.matcher;
        let context = self.relay.shared.config.fast.repair_context;
        let context = context.then_some(&self.context);
        self.ask = repaired_text(matcher, &self.req.text, request, self.req.origin, context);
        if self.ask.is_some() {
            self.repair = squash(request);
        }
        if say.is_empty() || !self.relay.shared.config.talk.bridge {
            return;
        }
        self.say = bridge_line(say, &self.req.text, request);
        log(if self.say.is_empty() {
            "fast: bridge line refused"
        } else {
            "fast: bridge line kept"
        });
    }

    /// The stream ended: hand the reply over. False when nothing was said.
    fn close(&mut self) -> bool {
        if self.speaking.is_none() && !squash(&self.raw).is_empty() {
            self.settle(true);
        }
        let Some((id, stream)) = &self.speaking else {
            if self.route.is_none() {
                log("fast: no answer");
            }
            return false;
        };
        let reply = without_headers(&self.text);
        log(&format!("fast: answered ({} chars)", reply.chars().count()));
        let session = format!("iris-voice-{id}");
        self.relay
            .finish_run(id, &session, &reply, stream.seq(), stream, false);
        true
    }
}

impl Relay {
    /// What the refusals look at of `req`.
    fn heard<'r>(&self, req: &'r Req) -> Heard<'r> {
        Heard {
            text: &req.text,
            origin: req.origin,
            named: req.name_at.is_some(),
            bare: req.bare,
            weak_busy: req.weak_busy(self.shared.config.talk.busy_wake_min),
        }
    }

    pub fn fast_available(&self) -> bool {
        !self.shared.config.fast.url.is_empty() && self.shared.now() >= lock(&self.fast.times).0
    }

    /// Whether the fast tier takes `req`: it then answers in a thread, with a Hermes run held
    /// beside it.
    pub fn fast_takes(&self, st: &mut State, req: &Req) -> bool {
        if !self.fast_available() {
            return false;
        }
        let now = self.shared.now();
        lock(&self.fast.times).1 = now;
        let recent = st.recent(now, true);
        let req = self.hold_run(st, req.clone());
        self.aside("fast", move |relay| {
            let answered = crate::clock::guarded("fast tier", || relay.fast_answer(&req, &recent));
            if answered.is_none() {
                relay.stop_held(&req);
                relay.hand_to_hermes(req, None, None); // a bug here must not cost the request
            }
        });
        true
    }

    /// Answer the request or hand it on. The held run is settled whatever happens.
    fn fast_answer(&self, req: &Req, recent: &[Exchange]) {
        let mut answer = Answer::new(self, req);
        let handled = match self.fast_stream(&mut answer, recent) {
            Ok(handled) => handled,
            Err(e) => self.fast_failed(&mut answer, &e),
        };
        if !handled {
            self.hand_over(req.clone(), &answer);
        }
        self.stop_held(req); // nothing left to stop once it was adopted
    }

    fn fast_stream(&self, answer: &mut Answer<'_>, recent: &[Exchange]) -> Outcome<bool> {
        let body = self.fast_body(answer, recent);
        let mut reply = chat::ask(&self.shared.config.fast, &body, FIRST)?;
        while let Some(delta) = reply.next_text()? {
            if answer.req.cancelled() {
                log("fast: request cancelled");
                self.forget_runs(answer.req);
                return Ok(true);
            }
            if answer.take(&delta) == Take::Elsewhere {
                return Ok(false);
            }
        }
        Ok(answer.close())
    }

    /// The stream broke: a reply already being spoken ends with what came; before that the tier
    /// switches itself off for a while.
    fn fast_failed(&self, answer: &mut Answer<'_>, e: &Fault) -> bool {
        if answer.speaking.is_some() {
            log(&format!("fast: stream broke, reply cut: {}", e.kind));
            return answer.close();
        }
        // the model's server may be busy with the held run
        let behind = answer.req.held.as_ref().is_some_and(|h| h.is_live());
        if behind && e.is_timeout() {
            log("fast: timed out behind the held run, not tripped");
            return false;
        }
        self.trip_fast(e);
        false
    }

    /// Switch the tier off for a while.
    pub fn trip_fast(&self, e: &Fault) {
        log(&format!("fast: off for {BREAK_S:.0} s: {e}"));
        lock(&self.fast.times).0 = self.shared.now() + BREAK_S;
    }

    // ---- the request ----

    /// The body for the model. Everything that changes from request to request is in the last
    /// message, so the model server's cache of the prompt and the history holds.
    fn fast_body(&self, answer: &mut Answer<'_>, recent: &[Exchange]) -> Value {
        let config = &self.shared.config;
        let fast = &config.fast;
        if fast.routed && fast.repair_context {
            let turns: Vec<(String, String)> = recent
                .iter()
                .map(|e| (e.said.clone(), e.reply.clone()))
                .collect();
            answer.context = Context::new(self.vocabulary(), &turns);
        }
        let mut notes = self.fast_notes(answer.req);
        notes.push(answer.context.block());
        self.fast_model_body(&answer.req.text, recent, notes, config.talk.bridge)
    }

    /// The body for a request that has only its words, as one from the phone: no notes on the
    /// session, no reference block, and no bridge line, since nothing is spoken here.
    pub fn plain_fast_body(&self, text: &str, recent: &[Exchange]) -> Value {
        lock(&self.fast.times).1 = self.shared.now();
        self.fast_model_body(text, recent, Vec::new(), false)
    }

    fn fast_model_body(
        &self,
        text: &str,
        recent: &[Exchange],
        notes: Vec<String>,
        bridge: bool,
    ) -> Value {
        let fast = &self.shared.config.fast;
        let mut parts = vec![format!("[{}]", self.fast_state(text))];
        parts.extend(notes.into_iter().filter(|n| !n.is_empty()));
        parts.push(text.to_string());
        let words = parts.join("\n\n");
        let system = prompt::fast(fast.routed, bridge);
        let mut turns = vec![json!({"role": "system", "content": system})];
        if let Value::Array(past) = messages(recent) {
            turns.extend(past);
        }
        turns.push(json!({"role": "user", "content": words}));
        json!({
            "model": fast.model,
            "stream": true,
            "max_tokens": MAX_TOKENS,
            "reasoning_effort": "none",
            "messages": turns,
        })
    }

    /// The time and the state of things, the first line of the last message.
    fn fast_state(&self, text: &str) -> String {
        let fast = &self.shared.config.fast;
        let weather = rx!(concat!(
            r"(?i)\b(?:weather|rain\w*|temperature|forecast|umbrella|sunny|cloud\w*|wind\w*",
            r"|humid\w*|snow\w*|hot|cold|warm|degrees)\b"
        ));
        let weather = if has(weather, text) {
            crate::weather::at(fast.latlon)
        } else {
            String::new()
        };
        let weather = match (weather.as_str(), fast.routed) {
            ("", true) => {
                "No weather report is available: a weather question is => hermes.".to_string()
            }
            ("", false) => {
                "No weather report is available: a weather question is ESCALATE.".to_string()
            }
            (report, _) => {
                let place = fast.place.as_deref().unwrap_or("his place");
                format!("Weather report for {place}: {report}.")
            }
        };
        let now = strftime("%A %d %B %Y, %H:%M %Z", self.shared.now());
        let state = [
            format!("Now: {now}."),
            weather,
            self.music_line(),
            self.focus.lamp_sentence(),
            self.timers.sentence(),
        ];
        let state: Vec<String> = state.into_iter().filter(|s| !s.is_empty()).collect();
        state.join(" ")
    }

    /// The notes on the session `req` came from.
    fn fast_notes(&self, req: &Req) -> Vec<String> {
        let mut parts = Vec::new();
        let heard = self.heard(req);
        if heard.weak_busy {
            parts.push(format!("[{}]", prompt::weak_note()));
        }
        if ask_refusal(heard).is_none() {
            parts.push(format!("[{}]", prompt::addressed_note()));
        } else if req.origin == Origin::Follow {
            parts.push(format!("[{}]", prompt::follow_note()));
        }
        parts
    }

    /// His own terms as cached; a stale cache is rebuilt aside.
    fn vocabulary(&self) -> Vec<String> {
        match self.fast.vocab.due(self.shared.mono()) {
            Rebuild::Nothing => return self.fast.vocab.terms(),
            Rebuild::First => {
                let quick = self.gather_terms(false);
                self.fast.vocab.store(quick, false);
            }
            Rebuild::Aside => {}
        }
        self.aside("vocabulary", |relay| {
            let terms = relay.gather_terms(true);
            relay.fast.vocab.store(terms, true);
        });
        self.fast.vocab.terms()
    }

    /// Every source of his terms; `player` asks the player too, which takes a moment.
    fn gather_terms(&self, player: bool) -> Vec<String> {
        let config = &self.shared.config;
        let learned = self.shared.matcher.learned().entries();
        let place = config.fast.place.iter().map(|p| p.trim().to_string());
        let modes = iris_intents::PARTY_MODES
            .iter()
            .map(|m| format!("{m} mode"));
        let looks = iris_intents::LOOKS.iter().map(|l| l.to_string());
        let mut music = Vec::new();
        if player && config.fast.repair_music {
            for args in [&["now"][..], &["queue", "8"]] {
                let shown = self.soloist(crate::players::PLAYER_S).ctl(args);
                music.extend(parse_player(&shown.unwrap_or_default()));
            }
        }
        merge(&[
            learned.iter().map(|e| e.to.clone()).collect(),
            place
                .filter(|p| !p.is_empty() && p != "his place")
                .collect(),
            t3_terms(&config.files.data.join("context")),
            modes.chain(looks).collect(),
            music,
        ])
    }

    // ---- handing on ----

    /// The tier gave no answer: do what its header says.
    fn hand_over(&self, req: Req, answer: &Answer<'_>) {
        if answer.route == Some(Route::Drop) {
            self.shared.outcomes.note(&req, "ignored");
            self.stop_held(&req);
            req.discard_audio();
            return req.release();
        }
        let took = answer.started.elapsed().as_secs_f64();
        let mut req = Req {
            fast_s: Some(answer.decided_s.unwrap_or(took)),
            ..req
        };
        match answer.route {
            Some(Route::Do) => return self.act_on_do(req, &answer.guess),
            Some(Route::Ask) => {
                // her question's latency line carries no fast tier time
                let asked = Req {
                    fast_s: None,
                    ..req.clone()
                };
                req.spec = self.stop_held(&req).then_some(Spec::Stopped);
                if !self.act_directly(&req, &answer.guess) {
                    self.ask_guess(&asked, &answer.guess);
                }
                return;
            }
            Some(Route::Hermes) if self.run_repair(&req, answer) => return,
            _ => {}
        }
        self.send_on(req, answer);
    }

    /// The request is Hermes's: with the repair when there is one, on the lookup model for a
    /// lookup, in the held run when that has the same words.
    fn send_on(&self, mut req: Req, answer: &Answer<'_>) {
        let lookup = answer.route == Some(Route::Lookup);
        req.route = if lookup { "lookup" } else { "hermes" };
        if !answer.say.is_empty() {
            req.bridge = Some(Arc::new(Bridge::new(answer.say.clone())));
        }
        req.repair.clone_from(&answer.repair);
        let mut ask = answer.ask.clone();
        if req.weak_busy(self.shared.config.talk.busy_wake_min) {
            let words = ask.unwrap_or_else(|| req.text.clone());
            ask = Some(match answer.route {
                Some(_) => words,
                None => format!("[{}]\n\n{words}", prompt::weak_hermes_note()),
            });
        }
        let reworded = answer.ask.is_some() && !only_drops(&req.text, &answer.repair);
        if req.held.is_some() && reworded {
            // the held run had the words as heard
            req.spec = self.stop_held(&req).then_some(Spec::Restarted);
        } else if req.held.is_some() {
            // it runs on the default model, a lookup too
            let adopted = Req {
                spec: Some(Spec::Adopted),
                route: "hermes",
                ..req.clone()
            };
            if self.adopt_held(&adopted) {
                return;
            }
        }
        let model = &self.shared.config.fast.lookup_model;
        let model = (lookup && !model.is_empty()).then(|| model.clone());
        self.hand_to_hermes(req, ask, model);
    }

    /// Run a repaired request here when it is a music, volume, time, date or timer command.
    fn run_repair(&self, req: &Req, answer: &Answer<'_>) -> bool {
        if answer.repair.is_empty() || !is_wake(req.origin) {
            return false;
        }
        let found = self
            .shared
            .matcher
            .matches(&answer.repair, req.origin, false);
        let Some(intent) = found.filter(|i| is_repair_local(i.name)) else {
            return false;
        };
        log(&format!(
            "fast: repair is a local command ({})",
            intent.name
        ));
        let music = self.music_state(); // before the command changes it
        let repair = Repair {
            how: "repair",
            understood: answer.repair.clone(),
            intent: intent.name.to_string(),
            label: label_text_of(&req.text, &answer.repair),
        };
        let mut req = Req {
            ask: answer.ask.clone(),
            repair: answer.repair.clone(),
            spec: self.stop_held(req).then_some(Spec::Stopped),
            fast_s: None, // a local command's latency line has no fast tier time
            ..req.clone()
        };
        req.on_done = Some(self.on_done(&req, repair, music));
        self.dispatch(intent, req, self.shared.mono());
        true
    }

    // ---- keepalive ----

    /// Keep the model loaded while nobody asks it, unless that is switched off.
    pub fn start_keepalive(&self) {
        let every = self.shared.config.fast.keepalive_s;
        if every <= 0.0 || self.shared.config.fast.url.is_empty() {
            return;
        }
        let relay = self.arc();
        spawn("keepalive", move || loop {
            let (off, last) = *lock(&relay.fast.times);
            let now = relay.shared.now();
            let mut wait = (last + every - now).max(off - now);
            if wait <= 0.0 {
                relay.keepalive();
                wait = every; // also after a failure: one line an interval, not one a look
            }
            std::thread::sleep(span(wait.max(KEEPALIVE_LEAST_S)));
        });
    }

    /// The smallest request that makes the model answer, with the prompt of a real one so that
    /// is in its cache. A failure never switches the tier off.
    fn keepalive(&self) {
        let config = &self.shared.config;
        let system = prompt::fast(config.fast.routed, config.talk.bridge);
        let body = json!({
            "model": config.fast.model,
            "stream": false,
            "max_tokens": 1,
            "reasoning_effort": "none",
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": "ping"},
            ],
        });
        let answered = chat::ask(&config.fast, &body, KEEPALIVE_WAIT).and_then(|mut reply| {
            while reply.next_text()?.is_some() {}
            Ok(())
        });
        match answered {
            Ok(()) => lock(&self.fast.times).1 = self.shared.now(),
            Err(e) => log(&format!("fast: keepalive failed: {}", e.kind)),
        }
    }
}
