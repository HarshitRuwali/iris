//! The plain commands, answered without a model: time, music and volume, timers, the lamp, call
//! mode, thanks and goodbye. A handler that cannot do it hands the request to Hermes. Each
//! command runs in a thread of its own, so a slow player never holds up the relay.

use std::path::PathBuf;
use std::sync::Mutex;

use iris_intents::{repeatable_subject, subject_of, Intent, MUSIC_CONTEXT_INTENTS};
use serde_json::Value;

use crate::clock::{lock, log, spawn, strftime};
use crate::fault::{Fault, Outcome};
use crate::files;
use crate::players::{music_sentence, Player, Soloist, Step, PLAYER_S};
use crate::playlist::{self, Playlist};
use crate::relay::Relay;
use crate::request::{is_wake, Ended, Music, Req, Spec};
use crate::stream::Owner;
use crate::text::{clip, duration_words, squash};
use crate::timers::{Extended, TIMER_MAX_S};
use crate::voice::{Item, Room, Voice};

/// What a handler answers.
#[derive(Clone, Debug, PartialEq)]
pub enum Reply {
    /// Said and posted.
    Say(String),
    /// Posted only: the music or the lamp says it.
    Quiet(String),
    /// Nothing to say.
    Silent,
    /// Hermes's after all.
    Decline,
}

/// The lamp connects by itself when its daemon is down, which takes this long.
const LAMP_S: f64 = 45.0;
/// What the player's line is reused for, and how long one command for it may take.
const MUSIC_FRESH_S: f64 = 3.0;
const MUSIC_LINE_S: f64 = 1.0;
const NO_TIMER: &str = "No timer is running.";
const LAMP_FAILED: &str = "The lamp didn't answer.";
/// Remembered with a reply to a garbled request that was acted on.
const ACTED_NOTE: &str = "acted on a garbled request";

/// What the local commands remember between them.
#[derive(Default)]
pub struct LocalState {
    /// The volume before "mute", in percent.
    premute: Mutex<Option<f64>>,
    /// When the player's line was read (steady seconds), and it.
    music: Mutex<Option<(f64, String)>>,
    playlists: Mutex<Playlists>,
}

#[derive(Default)]
struct Playlists {
    known: Option<Vec<Playlist>>,
    tried_at: Option<f64>,
    missed_at: Option<f64>,
}

fn say(text: impl Into<String>) -> Outcome<Reply> {
    Ok(Reply::Say(text.into()))
}

fn quiet(text: impl Into<String>) -> Outcome<Reply> {
    Ok(Reply::Quiet(text.into()))
}

/// What is said when a handler failed.
pub fn failure_reply(e: &Fault) -> &'static str {
    match e.kind {
        "LampError" => LAMP_FAILED,
        "FileNotFoundError" => "playerctl isn't installed.",
        "TimeoutExpired" => "The player didn't answer.",
        "SoloistError" => "Spotify isn't responding.",
        "PlayerError" => "No music player is running.",
        _ => "Sorry, that didn't work.",
    }
}

fn volume_reply(percent: i64) -> String {
    format!("Volume set to {}.", percent.clamp(0, 100))
}

fn state_of(line: &str) -> Music {
    if line.starts_with("Music: playing") {
        Music::Playing
    } else if line.starts_with("Music: paused") {
        Music::Paused
    } else {
        Music::None
    }
}

/// One command of a request and what became of it.
struct Part {
    words: String,
    reply: Reply,
}

impl Part {
    fn text(&self) -> Option<&str> {
        match &self.reply {
            Reply::Say(text) | Reply::Quiet(text) if !text.is_empty() => Some(text),
            _ => None,
        }
    }
}

impl Relay {
    // ---- running commands ----

    /// Run `intent` for `req` in its own thread.
    pub fn dispatch(&self, intent: Intent, req: Req, started: f64) {
        self.shared.outcomes.note(&req, "handled");
        self.shared.follow.restart();
        let relay = self.arc();
        spawn("local", move || relay.run_local(&intent, req, started));
    }

    /// Run several commands said in one request, in the order said.
    pub fn dispatch_several(&self, parts: Vec<(String, Intent)>, req: Req, started: f64) {
        self.shared.outcomes.note(&req, "handled");
        self.shared.follow.restart();
        let relay = self.arc();
        spawn("local", move || relay.run_parts(parts, req, started));
    }

