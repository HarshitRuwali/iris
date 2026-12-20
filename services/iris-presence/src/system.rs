//! The signals and actions the decision uses, as a trait: the real implementation runs
//! `tailscale`, `ip`, `ping`, `journalctl`, `iris-lamp` and `iris-matrix-send`; a test
//! substitutes a fake with the same methods (no tailscale, lamp, Matrix or clock).

use crate::announce;
use crate::clock::{stamp, system_now};
use crate::config::Config;
use crate::net::{
    answered, classify_ping, first_line, parse_neigh, pong_lan_ip, refresh_targets, Entry, Signal,
};
use crate::run::{run, Ran};
use iris_core::text::trim;
use iris_spool::python_float;
use serde_json::Value;
use std::io::{Read, Seek, SeekFrom};
use std::time::Duration;

/// How long to wait for a probe of the refreshed neighbour entry to finish.
pub const NEIGH_SETTLE_S: u64 = 10;
/// How much of the end of the speech collector's index is read.
const INDEX_TAIL_BYTES: u64 = 8192;

/// What the decision reads and does.
pub trait System {
    /// Seconds since the epoch now.
    fn now(&self) -> f64;
    /// One line for the journal.
    fn log(&mut self, msg: &str);
    /// The phone signal of this tick.
    fn phone(&mut self) -> Signal;
    /// When he was last heard, as epoch seconds.
    fn last_voice(&mut self) -> Option<f64>;
    /// When his voice was last speaker-verified, as epoch seconds: a kept voice of any kind
    /// that the speech collector or the voiceprint gate checked.
    fn last_verified_voice(&mut self) -> Option<f64>;
    /// The LAN address the last `phone()` pong came from.
    fn phone_lan_ip(&self) -> Option<String>;
    /// The Wi-Fi address the neighbour table holds for `ip`, never the gateway's.
    fn neighbour_mac(&mut self, ip: &str) -> Option<String>;
    /// (address, state) of the Wi-Fi address `mac` on the LAN right now.
    fn mac_on_lan(&mut self, mac: &str, ip: Option<&str>) -> Option<(String, String)>;
    /// Run `iris-lamp`; true when it exited 0.
    fn lamp(&mut self, args: &[&str]) -> bool;
    /// Whether `iris-lamp status` says the lamp is on; `None` when it cannot be read.
    fn lamp_status(&mut self) -> Option<bool>;
    /// Post one line to Matrix.
    fn matrix(&mut self, text: &str);
    /// Write the announce file the relay speaks.
    fn announce(&mut self, text: &str);
    /// Create or remove the speech collector's pause file.
    fn set_corpus_pause(&mut self, on: bool);
    /// Whether the pause file exists.
    fn corpus_paused(&self) -> bool;
}

/// The real thing.
pub struct RealSystem {
    cfg: Config,
    pong_ip: Option<String>,
    /// How the settle wait sleeps; a test swaps it for a counter.
    pub pause: Box<dyn Fn(Duration)>,
}

/// Print a journal line on stderr, stamped with the local time.
pub fn log_line(msg: &str) {
    eprintln!("{} {msg}", stamp());
}

/// The first `n` characters of `text`.
fn head(text: &str, n: usize) -> String {
    text.chars().take(n).collect()
}

/// `\bdefault via (\S+)` in the output of `ip route`.
fn default_gateway(out: &str) -> Option<String> {
    let at = out
        .match_indices("default via ")
        .map(|(at, _)| at)
        .find(|&at| {
            out[..at]
                .chars()
                .next_back()
                .is_none_or(|c| !(c.is_alphanumeric() || c == '_'))
        })?;
    let rest = &out[at + "default via ".len()..];
    let token: String = rest
        .chars()
        .take_while(|c| !iris_core::text::is_space(*c))
        .collect();
    (!token.is_empty()).then_some(token)
}

/// The score of a line: the number between ` score ` and the space after it.
fn line_score(line: &str) -> Option<f64> {
    let (_, rest) = line.split_once(" score ")?;
    let (number, _) = rest.split_once(' ')?;
    let digits = number.strip_prefix('-').unwrap_or(number);
    let shaped = !digits.is_empty() && digits.chars().all(|c| c.is_ascii_digit() || c == '.');
    shaped.then(|| python_float(number)).flatten()
}

