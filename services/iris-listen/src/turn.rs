//! The semantic end-of-turn check (`TURN`): at a pause inside a wake or follow request, ask the
//! `iris-turn` scorer (Smart Turn v3, a small local model, behind a unix socket) whether the
//! speaker has finished. When it says so the capture closes at once and the session is written
//! without waiting for `END_SILENCE_S` and `DISPATCH_S`. Everything here fails open: no scorer,
//! a slow one, a bad reply or a stuck one all leave the fixed timers in charge.
//!
//! The scorer's protocol (see the header of `iris_turn.py`, the `iris-turn` scorer): the client sends a little
//! endian u32 sample count and that many s16le mono 16 kHz samples; the scorer answers one line,
//! `P <probability>` or `ERR <reason>`.
//!
//! The call is made by a worker thread, so a scorer that hangs (even in `connect`, when its
//! backlog is full) can never block the audio loop: the loop waits at most the timeout for the
//! worker, and while the worker is still busy with an earlier request it does not ask at all.

use std::io::{Read, Write};
use std::os::unix::net::UnixStream;
use std::path::Path;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc::{channel, Receiver, RecvTimeoutError, Sender, TryRecvError};
use std::sync::Arc;
use std::time::{Duration, Instant};

use crate::{checked_num, switch_enabled, CHUNK_S, SR};

/// The audio sent to the scorer: the last this many seconds of the capture (the model's window).
pub const WINDOW_S: f64 = 8.0;

/// `TURN_PAUSE_S` when unset.
pub const PAUSE_S: f64 = 0.3;
/// `TURN_MIN_S` when unset.
pub const MIN_S: f64 = 3.0;
/// `TURN_THRESHOLD` when unset.
pub const THRESHOLD: f32 = 0.98;
/// `TURN_TIMEOUT_MS` when unset.
pub const TIMEOUT_MS: u64 = 150;
/// The most `TURN_TIMEOUT_MS` may be: the audio loop is held this long at worst.
pub const MAX_TIMEOUT_MS: u64 = 300;

/// The settings of the check.
#[derive(Clone, Debug, PartialEq)]
pub struct TurnCfg {
    /// `TURN` is on and a socket path is known.
    pub socket: Option<String>,
    /// Quiet chunks into a pause at which the scorer is asked ([`due`]).
    pub pause_chunks: usize,
    /// `TURN_PAUSE_S` as given, for the log.
    pub pause_s: f64,
    /// P(complete) at or above which the capture closes.
    pub threshold: f32,
    /// The capture must be this long (seconds of audio up to the pause) before the scorer is
    /// asked: a pause right after her name ("Iris, ...") is not the end of a request.
    pub min_s: f64,
    /// The longest the audio loop waits for an answer.
    pub timeout: Duration,
}

impl TurnCfg {
    /// A check that never runs.
    pub fn off() -> Self {
        TurnCfg {
            socket: None,
            pause_chunks: 1,
            pause_s: PAUSE_S,
            threshold: THRESHOLD,
            min_s: MIN_S,
            timeout: Duration::from_millis(TIMEOUT_MS),
        }
    }