    /// Run a handler; a failure is said and never fatal.
    fn attempt(&self, intent: &Intent) -> (Reply, bool) {
        match self.handle(intent) {
            Ok(reply) => (reply, false),
            Err(e) => {
                log(&format!("local {} failed: {e}", intent.name));
                (Reply::Say(failure_reply(&e).to_string()), true)
            }
        }
    }

    fn run_local(&self, intent: &Intent, mut req: Req, started: f64) {
        let name = intent.name;
        if req.cancelled() {
            return log(&format!("local {name} not run: the request was stopped"));
        }
        let (reply, failed) = self.attempt(intent);
        if reply == Reply::Decline {
            log(&format!("local {name} declined"));
            if req.spec == Some(Spec::Stopped) {
                req.spec = Some(Spec::Restarted); // its held run was stopped for this command
            }
            if self
                .shared
                .gate
                .owner_rejects(&req, "declined local command")
            {
                return req.release();
            }
            req.on_done = None; // nothing ran: no repair to keep
            req.acted = String::new();
            return self.hand_to_hermes(req, None, None);
        }
        if !failed {
            self.focus_after(intent, &req);
        }
        let done = req.on_done.clone();
        self.finish_local(&req, &reply, Some(started));
        if let Some(done) = done {
            done(if failed { Ended::Failed } else { Ended::Ran });
        }
        let ms = (self.shared.mono() - started) * 1000.0;
        log(&format!("local {name} ({ms:.0} ms)"));
    }

    /// The command ran: remember the exchange, post his words and the reply, and speak it unless
    /// it is a quiet one.
    pub fn finish_local(&self, req: &Req, reply: &Reply, started: Option<f64>) {
        if req.cancelled() {
            return req.release();
        }
        let (text, aloud) = match reply {
            Reply::Say(text) => (text.as_str(), true),
            Reply::Quiet(text) => (text.as_str(), false),
            Reply::Silent | Reply::Decline => ("", false),
        };
        let mut said = if text.is_empty() {
            "(stopped talking)".to_string()
        } else {
            text.to_string()
        };
        if !req.acted.is_empty() {
            said.push_str(&format!(" ({ACTED_NOTE})"));
        }
        self.record_local(&req.text, &said, req.origin);
        self.post_you(req, Room::Notes);
        if !text.is_empty() {
            let spoken = if aloud { text } else { "" };
            self.voice
                .post_spoken(&format!("Iris: {text}"), spoken, Room::Notes);
        }
        if text.is_empty() || !aloud {
            return req.release();
        }
        let owner = Owner::local(&self.shared, req, started);
        self.voice.say(Item::new(text, 0, None, Some(owner)));
    }

    fn run_parts(&self, parts: Vec<(String, Intent)>, mut req: Req, started: f64) {
        if req.cancelled() {
            return req.release();
        }
        self.post_you(&req, Room::Notes);
        req.posted = true;
        let count = parts.len();
        let (mut ran, mut declined) = (Vec::new(), Vec::new());
        for (words, intent) in parts {
            let (reply, failed) = self.attempt(&intent);
            if reply == Reply::Decline {
                log(&format!("local {} declined", intent.name));
                declined.push(words);
                continue;
            }
            if !failed {
                self.focus_after(&intent, &req);
            }
            ran.push(Part { words, reply });
        }
        self.finish_parts(req, started, &ran, &declined);
        let ms = (self.shared.mono() - started) * 1000.0;
        log(&format!("local: {count} commands done ({ms:.0} ms)"));
    }