/// The stamps of `-o short-unix` lines: a line that starts with `<digits>.<digits> `. With
/// `score_min`, only the lines whose score is at least that.
fn journal_stamps(out: &str, score_min: Option<f64>) -> impl Iterator<Item = f64> + '_ {
    out.split('\n').filter_map(move |line| {
        if score_min.is_some_and(|min| line_score(line).is_none_or(|score| score < min)) {
            return None;
        }
        let (stamp, _) = line.split_once(' ')?;
        let (secs, frac) = stamp.split_once('.')?;
        let digits = |s: &str| !s.is_empty() && s.chars().all(|c| c.is_ascii_digit());
        (digits(secs) && digits(frac))
            .then(|| stamp.parse().ok())
            .flatten()
    })
}

/// The `ms` of one line of the collector's index as seconds, or why the line is skipped.
fn index_seconds(line: &[u8]) -> Result<f64, String> {
    let value: Value = serde_json::from_slice(line).map_err(|e| e.to_string())?;
    let ms = value
        .as_object()
        .ok_or("not an object")?
        .get("ms")
        .ok_or("no ms")?;
    let ms = match ms {
        Value::Number(n) => n.as_f64(),
        Value::String(s) => python_float(s),
        Value::Bool(b) => Some(f64::from(u8::from(*b))),
        _ => None,
    };
    ms.map(|ms| ms / 1000.0)
        .ok_or_else(|| "ms is not a number".to_owned())
}

impl RealSystem {
    /// The real system for these settings.
    pub fn new(cfg: Config) -> RealSystem {
        RealSystem {
            cfg,
            pong_ip: None,
            pause: Box::new(std::thread::sleep),
        }
    }

    fn exec(&self, argv: &[&str], timeout_s: u64, stdin: Option<&str>) -> Ran {
        run(argv, timeout_s, stdin)
    }

    fn backend_running(&self) -> bool {
        let ran = self.exec(&[&self.cfg.tailscale, "status", "--json"], 15, None);
        let Ok(Value::Object(status)) = serde_json::from_str::<Value>(&ran.out) else {
            return false;
        };
        let online = status
            .get("Self")
            .and_then(Value::as_object)
            .and_then(|s| s.get("Online"));
        ran.code == Some(0)
            && status.get("BackendState").and_then(Value::as_str) == Some("Running")
            && online != Some(&Value::Bool(false))
    }

    fn neighbours(&self, ip: Option<&str>) -> Vec<Entry> {
        let mut argv = vec![self.cfg.ip.as_str(), "-s", "neigh", "show"];
        argv.extend(ip);
        let ran = self.exec(&argv, 10, None);
        if ran.code == Some(0) {
            parse_neigh(&ran.out)
        } else {
            Vec::new()
        }
    }

    fn gateway(&self) -> Option<String> {
        let ran = self.exec(&[&self.cfg.ip, "-4", "route", "show", "default"], 10, None);
        if ran.code == Some(0) {
            default_gateway(&ran.out)
        } else {
            None
        }
    }

    fn entries_for(&self, mac: &str) -> Vec<Entry> {
        self.neighbours(None)
            .into_iter()
            .filter(|e| e.mac.as_deref() == Some(mac))
            .collect()
    }

    /// The newest relay `local <intent> (` or `session (N chars)` line in the last 12 hours, as
    /// epoch seconds. The relay writes `session (` only for a wake or follow session that
    /// passed the voiceprint gate (never a test session) and `local <intent> (` when a command
    /// ran. The listener's `SHADOW name wake` line is not used: it is written for every name
    /// wake, also the ones the gate then drops as not his voice. A short command is too short
    /// for the collector's voice check, but it is said by someone in the room.
    pub fn last_command(&self) -> Option<f64> {
        self.relay_journal_last(r"local [a-z_]+ \(|session \([0-9]+ chars\)", None)
    }