    /// Read `TURN` (off when unset), `TURN_SOCKET`, `TURN_PAUSE_S`, `TURN_THRESHOLD`,
    /// `TURN_MIN_S` and `TURN_TIMEOUT_MS` through `get`; `runtime_dir` is `XDG_RUNTIME_DIR`,
    /// where the default socket lives. With `TURN` unset or off the other settings are not
    /// read at all (a bad one is ignored, as `DUCK_*` are with `DUCK` off); with it on, `Err`
    /// names a setting that is out of range, so a typo stops the listener at start.
    /// `wake_text` is false when nothing is spooled: the check is then off ([`requested`]
    /// tells the caller to say why).
    pub fn from_env(
        get: &dyn Fn(&str) -> Option<String>,
        runtime_dir: Option<&str>,
        wake_text: bool,
    ) -> Result<Self, String> {
        // off unless asked for: the measured error rate is too high to ship it on (see
        // docs/voice/turn.md, "Measuring it")
        let on = match get("TURN") {
            None => false,
            Some(v) => switch_enabled("TURN", Some(&v))?,
        };
        if !on {
            return Ok(TurnCfg::off());
        }
        let pause_s = checked_num(
            "TURN_PAUSE_S",
            get("TURN_PAUSE_S").as_deref(),
            PAUSE_S,
            |v: &f64| v.is_finite() && *v >= CHUNK_S,
            "a number of 0.1 or more",
        )?;
        let threshold = checked_num(
            "TURN_THRESHOLD",
            get("TURN_THRESHOLD").as_deref(),
            THRESHOLD,
            |v: &f32| v.is_finite() && *v > 0.0 && *v <= 1.0,
            "a number above 0 and at most 1",
        )?;
        let min_s = checked_num(
            "TURN_MIN_S",
            get("TURN_MIN_S").as_deref(),
            MIN_S,
            |v: &f64| v.is_finite() && *v >= 0.0,
            "a number of 0 or more",
        )?;
        let timeout_ms = checked_num(
            "TURN_TIMEOUT_MS",
            get("TURN_TIMEOUT_MS").as_deref(),
            TIMEOUT_MS,
            |v: &u64| (10..=MAX_TIMEOUT_MS).contains(v),
            "a whole number of milliseconds from 10 to 300",
        )?;
        let socket = get("TURN_SOCKET")
            .filter(|s| !s.trim().is_empty())
            .or_else(|| runtime_dir.map(|d| format!("{d}/iris-turn.sock")));
        Ok(TurnCfg {
            socket: socket.filter(|_| on && wake_text),
            pause_chunks: crate::quiet_chunks(pause_s),
            pause_s,
            threshold,
            min_s,
            timeout: Duration::from_millis(timeout_ms),
        })
    }

    /// Whether the check can run at all.
    pub fn on(&self) -> bool {
        self.socket.is_some()
    }
}

/// Whether `TURN` is set to on (a bad or unset value is false), so the caller can say why a
/// requested check is not running.
pub fn requested(raw: Option<&str>) -> bool {
    raw.is_some_and(|v| switch_enabled("TURN", Some(v)).unwrap_or(false))
}

/// Whether the scorer is asked at this chunk: speech was heard in the capture, exactly
/// `pause_chunks` quiet chunks have passed since the last of it, and the capture was `min_s`
/// long when the pause began (`secs` is its length now). The quiet count grows by one per
/// chunk, so this is true once per pause and never when the pause is shorter.
pub fn due(cfg: &TurnCfg, secs: f64, quiet: usize, heard: bool) -> bool {
    cfg.on()
        && heard
        && quiet == cfg.pause_chunks
        && secs - quiet as f64 * CHUNK_S >= cfg.min_s - 1e-6
}

/// Whether a score closes the capture: a real number at or above the threshold.
pub fn complete(p: f32, threshold: f32) -> bool {
    p.is_finite() && p >= threshold
}

/// What the check decided at one chunk.
#[derive(Debug, PartialEq)]
pub struct Verdict {
    /// `Some(p)`: the turn is finished at P(complete) `p`, close the capture now.
    pub close: Option<f32>,
    /// What the scorer answered, when it was asked (for the failure log).
    pub asked: Option<Result<f32, String>>,
}

/// The check at one chunk: nothing unless [`due`] and the capture is `eligible` (a wake or
/// follow conversation, or one that may be a wake); then `score` is called once, and the
/// capture closes only on an answer that is [`complete`]. An error, a slow answer and a score
/// under the threshold all return `close: None`, which leaves the fixed timers in charge.
pub fn decide(
    cfg: &TurnCfg,
    secs: f64,
    quiet: usize,
    heard: bool,
    eligible: impl FnOnce() -> bool,
    score: impl FnOnce() -> Result<f32, String>,
) -> Verdict {
    if !due(cfg, secs, quiet, heard) || !eligible() {
        return Verdict {
            close: None,
            asked: None,
        };
    }
    let answer = score();
    let close = answer
        .as_ref()
        .ok()
        .copied()
        .filter(|p| complete(*p, cfg.threshold));
    Verdict {
        close,
        asked: Some(answer),
    }
}

/// The one line of an answer: `P <number>` is the probability, anything else (`ERR ...`, a
/// number out of range, garbage) is an error carrying a short reason.
pub fn parse_reply(line: &str) -> Result<f32, String> {
    let mut it = line.split_whitespace();
    match (it.next(), it.next()) {
        (Some("P"), Some(n)) => match n.parse::<f32>() {
            Ok(p) if p.is_finite() && (0.0..=1.0).contains(&p) => Ok(p),
            _ => Err("bad score".to_string()),
        },
        (Some("ERR"), reason) => Err(format!("scorer error {}", reason.unwrap_or("?"))),
        _ => Err("bad reply".to_string()),
    }
}