    /// The parts ran: remember and post them as one exchange, speak each that is not quiet, and
    /// hand Hermes what declined. The claim on `.pending` goes with the last spoken reply.
    fn finish_parts(&self, req: Req, started: f64, ran: &[Part], declined: &[String]) {
        if req.cancelled() {
            return req.release();
        }
        let replies: Vec<&str> = ran.iter().filter_map(Part::text).collect();
        if !ran.is_empty() {
            let words: Vec<&str> = ran.iter().map(|p| p.words.as_str()).collect();
            let said = if declined.is_empty() {
                req.text.clone()
            } else {
                words.join(" and ")
            };
            let reply = if replies.is_empty() {
                "(stopped talking)".to_string()
            } else {
                replies.join(" ")
            };
            self.record_local(&said, &reply, req.origin);
        }
        let aloud = |p: &&Part| matches!(p.reply, Reply::Say(_));
        let spoken: Vec<&str> = ran.iter().filter(aloud).filter_map(Part::text).collect();
        if !replies.is_empty() {
            let post = format!("Iris: {}", replies.join(" "));
            self.voice
                .post_spoken(&post, &spoken.join(" "), Room::Notes);
        }
        for (i, reply) in spoken.iter().enumerate() {
            let holds = i + 1 == spoken.len() && declined.is_empty();
            let mark = Req {
                pend: req.pend.clone().filter(|_| holds),
                ..req.clone()
            };
            let owner = Owner::local(&self.shared, &mark, (i == 0).then_some(started));
            self.voice.say(Item::new(*reply, 0, None, Some(owner)));
        }
        if !declined.is_empty() {
            self.hand_declined(req, ran, declined);
        } else if spoken.is_empty() {
            req.release();
        }
    }

    /// Part of a request said together is Hermes's: only that part goes, behind a note of what
    /// already ran.
    fn hand_declined(&self, mut req: Req, ran: &[Part], declined: &[String]) {
        if self
            .shared
            .gate
            .owner_rejects(&req, "declined part of a command")
        {
            return req.release();
        }
        if ran.is_empty() {
            return self.hand_to_hermes(req, None, None);
        }
        let done: Vec<&str> = ran.iter().map(|p| p.words.as_str()).collect();
        let words = declined.join(" and ");
        let note = format!(
            "[Part of the same request already ran locally: {}.]",
            done.join("; ")
        );
        req.text = words.clone();
        self.hand_to_hermes(req, Some(format!("{note}\n\n{words}")), None);
    }

    /// A command ran: its subject is what a follow-up is about now.
    fn focus_after(&self, intent: &Intent, req: &Req) {
        if MUSIC_CONTEXT_INTENTS.contains(&intent.name) && is_wake(req.origin) {
            self.focus.note_music();
        }
        if let Some(subject) = subject_of(intent) {
            let step = repeatable_subject(intent.name).map(|_| intent.name);
            self.focus.note(subject.as_str(), step);
        }
    }

    // ---- the players ----

    pub fn soloist(&self, timeout: f64) -> Soloist {
        let bin = self.shared.config.sound.soloist.clone();
        Soloist::new(self.shared.fx.commands.clone(), bin, timeout)
    }

    fn player(&self) -> Player {
        Player::pick(self.soloist(PLAYER_S))
    }

    /// Whether Soloist has a track playing.
    pub fn soloist_playing(&self) -> bool {
        self.soloist(PLAYER_S).is_playing()
    }

    /// One sentence on the player for the models, `""` when it cannot be read. Read again only
    /// after a few seconds.
    pub fn music_line(&self) -> String {
        if !self.shared.config.sound.music_line {
            return String::new();
        }
        let now = self.shared.mono();
        if let Some((at, line)) = lock(&self.local.music).as_ref() {
            if now - at < MUSIC_FRESH_S {
                return line.clone();
            }
        }
        let playing = Player::pick(self.soloist(MUSIC_LINE_S)).now();
        let line = music_sentence(playing.unwrap_or(None).as_ref());
        *lock(&self.local.music) = Some((self.shared.mono(), line.clone()));
        line
    }

    /// What the player does. May run a player command.
    pub fn music_state(&self) -> Music {
        state_of(&self.music_line())
    }

    /// The same as last read, running nothing.
    pub fn cached_music_state(&self) -> Music {
        let cached = lock(&self.local.music);
        cached.as_ref().map_or(Music::None, |(_, l)| state_of(l))
    }

    /// The volume the listener turned the music down from, when it did. A file that holds
    /// anything else goes, so it stands in nobody's way.
    fn duck_base(&self, player: &Player) -> Option<i64> {
        use iris_spool::{read_duck, Duck};
        if !player.is_soloist() {
            return None;
        }
        let file = &self.shared.config.files.duck;
        match read_duck(file) {
            Duck::Absent => None,
            Duck::Percent(percent) => Some(i64::from(percent)),
            Duck::Ignored(_) => {
                log("duck ignored: not a percent");
                files::clear(file);
                None
            }
        }
    }