    /// The newest relay `voiceprint: (wake|follow) score S busy room: his voice` line in the
    /// last 12 hours with `S` at least `IRIS_PRESENCE_VOICE_MIN` (the gate lets a score from
    /// 0.12 through, and one lucky TV score must not end away), as epoch seconds: a request the
    /// voiceprint gate scored and let through, a short command included.
    pub fn last_scored(&self) -> Option<f64> {
        self.relay_journal_last(
            r"voiceprint: (wake|follow) score -?[0-9.]+ busy room: his voice",
            Some(self.cfg.voice_min),
        )
    }

    /// The time of the newest iris-voice-relay journal line in the last 12 hours that matches
    /// `pattern` (PCRE), as epoch seconds. With `score_min`, a line must also carry ` score S `
    /// with `S` at least that.
    fn relay_journal_last(&self, pattern: &str, score_min: Option<f64>) -> Option<f64> {
        let argv = [
            self.cfg.journalctl.as_str(),
            "--user",
            "-u",
            "iris-voice-relay",
            "--since",
            "-12h",
            "-o",
            "short-unix",
            "--no-pager",
            "-g",
            pattern,
        ];
        let ran = self.exec(&argv, 20, None);
        if ran.code != Some(0) {
            return None;
        }
        journal_stamps(&ran.out, score_min).max_by(f64::total_cmp)
    }

    /// The newest `ms` in the speech collector's index, as epoch seconds.
    pub fn last_corpus(&mut self) -> Option<f64> {
        let mut file = std::fs::File::open(&self.cfg.corpus_index).ok()?;
        let size = file.seek(SeekFrom::End(0)).ok()?;
        file.seek(SeekFrom::Start(size.saturating_sub(INDEX_TAIL_BYTES)))
            .ok()?;
        let mut tail = Vec::new();
        file.read_to_end(&mut tail).ok()?;
        let split = |c: &u8| *c == b'\n' || *c == b'\r';
        for line in tail
            .split(split)
            .filter(|l| !l.is_empty())
            .collect::<Vec<_>>()
            .into_iter()
            .rev()
        {
            match index_seconds(line) {
                Ok(seconds) => return Some(seconds),
                Err(err) => self.log(&format!("corpus index line skipped: {err}")),
            }
        }
        None
    }
}

impl System for RealSystem {
    fn now(&self) -> f64 {
        system_now()
    }

    fn log(&mut self, msg: &str) {
        log_line(msg);
    }

    fn phone(&mut self) -> Signal {
        let argv = [
            self.cfg.tailscale.as_str(),
            "ping",
            "-c",
            "3",
            "--timeout",
            "3s",
            self.cfg.phone.as_str(),
        ];
        let out = self.exec(&argv, 40, None).out;
        let signal = classify_ping(&out, &self.cfg.lan);
        self.pong_ip = if signal == Signal::Lan {
            pong_lan_ip(&out, &self.cfg.lan)
        } else {
            None
        };
        if signal == Signal::Unseen && !self.backend_running() {
            return Signal::Error; // this box is offline: no news about the phone
        }
        signal
    }

    fn phone_lan_ip(&self) -> Option<String> {
        self.pong_ip.clone()
    }

    /// Never the default gateway's: a router's address answers all day and would keep him home
    /// for good.
    fn neighbour_mac(&mut self, ip: &str) -> Option<String> {
        let gateway = self.gateway();
        let macs: Vec<String> = self
            .neighbours(Some(ip))
            .into_iter()
            .filter_map(|e| e.mac)
            .collect();
        let mac = macs.first()?;
        let on_gateway = gateway.is_some_and(|g| {
            self.neighbours(Some(&g))
                .iter()
                .any(|e| e.mac.as_ref() == Some(mac))
        });
        (!on_gateway).then(|| mac.clone())
    }

    /// Looks the MAC up in the whole neighbour table (the phone's address may have changed),
    /// pings the learned address and the one the table shows (at most two, once each) to make
    /// the kernel ask for it, then waits up to [`NEIGH_SETTLE_S`] for a probe still running.
    fn mac_on_lan(&mut self, mac: &str, ip: Option<&str>) -> Option<(String, String)> {
        for addr in refresh_targets(ip, &self.entries_for(mac)).iter().take(2) {
            self.exec(&[&self.cfg.ping, "-c", "1", "-W", "1", addr], 5, None);
        }
        let mut hit = None;
        for waited in 0..=NEIGH_SETTLE_S {
            let found = self.entries_for(mac);
            hit = found.iter().find(|e| answered(e)).cloned();
            let probing = found
                .iter()
                .any(|e| e.state == "DELAY" || e.state == "PROBE");
            if hit.is_some() || !probing {
                break;
            }
            if waited < NEIGH_SETTLE_S {
                (self.pause)(Duration::from_secs(1));
            }
        }
        hit.map(|e| (e.ip, e.state))
    }