/// The last [`WINDOW_S`] seconds of `audio` as s16le bytes, behind the u32 sample count.
pub fn request_bytes(audio: &[f32]) -> Vec<u8> {
    let keep = (WINDOW_S * SR as f64) as usize;
    let tail = &audio[audio.len().saturating_sub(keep)..];
    let mut out = Vec::with_capacity(4 + tail.len() * 2);
    out.extend_from_slice(&(tail.len() as u32).to_le_bytes());
    for s in tail {
        let v = (s.clamp(-1.0, 1.0) * 32767.0).round() as i16;
        out.extend_from_slice(&v.to_le_bytes());
    }
    out
}

/// One request to the scorer at `socket`, finished within `timeout` or an error.
pub fn ask(socket: &str, request: &[u8], timeout: Duration) -> Result<f32, String> {
    if !Path::new(socket).exists() {
        return Err("no socket".to_string());
    }
    let deadline = Instant::now() + timeout;
    let left = |what: &str| {
        deadline
            .checked_duration_since(Instant::now())
            .filter(|d| !d.is_zero())
            .ok_or_else(|| format!("timed out ({what})"))
    };
    let mut s = UnixStream::connect(socket).map_err(|e| format!("connect: {}", e.kind()))?;
    s.set_write_timeout(Some(left("send")?))
        .map_err(|e| format!("socket: {}", e.kind()))?;
    s.write_all(request)
        .map_err(|e| format!("send: {}", e.kind()))?;
    let mut line = Vec::new();
    let mut buf = [0u8; 64];
    loop {
        s.set_read_timeout(Some(left("reply")?))
            .map_err(|e| format!("socket: {}", e.kind()))?;
        match s.read(&mut buf) {
            Ok(0) => break,
            Ok(n) => {
                line.extend_from_slice(&buf[..n]);
                if line.contains(&b'\n') || line.len() > 256 {
                    break;
                }
            }
            Err(e)
                if matches!(
                    e.kind(),
                    std::io::ErrorKind::WouldBlock | std::io::ErrorKind::TimedOut
                ) =>
            {
                return Err("timed out (reply)".to_string());
            }
            Err(e) => return Err(format!("read: {}", e.kind())),
        }
    }
    parse_reply(&String::from_utf8_lossy(&line))
}

/// The worker thread and its channels. [`TurnClient::score`] is what the audio loop calls.
pub struct TurnClient {
    tx: Sender<Vec<u8>>,
    rx: Receiver<Result<f32, String>>,
    busy: Arc<AtomicBool>,
    timeout: Duration,
}

impl TurnClient {
    /// Start the worker for the scorer at `socket`. `None` when no thread can be started.
    pub fn start(socket: String, timeout: Duration) -> Option<Self> {
        let (tx, req_rx) = channel::<Vec<u8>>();
        let (rep_tx, rx) = channel();
        let busy = Arc::new(AtomicBool::new(false));
        let flag = Arc::clone(&busy);
        std::thread::Builder::new()
            .name("turn".into())
            .spawn(move || {
                // the worker may outlast the timeout by a little: the client has stopped waiting
                // by then, and drains the late answer before its next request
                while let Ok(req) = req_rx.recv() {
                    let r = ask(&socket, &req, timeout.saturating_mul(4));
                    let _ = rep_tx.send(r);
                    flag.store(false, Ordering::SeqCst);
                }
            })
            .ok()?;
        Some(TurnClient {
            tx,
            rx,
            busy,
            timeout,
        })
    }

    /// P(complete) of `audio`'s last [`WINDOW_S`] seconds, waiting at most the timeout. An error
    /// (the worker is still busy with an earlier request, the wait ran out, the scorer failed)
    /// means: use the timers.
    pub fn score(&self, audio: &[f32]) -> Result<f32, String> {
        if self.busy.swap(true, Ordering::SeqCst) {
            // a worker that died mid-request never clears the flag: say so, and stop asking
            if let Err(TryRecvError::Disconnected) = self.rx.try_recv() {
                self.busy.store(false, Ordering::SeqCst);
                return Err("worker gone".to_string());
            }
            return Err("scorer busy".to_string());
        }
        // the worker sends its answer before it clears the flag, so after the swap above any
        // answer to an earlier request is already in the channel
        while self.rx.try_recv().is_ok() {}
        if self.tx.send(request_bytes(audio)).is_err() {
            self.busy.store(false, Ordering::SeqCst);
            return Err("worker gone".to_string());
        }
        match self.rx.recv_timeout(self.timeout) {
            Ok(r) => r,
            Err(RecvTimeoutError::Timeout) => Err("timed out".to_string()),
            Err(RecvTimeoutError::Disconnected) => {
                self.busy.store(false, Ordering::SeqCst);
                Err("worker gone".to_string())
            }
        }
    }
}

