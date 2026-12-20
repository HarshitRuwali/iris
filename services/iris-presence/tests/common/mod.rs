//! A fake `System` that records every action, and the rig the decision tests run on: a
//! temporary data directory, the settings for it and a clock the test moves.

#![allow(dead_code)]

use iris_core::scratch::Scratch;
use iris_presence::clock::{days_from_civil, mktime};
use iris_presence::config::Config;
use iris_presence::net::Signal;
use iris_presence::state::{self, State};
use iris_presence::system::System;
use iris_presence::tick::tick as run_tick;
use std::collections::HashMap;

pub const H: f64 = 3600.0;
/// The placeholder place the tests that need one use (Greenwich).
pub const GREENWICH: &str = "51.48,0.0";
pub const PHONE_MAC: &str = "e2:00:5e:00:53:61";
pub const PHONE_IP: &str = "192.168.0.14";

/// The epoch of a UTC time on a day (a place's sunset does not depend on the machine's zone).
pub fn utc(year: i32, month: u32, day: u32, hour: u32, minute: u32) -> f64 {
    (days_from_civil(year, month, day) * 86_400 + i64::from(hour * 3600 + minute * 60)) as f64
}

/// Local noon on Friday 2026-11-27.
pub fn t0() -> f64 {
    mktime(2026, 11, 27, 12, 0, 0)
}

/// One action the fake was asked for.
#[derive(Debug, Clone, PartialEq)]
pub enum Call {
    MacOnLan(String, Option<String>),
    Lamp(Vec<String>),
    LampStatus,
    Matrix(String),
    Announce(String),
    Pause(bool),
}

/// The same methods as the real system; records every action.
pub struct Fake {
    pub t: f64,
    pub signal: Signal,
    pub voice: Option<f64>,
    /// The newest speaker-verified voice.
    pub verified: Option<f64>,
    pub calls: Vec<Call>,
    pub logs: Vec<String>,
    pub paused: bool,
    /// The LAN address the ping answered from.
    pub pong_ip: Option<String>,
    /// Address to the Wi-Fi address the neighbour table holds.
    pub macs: HashMap<String, String>,
    /// (address, state) the learned MAC is found at.
    pub on_lan: Option<(String, String)>,
    /// What `iris-lamp status` says: on, off, unreadable.
    pub lamp_on: Option<bool>,
    /// Whether `iris-lamp preset default` exits 0.
    pub lamp_ok: bool,
}

impl Fake {
    pub fn new(now: f64) -> Fake {
        Fake {
            t: now,
            signal: Signal::Lan,
            voice: None,
            verified: None,
            calls: Vec::new(),
            logs: Vec::new(),
            paused: false,
            pong_ip: None,
            macs: HashMap::new(),
            on_lan: None,
            lamp_on: None,
            lamp_ok: true,
        }
    }

    /// The lamp commands sent (not the status reads), each as its words joined.
    pub fn lamps(&self) -> Vec<String> {
        self.calls
            .iter()
            .filter_map(|c| match c {
                Call::Lamp(args) => Some(args.join(" ")),
                _ => None,
            })
            .collect()
    }

    /// The Matrix lines posted.
    pub fn matrix_lines(&self) -> Vec<String> {
        self.calls
            .iter()
            .filter_map(|c| match c {
                Call::Matrix(text) => Some(text.clone()),
                _ => None,
            })
            .collect()
    }

    pub fn announces(&self) -> Vec<String> {
        self.calls
            .iter()
            .filter_map(|c| match c {
                Call::Announce(text) => Some(text.clone()),
                _ => None,
            })
            .collect()
    }

    pub fn count(&self, wanted: &Call) -> usize {
        self.calls.iter().filter(|c| *c == wanted).count()
    }

    pub fn pauses(&self) -> usize {
        self.calls
            .iter()
            .filter(|c| matches!(c, Call::Pause(_)))
            .count()
    }

    pub fn mac_lookups(&self) -> Vec<&Call> {
        self.calls
            .iter()
            .filter(|c| matches!(c, Call::MacOnLan(..)))
            .collect()
    }

    /// How many log lines contain `needle`.
    pub fn logged(&self, needle: &str) -> usize {
        self.logs.iter().filter(|l| l.contains(needle)).count()
    }
}

impl System for Fake {
    fn now(&self) -> f64 {
        self.t
    }
    fn log(&mut self, msg: &str) {
        self.logs.push(msg.to_owned());
    }
    fn phone(&mut self) -> Signal {
        self.signal
    }
    fn last_voice(&mut self) -> Option<f64> {
        self.voice
    }
    fn last_verified_voice(&mut self) -> Option<f64> {
        self.verified
    }
    fn phone_lan_ip(&self) -> Option<String> {
        self.pong_ip.clone()
    }
    fn neighbour_mac(&mut self, ip: &str) -> Option<String> {
        self.macs.get(ip).cloned()
    }
    fn mac_on_lan(&mut self, mac: &str, ip: Option<&str>) -> Option<(String, String)> {
        self.calls
            .push(Call::MacOnLan(mac.to_owned(), ip.map(str::to_owned)));
        self.on_lan.clone()
    }
    fn lamp(&mut self, args: &[&str]) -> bool {
        self.calls
            .push(Call::Lamp(args.iter().map(|a| (*a).to_owned()).collect()));
        self.lamp_ok
    }
    fn lamp_status(&mut self) -> Option<bool> {
        self.calls.push(Call::LampStatus);
        self.lamp_on
    }
    fn matrix(&mut self, text: &str) {
        self.calls.push(Call::Matrix(text.to_owned()));
    }
    fn announce(&mut self, text: &str) {
        self.calls.push(Call::Announce(text.to_owned()));
    }
    fn set_corpus_pause(&mut self, on: bool) {
        self.paused = on;
        self.calls.push(Call::Pause(on));
    }
    fn corpus_paused(&self) -> bool {
        self.paused
    }
}