    /// His volume command worked: the listener must not restore over it.
    fn settle_duck(&self, player: &Player) {
        if player.is_soloist() {
            files::clear(&self.shared.config.files.duck);
        }
    }

    fn step_volume(&self, step: Step) -> Outcome<Reply> {
        let player = self.player();
        let target = player.step(step, self.duck_base(&player))?;
        self.settle_duck(&player);
        quiet(target.map_or("Done.".to_string(), volume_reply))
    }

    fn set_volume(&self, percent: i64) -> Outcome<Reply> {
        let player = self.player();
        player.set_volume(percent as f64)?;
        self.settle_duck(&player);
        quiet(volume_reply(percent))
    }

    fn mute(&self) -> Outcome<Reply> {
        let player = self.player();
        let volume = match self.duck_base(&player) {
            Some(base) => Some(base as f64),
            None => player.volume()?,
        };
        if let Some(volume) = volume.filter(|v| *v > 0.0) {
            *lock(&self.local.premute) = Some(volume);
        }
        player.set_volume(0.0)?;
        self.settle_duck(&player);
        quiet("Muted.")
    }

    fn unmute(&self) -> Outcome<Reply> {
        let player = self.player();
        let volume = lock(&self.local.premute).unwrap_or(50.0);
        player.set_volume(volume)?;
        *lock(&self.local.premute) = None;
        self.settle_duck(&player);
        quiet("Unmuted.")
    }

    /// "Play music": what is loaded, else his daylist, else Hermes picks.
    fn play(&self) -> Outcome<Reply> {
        let soloist = self.soloist(PLAYER_S);
        if self.player().play(true)? || soloist.take_over() {
            return quiet("Playing.");
        }
        let daylist = &self.shared.config.sound.daylist;
        if !daylist.is_empty() && soloist.start(daylist) {
            return quiet("Playing your daylist.");
        }
        Ok(Reply::Decline)
    }

    fn resume(&self) -> Outcome<Reply> {
        if self.player().play(false)? || self.soloist(PLAYER_S).take_over() {
            return quiet("Playing.");
        }
        Ok(Reply::Decline)
    }

    fn now_playing(&self) -> Outcome<Reply> {
        let Some(now) = self.player().now()? else {
            return say("Nothing is playing.");
        };
        let state = if now.playing { "Playing" } else { "Paused on" };
        if now.artist.is_empty() {
            return say(format!("{state} {}.", now.title));
        }
        say(format!("{state} {} by {}.", now.title, now.artist))
    }

    // ---- searches, through the helper that has Hermes's Spotify access ----

    /// The Python that runs Hermes's plugins: the setting, else the newest environment Hermes
    /// installed.
    fn hermes_python(&self) -> Option<String> {
        let sound = &self.shared.config.sound;
        let runs = |p: &str| {
            use std::os::unix::fs::PermissionsExt;
            let meta = std::fs::metadata(p);
            meta.is_ok_and(|m| m.is_file() && m.permissions().mode() & 0o111 != 0)
        };
        if let Some(python) = &sound.search_python {
            return Some(python.clone()).filter(|p| runs(p));
        }
        let installs = std::fs::read_dir(sound.hermes_home.join("installs"));
        let mut facts: Vec<(f64, PathBuf)> = installs
            .into_iter()
            .flatten()
            .flatten()
            .map(|e| e.path().join("facts.json"))
            .filter_map(|f| files::changed_at(&f).map(|at| (at, f)))
            .collect();
        facts.sort_by(|a, b| b.0.total_cmp(&a.0));
        facts.iter().find_map(|(_, file)| {
            let text = std::fs::read_to_string(file).ok()?;
            let facts: Value = serde_json::from_str(&text).ok()?;
            let venv = facts.pointer("/packages/venv/environment")?.as_str()?;
            Some(format!("{venv}/bin/python")).filter(|p| runs(p))
        })
    }