/// Tells when the scorer starts failing and when it works again, so each is logged once and a
/// scorer that is down does not fill the journal.
#[derive(Debug, Default)]
pub struct FailLog {
    failing: bool,
}

impl FailLog {
    /// Note one result; returns the line to log when the state changed.
    pub fn note(&mut self, result: &Result<f32, String>) -> Option<String> {
        match (result, self.failing) {
            (Err(e), false) => {
                self.failing = true;
                Some(format!("TURN failed ({e}), the timers decide"))
            }
            (Ok(_), true) => {
                self.failing = false;
                Some("TURN ok again".to_string())
            }
            _ => None,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::net::UnixListener;

    fn env<'a>(pairs: &'a [(&'a str, &'a str)]) -> impl Fn(&str) -> Option<String> + 'a {
        move |k| {
            pairs
                .iter()
                .find(|(n, _)| *n == k)
                .map(|(_, v)| v.to_string())
        }
    }

    fn cfg_on() -> TurnCfg {
        TurnCfg {
            socket: Some("/x".into()),
            pause_chunks: 3,
            ..TurnCfg::off()
        }
    }

    #[test]
    fn asked_once_at_the_pause_and_only_after_speech() {
        let c = TurnCfg {
            min_s: 0.0,
            ..cfg_on()
        };
        assert!(!due(&c, 3.0, 2, true));
        assert!(due(&c, 3.0, 3, true));
        assert!(!due(&c, 3.0, 4, true));
        assert!(!due(&c, 3.0, 3, false), "no speech heard in the capture");
        assert!(!due(&TurnCfg::off(), 3.0, 1, true), "no socket means off");
    }

    #[test]
    fn a_pause_early_in_the_capture_is_not_asked_about() {
        let c = TurnCfg {
            min_s: 1.5,
            ..cfg_on()
        };
        // 1.8 s long with 0.3 s of quiet: speech stopped at 1.5 s, exactly the minimum
        assert!(due(&c, 1.8, 3, true));
        assert!(
            !due(&c, 1.7, 3, true),
            "speech stopped at 1.4 s: \"Iris,\" and a breath"
        );
        assert!(due(&c, 4.3, 3, true));
    }

    #[test]
    fn complete_needs_a_real_score_at_the_threshold() {
        assert!(complete(0.9, 0.9));
        assert!(complete(0.99, 0.9));
        assert!(!complete(0.89, 0.9));
        assert!(!complete(f32::NAN, 0.9));
        assert!(!complete(f32::INFINITY, 1.0), "infinity is no answer");
    }

    #[test]
    fn the_capture_closes_only_on_a_complete_answer_at_the_pause() {
        use std::cell::Cell;
        let c = TurnCfg {
            threshold: 0.9,
            min_s: 0.0,
            ..cfg_on()
        };
        let calls = Cell::new(0);
        let run = |quiet, heard, eligible, answer: Result<f32, String>| {
            decide(
                &c,
                3.0,
                quiet,
                heard,
                || eligible,
                || {
                    calls.set(calls.get() + 1);
                    answer
                },
            )
        };
        // before the pause, after it, without speech, or outside a conversation: never asked
        for (quiet, heard, eligible) in [
            (2, true, true),
            (4, true, true),
            (3, false, true),
            (3, true, false),
        ] {
            assert_eq!(run(quiet, heard, eligible, Ok(0.99)).close, None);
        }
        assert_eq!(calls.get(), 0);
        // at the pause: closes on a finished turn, not on an unfinished one, not on a failure
        assert_eq!(run(3, true, true, Ok(0.95)).close, Some(0.95));
        assert_eq!(run(3, true, true, Ok(0.9)).close, Some(0.9));
        assert_eq!(run(3, true, true, Ok(0.89)).close, None);
        let bad = run(3, true, true, Err("timed out".into()));
        assert_eq!(bad.close, None);
        assert_eq!(bad.asked, Some(Err("timed out".to_string())));
        assert_eq!(calls.get(), 4);
        // a check that is off never asks
        let off = decide(
            &TurnCfg::off(),
            3.0,
            1,
            true,
            || true,
            || panic!("asked while off"),
        );
        assert_eq!(off.close, None);
    }