/// How the voice signal moves while a run of ticks goes on.
#[derive(Clone, Copy)]
pub enum Voice {
    /// Leave `fake.voice` as it is.
    Keep,
    /// A fixed time.
    At(f64),
    /// This many seconds before each tick.
    Ago(f64),
    /// A speaker-verified voice this many seconds before each tick (also a voice of any kind).
    VerifiedAgo(f64),
}

/// The settings, the fake and the data directory of one test.
pub struct Rig {
    pub cfg: Config,
    pub fake: Fake,
    pub dir: Scratch,
}

impl Rig {
    /// A rig with no place, the clock at local noon and these extra settings.
    pub fn new(extra: &[(&str, &str)]) -> Rig {
        Rig::at(t0(), extra)
    }

    pub fn at(now: f64, extra: &[(&str, &str)]) -> Rig {
        let dir = Scratch::new("presence").expect("a scratch directory");
        let data = dir.join("data");
        let (data, paused) = (
            data.display().to_string(),
            dir.join("corpus-paused").display().to_string(),
        );
        let base = [
            ("IRIS_DATA_DIR", data.as_str()),
            ("IRIS_PRESENCE_PHONE", "my-phone"),
            ("CORPUS_PAUSE_FILE", paused.as_str()),
            ("IRIS_WEATHER_LATLON", ""),
        ];
        let env = settings(&base, extra);
        let cfg = Config::from_env(&env, dir.path()).expect("settings");
        Rig {
            cfg,
            fake: Fake::new(now),
            dir,
        }
    }

    /// A rig at the Greenwich placeholder place.
    pub fn greenwich(now: f64, extra: &[(&str, &str)]) -> Rig {
        let mut env = vec![("IRIS_WEATHER_LATLON", GREENWICH)];
        env.extend_from_slice(extra);
        Rig::at(now, &env)
    }

    /// One tick now.
    pub fn tick(&mut self) -> State {
        run_tick(&self.cfg, &mut self.fake, false, false).expect("a tick")
    }

    /// `iris-presence home`: one tick forced home.
    pub fn home(&mut self) -> State {
        run_tick(&self.cfg, &mut self.fake, true, false).expect("a tick")
    }

    /// Tick every two minutes for `minutes` minutes with a constant signal.
    pub fn run(&mut self, signal: Signal, minutes: u32) -> State {
        self.run_with(signal, minutes, Voice::Keep, 2)
    }

    pub fn run_with(&mut self, signal: Signal, minutes: u32, voice: Voice, every: u32) -> State {
        let mut st = State::new();
        for _ in 0..(minutes / every).max(1) {
            self.fake.t += f64::from(every) * 60.0;
            self.fake.signal = signal;
            match voice {
                Voice::Keep => {}
                Voice::At(t) => self.fake.voice = Some(t),
                Voice::Ago(s) => self.fake.voice = Some(self.fake.t - s),
                Voice::VerifiedAgo(s) => {
                    let at = self.fake.t - s;
                    self.fake.verified = Some(at);
                    self.fake.voice = Some(self.fake.voice.map_or(at, |v| v.max(at)));
                }
            }
            st = self.tick();
        }
        st
    }

    /// The stored state.
    pub fn stored(&self) -> State {
        state::load(&self.cfg)
    }

    /// Replace the stored state's override with an away override ending at `until`.
    pub fn set_override(&mut self, until: Option<f64>) {
        let mut st = self.stored();
        let until = until.map_or(serde_json::Value::Null, state::number);
        st.insert(
            "override".to_owned(),
            serde_json::json!({"state": "away", "until": until, "set": self.fake.t}),
        );
        state::write(&self.cfg, &st).unwrap();
    }

    /// Forget what the fake has been asked so far.
    pub fn forget(&mut self) {
        self.fake.calls.clear();
        self.fake.logs.clear();
    }
}

/// The string under `key` of a state.
pub fn s<'a>(st: &'a State, key: &str) -> &'a str {
    st.get(key).and_then(|v| v.as_str()).unwrap_or("")
}

/// `(state, auto_state)` of a decision.
pub fn states(st: &State) -> (&str, &str) {
    (s(st, "state"), s(st, "auto_state"))
}

/// Whether `key` is missing from the state or null.
pub fn unset(st: &State, key: &str) -> bool {
    st.get(key).is_none_or(serde_json::Value::is_null)
}

/// Write an executable `name` in `dir` that runs `body` with `sh`; returns its path.
pub fn stub(dir: &Scratch, name: &str, body: &str) -> String {
    use std::os::unix::fs::PermissionsExt;
    let path = dir.join(name);
    std::fs::write(&path, format!("#!/bin/sh\n{body}")).unwrap();
    std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o755)).unwrap();
    path.to_string_lossy().into_owned()
}

/// `base` and then `extra` as a settings map; a key in `extra` wins.
pub fn settings(base: &[(&str, &str)], extra: &[(&str, &str)]) -> HashMap<String, String> {
    base.iter()
        .chain(extra)
        .map(|(k, v)| ((*k).to_owned(), (*v).to_owned()))
        .collect()
}