    /// Run the search helper with `args`; its answer, `None` (logged without the query) when it
    /// could not run.
    fn search(&self, what: &str, args: &[&str], timeout: f64) -> Option<Value> {
        let helper = &self.shared.config.sound.search_helper;
        let Some(python) = self.hermes_python().filter(|_| helper.is_file()) else {
            log(&format!(
                "{what} unavailable: no Hermes Python or no helper"
            ));
            return None;
        };
        let helper = helper.to_string_lossy();
        let mut argv = vec![python.as_str(), "-I", &helper];
        argv.extend(args);
        let found = self.shared.fx.commands.run(&argv, timeout).and_then(|ran| {
            if ran.code != 0 {
                let why = clip(ran.stderr.trim(), 200).to_string();
                return Err(Fault::new("SearchError", why));
            }
            Ok(serde_json::from_str(&ran.stdout)?)
        });
        found.map_err(|e| log(&format!("{what} failed: {e}"))).ok()
    }

    /// The best track (or artist) for `query`, started on Soloist.
    fn play_found(&self, query: &str, artist: bool) -> Outcome<Reply> {
        let args = if artist {
            vec!["--artist", query]
        } else {
            vec![query]
        };
        let found = self.search("track search", &args, 8.0).unwrap_or_default();
        let of = |key: &str| found.get(key).and_then(Value::as_str).unwrap_or("");
        if of("uri").is_empty() || !self.soloist(PLAYER_S).start(of("uri")) {
            return Ok(Reply::Decline);
        }
        let name = if of("name").is_empty() {
            "it"
        } else {
            of("name")
        };
        if artist || of("artist").is_empty() {
            return quiet(format!("Playing {name}."));
        }
        quiet(format!("Playing {name} by {}.", of("artist")))
    }

    fn fetch_playlists(&self) -> Option<Vec<Playlist>> {
        let found = self.search("playlist fetch", &["--playlists"], 20.0)?;
        let entry = |p: &Value| {
            let of = |key: &str| p.get(key).and_then(Value::as_str).map(str::to_string);
            Some(Playlist {
                name: of("name")?,
                uri: of("uri").filter(|u| !u.is_empty())?,
            })
        };
        Some(found.as_array()?.iter().filter_map(entry).collect())
    }

    /// The playlist of his that `query` names. The list is fetched again when it is old, and once
    /// a minute at most for a name it does not hold.
    fn find_playlist(&self, query: &str) -> Option<Playlist> {
        const AGAIN_S: f64 = 60.0;
        let mut lists = lock(&self.local.playlists);
        let mut fetched = false;
        let mut ttl = self.shared.config.sound.playlist_cache_s;
        if lists.known.is_none() {
            ttl = ttl.min(AGAIN_S);
        }
        let old = |at: Option<f64>, ttl: f64| at.is_none_or(|at| self.shared.mono() - at >= ttl);
        for miss in [false, true] {
            let due = if miss {
                !fetched && old(lists.missed_at, AGAIN_S)
            } else {
                old(lists.tried_at, ttl)
            };
            if miss && due {
                lists.missed_at = Some(self.shared.mono());
            }
            if due {
                let got = self.fetch_playlists();
                lists.tried_at = Some(self.shared.mono());
                lists.known = got.or(lists.known.take());
                fetched = true;
            }
            let known = lists.known.as_deref()?;
            if let Some(found) = playlist::find(query, known) {
                return Some(found.clone());
            }
        }
        None
    }

    fn play_playlist(&self, query: &str) -> Outcome<Reply> {
        let found = self.find_playlist(query);
        let started = found.filter(|p| self.soloist(PLAYER_S).start(&p.uri));
        let Some(playlist) = started else {
            return Ok(Reply::Decline);
        };
        let name = playlist.name.trim();
        quiet(format!(
            "Playing {}.",
            if name.is_empty() { "it" } else { name }
        ))
    }

    // ---- timers, calls, the lamp, small talk ----

    fn set_timer(&self, seconds: u64, what: &str) -> Outcome<Reply> {
        if seconds == 0 || seconds > TIMER_MAX_S {
            return Ok(Reply::Decline);
        }
        self.timers.add(seconds, what);
        let length = duration_words(seconds, true);
        if what.is_empty() {
            return say(format!("Timer set for {length}."));
        }
        say(format!("Reminder in {length}: {what}."))
    }