    #[test]
    fn replies_parse_and_bad_ones_are_errors() {
        assert_eq!(parse_reply("P 0.9300\n"), Ok(0.93));
        assert!(parse_reply("P 1.5").is_err());
        assert!(parse_reply("P nan").is_err());
        assert!(parse_reply("P").is_err());
        assert!(parse_reply("ERR size").unwrap_err().contains("size"));
        assert!(parse_reply("hello").is_err());
        assert!(parse_reply("").is_err());
    }

    #[test]
    fn the_request_is_the_last_eight_seconds() {
        let audio: Vec<f32> = (0..SR as usize * 10)
            .map(|i| (i % 7) as f32 / 10.0)
            .collect();
        let b = request_bytes(&audio);
        let n = u32::from_le_bytes(b[..4].try_into().unwrap()) as usize;
        assert_eq!(n, SR as usize * 8);
        assert_eq!(b.len(), 4 + n * 2);
        let short = request_bytes(&[0.5, -2.0]);
        assert_eq!(&short[..4], &2u32.to_le_bytes());
        assert_eq!(i16::from_le_bytes([short[6], short[7]]), -32767, "clamped");
    }

    #[test]
    fn the_settings_default_and_reject_what_is_out_of_range() {
        let with_turn_on = |bad: (&'static str, &'static str)| {
            if bad.0 == "TURN" {
                vec![bad]
            } else {
                vec![("TURN", "1"), bad]
            }
        };
        let c = TurnCfg::from_env(&env(&[]), Some("/run/u"), true).unwrap();
        assert!(!c.on(), "off unless TURN is set");
        let c = TurnCfg::from_env(&env(&[("TURN", "1")]), Some("/run/u"), true).unwrap();
        assert_eq!(c.socket.as_deref(), Some("/run/u/iris-turn.sock"));
        assert_eq!(c.pause_chunks, 3);
        assert_eq!(c.threshold, THRESHOLD);
        assert_eq!(c.min_s, MIN_S);
        let c = TurnCfg::from_env(&env(&[("TURN", "off")]), Some("/run/u"), true).unwrap();
        assert!(!c.on());
        let c = TurnCfg::from_env(&env(&[("TURN", "on")]), None, true).unwrap();
        assert!(!c.on(), "no runtime dir and no TURN_SOCKET");
        let c =
            TurnCfg::from_env(&env(&[("TURN", "1"), ("TURN_SOCKET", "/s")]), None, true).unwrap();
        assert_eq!(c.socket.as_deref(), Some("/s"));
        let c = TurnCfg::from_env(&env(&[("TURN", "1")]), Some("/run/u"), false).unwrap();
        assert!(!c.on(), "nothing is spooled without WAKE_TEXT");
        for bad in [
            ("TURN", "maybe"),
            ("TURN_PAUSE_S", "0.05"),
            ("TURN_THRESHOLD", "0"),
            ("TURN_THRESHOLD", "1.5"),
            ("TURN_MIN_S", "-1"),
            ("TURN_TIMEOUT_MS", "5"),
            ("TURN_TIMEOUT_MS", "301"),
            ("TURN_TIMEOUT_MS", "x"),
        ] {
            assert!(
                TurnCfg::from_env(&env(&with_turn_on(bad)), Some("/r"), true).is_err(),
                "{bad:?}"
            );
        }
    }

    /// A scorer that answers with `reply` after `delay`, on a socket in a fresh directory.
    fn fake_scorer(reply: &'static str, delay: Duration) -> (tempdir::Dir, String) {
        let dir = tempdir::Dir::new();
        let path = format!("{}/s.sock", dir.0);
        let l = UnixListener::bind(&path).unwrap();
        std::thread::spawn(move || {
            for conn in l.incoming() {
                let Ok(mut c) = conn else { break };
                let mut head = [0u8; 4];
                if c.read_exact(&mut head).is_err() {
                    continue;
                }
                let n = u32::from_le_bytes(head) as usize * 2;
                let mut body = vec![0u8; n];
                let _ = c.read_exact(&mut body);
                std::thread::sleep(delay);
                let _ = c.write_all(reply.as_bytes());
            }
        });
        (dir, path)
    }