    /// The newer of the speech collector's index and the last command or name wake in the
    /// journal.
    fn last_voice(&mut self) -> Option<f64> {
        let corpus = self.last_corpus();
        [corpus, self.last_command()]
            .into_iter()
            .flatten()
            .max_by(f64::total_cmp)
    }

    /// The newer of the speech collector's index and the last request the voiceprint gate
    /// scored as his.
    fn last_verified_voice(&mut self) -> Option<f64> {
        let corpus = self.last_corpus();
        [corpus, self.last_scored()]
            .into_iter()
            .flatten()
            .max_by(f64::total_cmp)
    }

    fn lamp(&mut self, args: &[&str]) -> bool {
        let mut argv = vec![self.cfg.lamp_bin.as_str()];
        argv.extend(args);
        let ran = self.exec(&argv, 30, None);
        if ran.code != Some(0) {
            let msg = format!(
                "iris-lamp {} failed ({}): {}",
                args.join(" "),
                ran.code_text(),
                head(trim(&ran.out), 120)
            );
            self.log(&msg);
        }
        ran.code == Some(0)
    }

    /// The first line of `iris-lamp status` says whether the lamp was last commanded on (`on,`)
    /// or off (`off,`); `None` when it cannot be read or says the lamp is not reachable (the
    /// first line then warns that it may not show what it says).
    fn lamp_status(&mut self) -> Option<bool> {
        let ran = self.exec(&[&self.cfg.lamp_bin, "status"], 30, None);
        let first = if ran.code == Some(0) {
            first_line(&ran.out)
        } else {
            ""
        };
        if first.contains("NOT reachable") {
            return None;
        }
        match &first[..first.find(',').map_or(0, |at| at + 1)] {
            "on," => Some(true),
            "off," => Some(false),
            _ => None,
        }
    }

    /// The text goes on stdin, never in argv, so it cannot be read as an option, and it is
    /// posted as it is: a `MEDIA:` tag inside it uploads nothing (`--text-only`).
    fn matrix(&mut self, text: &str) {
        let room = std::fs::read(self.cfg.data.join("voice-notes-room"));
        let target = match room {
            Ok(bytes) => format!("matrix:{}", trim(&String::from_utf8_lossy(&bytes))),
            Err(_) => "matrix".to_owned(),
        };
        let argv = [
            self.cfg.matrix_bin.as_str(),
            "-q",
            "--timeout",
            "30",
            "--to",
            &target,
            "--text-only",
            "-",
        ];
        let ran = self.exec(&argv, 45, Some(text));
        if ran.code != Some(0) {
            let msg = format!(
                "iris-matrix-send failed ({}): {}",
                ran.code_text(),
                head(trim(&ran.out), 120)
            );
            self.log(&msg);
        }
    }

    fn announce(&mut self, text: &str) {
        let now_ms = (system_now() * 1000.0) as u64;
        if let Err(err) = announce::write(&self.cfg.data.join("voice-spool"), text, now_ms) {
            self.log(&format!("announce not written: {err}"));
        }
    }

    fn set_corpus_pause(&mut self, on: bool) {
        let file = &self.cfg.pause_file;
        let done = if on {
            file.parent()
                .map_or(Ok(()), std::fs::create_dir_all)
                .and_then(|()| {
                    std::fs::OpenOptions::new()
                        .create(true)
                        .append(true)
                        .open(file)
                        .map(drop)
                })
        } else {
            std::fs::remove_file(file).or_else(|e| {
                if e.kind() == std::io::ErrorKind::NotFound {
                    Ok(())
                } else {
                    Err(e)
                }
            })
        };
        if let Err(err) = done {
            self.log(&format!("corpus pause file: {err}"));
        }
    }

    fn corpus_paused(&self) -> bool {
        self.cfg.pause_file.exists()
    }
}