    fn extend_timer(&self, seconds: u64) -> Outcome<Reply> {
        if seconds == 0 {
            return Ok(Reply::Decline);
        }
        match self.timers.extend_latest(seconds) {
            Extended::Left(left) => say(format!(
                "Timer extended: {} left.",
                duration_words(left, true)
            )),
            Extended::TooLong => Ok(Reply::Decline),
            Extended::NoneRunning => say(NO_TIMER),
        }
    }

    fn timer(&self, intent: &Intent) -> Outcome<Reply> {
        let seconds = intent.duration_seconds().unwrap_or(0);
        match intent.name {
            "timer_set" => self.set_timer(seconds, intent.arg("what").unwrap_or("").trim()),
            "timer_add" => self.extend_timer(seconds),
            "timer_cancel" => say(match self.timers.cancel_latest() {
                None => NO_TIMER,
                Some(true) => "Reminder cancelled.",
                Some(false) => "Timer cancelled.",
            }),
            _ => say(match self.timers.left().first() {
                None => NO_TIMER.to_string(),
                Some(left) => format!("{} left on the timer.", duration_words(*left, true)),
            }),
        }
    }

    /// Call mode on: nothing is said until it ends, and the music pauses.
    fn call_start(&self, intent: &Intent) -> Outcome<Reply> {
        let talk = &self.shared.config.talk;
        let minutes = intent.call_minutes().unwrap_or_else(|| {
            if talk.call_min_ignored {
                log("IRIS_CALL_MAX_MIN ignored (not a whole number of minutes from 1 to 1440), using 30");
            }
            talk.call_min
        });
        let until = match self.voice.start_call(minutes) {
            Ok(until) => until,
            Err(e) => {
                let kind = crate::fault::io_kind(&e);
                log(&format!("call mode: could not write .call ({kind})"));
                return quiet("Call mode could not start: the call file could not be written.");
            }
        };
        self.voice.stop();
        self.voice.hold_queued();
        let soloist = self.soloist(PLAYER_S);
        if soloist.is_playing() {
            if let Err(e) = soloist.pause() {
                log(&format!(
                    "call mode: could not pause the music ({})",
                    e.kind
                ));
            }
        }
        quiet(format!("Call mode on until {}.", Voice::clock_time(until)))
    }

    fn run_lamp(&self, args: &[&str]) -> Outcome<()> {
        let mut argv = vec![self.shared.config.sound.lamp.as_str()];
        argv.extend(args);
        let ran = self.shared.fx.commands.run(&argv, LAMP_S);
        let ran = ran.map_err(|e| Fault::new("LampError", e.kind))?;
        if ran.code == 0 {
            return Ok(());
        }
        let why = clip(ran.stderr.trim(), 200);
        if why.is_empty() {
            return Err(Fault::new("LampError", format!("exit {}", ran.code)));
        }
        Err(Fault::new("LampError", why))
    }

    fn lamp(&self, intent: &Intent) -> Outcome<Reply> {
        let arg = |key: &str| intent.arg(key).unwrap_or("").to_string();
        let (args, done): (Vec<String>, String) = match intent.name {
            "lamp_on" => (vec!["on".into()], "Lamp on.".into()),
            "lamp_off" => (vec!["off".into()], "Lamp off.".into()),
            "lamp_toggle" => (vec!["toggle".into()], "Lamp switched.".into()),
            "lamp_brighter" => (
                vec!["brightness".into(), "up".into()],
                "Lamp brighter.".into(),
            ),
            "lamp_dimmer" => (
                vec!["brightness".into(), "down".into()],
                "Lamp dimmer.".into(),
            ),
            "lamp_level" => {
                let n = number(&arg("n"))?.to_string();
                let done = format!("Lamp at {n} percent.");
                (vec!["brightness".into(), n], done)
            }
            "lamp_look" => {
                let done = format!("Lamp set to {}.", arg("look"));
                (vec!["preset".into(), arg("look")], done)
            }
            "lamp_party" => {
                let mode = Some(arg("mode")).filter(|m| !m.is_empty());
                let mode = mode.unwrap_or_else(|| "party".to_string());
                let done = format!("Lamp in {mode} mode.");
                (vec!["party".into(), mode], done)
            }
            "lamp_party_stop" => (
                vec!["party".into(), "off".into()],
                "Lamp party mode off.".into(),
            ),
            "lamp_music" => (vec!["music".into()], "Lamp in music mode.".into()),
            other => {
                return Err(Fault::new(
                    "AttributeError",
                    format!("no handler for {other}"),
                ))
            }
        };
        let args: Vec<&str> = args.iter().map(String::as_str).collect();
        self.run_lamp(&args)?;
        quiet(done)
    }