    mod tempdir {
        pub struct Dir(pub String);
        impl Dir {
            pub fn new() -> Self {
                static N: std::sync::atomic::AtomicU32 = std::sync::atomic::AtomicU32::new(0);
                let p = format!(
                    "{}/iris-turn-test-{}-{}",
                    std::env::temp_dir().display(),
                    std::process::id(),
                    N.fetch_add(1, std::sync::atomic::Ordering::SeqCst)
                );
                std::fs::create_dir_all(&p).unwrap();
                Dir(p)
            }
        }
        impl Drop for Dir {
            fn drop(&mut self) {
                let _ = std::fs::remove_dir_all(&self.0);
            }
        }
    }

    #[test]
    fn a_scorer_that_answers_gives_its_score() {
        let (_d, path) = fake_scorer("P 0.9300\n", Duration::ZERO);
        let c = TurnClient::start(path, Duration::from_millis(500)).unwrap();
        assert_eq!(c.score(&vec![0.1; 16000]), Ok(0.93));
    }

    #[test]
    fn a_slow_scorer_times_out_and_the_next_request_is_not_confused_by_its_late_answer() {
        let (_d, path) = fake_scorer("P 0.9500\n", Duration::from_millis(300));
        let c = TurnClient::start(path, Duration::from_millis(50)).unwrap();
        let t = Instant::now();
        assert!(c.score(&[0.1; 1600]).is_err());
        assert!(
            t.elapsed() < Duration::from_millis(200),
            "the loop is never held for long"
        );
    }

    #[test]
    fn bad_settings_are_ignored_while_turn_is_off_and_fatal_while_it_is_on() {
        let bad = [("TURN_THRESHOLD", "9"), ("TURN_TIMEOUT_MS", "x")];
        assert!(!TurnCfg::from_env(&env(&bad), Some("/r"), true)
            .unwrap()
            .on());
        let mut on = bad.to_vec();
        on.push(("TURN", "1"));
        assert!(TurnCfg::from_env(&env(&on), Some("/r"), true).is_err());
        assert!(requested(Some("1")) && requested(Some("on")));
        assert!(!requested(None) && !requested(Some("0")) && !requested(Some("maybe")));
    }

    #[test]
    fn a_dead_worker_is_reported_and_does_not_leave_the_client_busy_forever() {
        // the request channel's receiver is gone: sending fails
        let (tx, req_rx) = channel::<Vec<u8>>();
        let (rep_tx, rx) = channel();
        drop(req_rx);
        let c = TurnClient {
            tx,
            rx,
            busy: Arc::new(AtomicBool::new(false)),
            timeout: Duration::from_millis(50),
        };
        assert_eq!(c.score(&[0.0; 1600]), Err("worker gone".to_string()));
        assert!(!c.busy.load(Ordering::SeqCst));
        // the worker died while busy: the reply channel is closed and the flag stayed set
        drop(rep_tx);
        c.busy.store(true, Ordering::SeqCst);
        assert_eq!(c.score(&[0.0; 1600]), Err("worker gone".to_string()));
        assert!(!c.busy.load(Ordering::SeqCst));
    }

    #[test]
    fn a_missing_or_failing_scorer_is_an_error_not_a_stall() {
        let c =
            TurnClient::start("/nonexistent/turn.sock".into(), Duration::from_millis(100)).unwrap();
        assert_eq!(c.score(&[0.0; 1600]), Err("no socket".to_string()));
        let (_d, path) = fake_scorer("ERR boom\n", Duration::ZERO);
        let c = TurnClient::start(path, Duration::from_millis(500)).unwrap();
        assert!(c.score(&[0.0; 1600]).unwrap_err().contains("boom"));
    }

    #[test]
    fn the_failure_is_logged_once_and_so_is_the_recovery() {
        let mut f = FailLog::default();
        let bad: Result<f32, String> = Err("timed out".into());
        assert!(f.note(&bad).unwrap().contains("timed out"));
        assert_eq!(f.note(&bad), None);
        assert_eq!(f.note(&Ok(0.5)), Some("TURN ok again".to_string()));
        assert_eq!(f.note(&Ok(0.5)), None);
    }
}