    /// A greeting that also switches the lamp; a lamp that fails is said after it.
    fn greet(&self, greeting: &str, lamp: &[&str], what: &str) -> Outcome<Reply> {
        match self.run_lamp(lamp) {
            Ok(()) => say(greeting),
            Err(e) => {
                log(&format!("{what} failed: {}", e.text));
                say(format!("{greeting} {LAMP_FAILED}"))
            }
        }
    }

    fn tell_time(&self) -> Outcome<Reply> {
        let now = self.shared.now();
        let (hour, minute) = (strftime("%I", now), strftime("%M", now));
        let hour = hour.trim_start_matches('0');
        if minute == "00" {
            return say(format!("It's {hour} o'clock."));
        }
        say(format!("It's {hour}:{minute}."))
    }

    fn tell_date(&self) -> Outcome<Reply> {
        let now = self.shared.now();
        let day = strftime("%d", now);
        let day = day.trim_start_matches('0');
        say(format!("It's {} {day}.", strftime("%A, %B", now)))
    }

    /// Run the handler of `intent`.
    pub fn handle(&self, intent: &Intent) -> Outcome<Reply> {
        let name = intent.name;
        if name.starts_with("lamp_") {
            return self.lamp(intent);
        }
        if name.starts_with("timer_") {
            return self.timer(intent);
        }
        if iris_intents::subject_of(intent).is_some() {
            return self.music(intent);
        }
        self.small_talk(intent)
    }

    fn music(&self, intent: &Intent) -> Outcome<Reply> {
        let query = intent.arg("q").unwrap_or("");
        let press = |button, done: &str| self.player().press(button).and_then(|()| quiet(done));
        match intent.name {
            "pause" => press("pause", "Paused."),
            "next" => press("next", "Skipped."),
            "previous" => press("previous", "Going back."),
            "resume" => self.resume(),
            "play_music" => self.play(),
            "play_named" => self.play_found(query, false),
            "play_artist" => self.play_found(query, true),
            "play_playlist" => self.play_playlist(query),
            "now_playing" => self.now_playing(),
            _ => self.volume(intent),
        }
    }

    fn volume(&self, intent: &Intent) -> Outcome<Reply> {
        match intent.name {
            "volume_up" => self.step_volume(Step::Up),
            "volume_down" => self.step_volume(Step::Down),
            "mute" => self.mute(),
            "unmute" => self.unmute(),
            _ => self.set_volume(number(intent.arg("n").unwrap_or(""))?),
        }
    }

    fn small_talk(&self, intent: &Intent) -> Outcome<Reply> {
        let night = intent.text.to_lowercase().contains("night");
        match intent.name {
            "time" => self.tell_time(),
            "date" => self.tell_date(),
            "call_start" => self.call_start(intent),
            "call_end" => {
                self.voice.end_call();
                quiet("Call mode off.")
            }
            "thanks" => {
                let all = ["Anytime.", "You're welcome.", "Happy to help."];
                say(all[(self.shared.now() * 1000.0) as usize % all.len()])
            }
            "good_morning" => {
                let lamp = ["preset", "default"];
                self.greet("Good morning, sir.", &lamp, "good morning: lamp on")
            }
            "goodbye" if night => self.greet("Sleep well.", &["off"], "good night: lamp off"),
            "goodbye" => say("Talk soon."),
            "stop_speech" => {
                self.voice.stop();
                Ok(Reply::Silent)
            }
            other => Err(Fault::new(
                "AttributeError",
                format!("no handler for {other}"),
            )),
        }
    }
}

/// A spoken count written in digits.
fn number(text: &str) -> Outcome<i64> {
    let digits: Option<String> = squash(text)
        .chars()
        .map(|c| iris_intents::unicode::decimal_digit(c).and_then(|d| char::from_digit(d, 10)))
        .collect();
    let value = digits.and_then(|d| d.parse().ok());
    value.ok_or_else(|| Fault::new("ValueError", "not a number"))
}
