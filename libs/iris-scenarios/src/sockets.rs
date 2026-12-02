//! The two fake unix-socket servers: the speech server and the voiceprint scorer.
//!
//! **Speech** (`IRIS_TTS_SOCKET`): the relay sends one line `{"text": ..., "out": <wav>}` and
//! reads one line back, `{"ok": true}` after the server wrote the wav. The fake writes a small
//! silent wav at `out` (only under `/dev/shm/iris-say-` or the sandbox, so a stray path is
//! never written), remembers which text each wav holds so that the player shim can say what was
//! played, and records the request on the lane `tts`. A script can make it refuse, stay
//! silent or hang, once or always, depending on the text.
//!
//! **Voiceprint** (`IRIS_VOICEPRINT_SOCKET`): the relay sends one line, the path of a
//! recording, and reads one line back, a score. The fake answers the scripted scores in turn
//! (the last one repeats): a number, `none` (close without an answer), `hang`, or any other
//! text sent as it is. Every request is recorded on the lane `voiceprint`.

use std::collections::HashMap;
use std::io::{BufRead, BufReader, Write};
use std::os::unix::net::{UnixListener, UnixStream};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex, PoisonError};
use std::thread::{self, JoinHandle};
use std::time::Duration;

use serde_json::{json, Value};

use crate::error::{with_context, Result};
use crate::jv::{arr, as_obj, opt_bool, opt_str, opt_u64, unknown_keys};
use crate::normalise::Normaliser;
use crate::recorder::Recorder;

/// How long a connection may take to send its request line.
const READ_TIMEOUT: Duration = Duration::from_secs(10);
/// The pause between accept attempts.
const SLICE: Duration = Duration::from_millis(5);
/// A silent 16 kHz mono wav of 0.1 s: a header and 1600 zero samples.
pub fn silent_wav() -> Vec<u8> {
    let samples = 1600u32;
    let data = samples * 2;
    let mut wav = Vec::with_capacity(44 + data as usize);
    wav.extend_from_slice(b"RIFF");
    wav.extend_from_slice(&(36 + data).to_le_bytes());
    wav.extend_from_slice(b"WAVEfmt ");
    wav.extend_from_slice(&16u32.to_le_bytes());
    wav.extend_from_slice(&1u16.to_le_bytes());
    wav.extend_from_slice(&1u16.to_le_bytes());
    wav.extend_from_slice(&16_000u32.to_le_bytes());
    wav.extend_from_slice(&32_000u32.to_le_bytes());
    wav.extend_from_slice(&2u16.to_le_bytes());
    wav.extend_from_slice(&16u16.to_le_bytes());
    wav.extend_from_slice(b"data");
    wav.extend_from_slice(&data.to_le_bytes());
    wav.resize(44 + data as usize, 0);
    wav
}

/// A function that serves one connection.
pub type ConnHandler = Arc<dyn Fn(UnixStream) + Send + Sync>;

/// A connection handler that calls `method` on `fake` for every connection.
pub fn conn_handler_for<T: Send + Sync + 'static>(
    fake: &Arc<T>,
    method: fn(&T, UnixStream),
) -> ConnHandler {
    let fake = Arc::clone(fake);
    Arc::new(move |stream| method(&fake, stream))
}

/// A listening unix socket. Dropping it stops it and removes the socket file.
pub struct UnixServer {
    path: PathBuf,
    stop: Arc<AtomicBool>,
    accept: Option<JoinHandle<()>>,
}

impl UnixServer {
    /// Listen on `path` and serve every connection with `handler`, on its own thread.
    pub fn start(path: &Path, handler: ConnHandler) -> Result<UnixServer> {
        let listener = with_context(
            UnixListener::bind(path),
            format!("binding {}", path.display()),
        )?;
        with_context(listener.set_nonblocking(true), "configuring a fake socket")?;
        let stop = Arc::new(AtomicBool::new(false));
        let flag = Arc::clone(&stop);
        let accept = thread::spawn(move || {
            while !flag.load(Ordering::SeqCst) {
                match listener.accept() {
                    Ok((stream, _)) => {
                        let handler = Arc::clone(&handler);
                        thread::spawn(move || {
                            if stream.set_nonblocking(false).is_ok() {
                                handler(stream);
                            }
                        });
                    }
                    Err(_) => thread::sleep(SLICE),
                }
            }
        });
        Ok(UnixServer {
            path: path.to_path_buf(),
            stop,
            accept: Some(accept),
        })
    }

    /// Stop accepting and remove the socket file.
    pub fn stop(&mut self) {
        self.stop.store(true, Ordering::SeqCst);
        if let Some(handle) = self.accept.take() {
            let _ = handle.join();
        }
        let _ = std::fs::remove_file(&self.path);
    }
}

impl Drop for UnixServer {
    fn drop(&mut self) {
        self.stop();
    }
}

/// Read one line (without its newline) from `stream`, or `None` when it closes first.
pub fn read_one_line(stream: &UnixStream) -> Option<String> {
    stream.set_read_timeout(Some(READ_TIMEOUT)).ok()?;
    let mut line = String::new();
    let n = BufReader::new(stream).read_line(&mut line).ok()?;
    (n > 0).then(|| line.trim_end().to_string())
}

/// What the speech fake does with a request.
#[derive(Clone, Copy, Debug, PartialEq)]
pub enum SpeechMode {
    /// Write the wav and say `{"ok": true}`.
    Ok,
    /// Say `{"ok": false, "error": ...}`.
    Refuse,
    /// Close without a word.
    Silent,
    /// Wait, then close without a word.
    Hang,
}

/// One speech rule: requests whose text holds `matching` get `mode`.
#[derive(Clone, Debug)]
pub struct SpeechRule {
    /// Text the request must contain; `None` takes any request.
    pub matching: Option<String>,
    /// What to do.
    pub mode: SpeechMode,
    /// Milliseconds to wait before answering.
    pub delay_ms: u64,
    /// How many requests the rule takes (all when `None`).
    pub times: Option<u64>,
}

/// The speech fake's script.
#[derive(Clone, Debug, Default)]
pub struct SpeechScript {
    /// The socket is not created at all (the relay falls back to its synthesiser binary).
    pub absent: bool,
    /// The rules, tried in order; no rule left means [`SpeechMode::Ok`].
    pub rules: Vec<SpeechRule>,
}

impl SpeechScript {
    /// Read the script from its JSON.
    pub fn parse(value: &Value) -> Result<SpeechScript> {
        let o = as_obj(value, "tts")?;
        unknown_keys(o, &["absent", "rules"], "tts")?;
        let rules = arr(o, "rules")?
            .iter()
            .map(|r| {
                let r = as_obj(r, "tts rule")?;
                unknown_keys(r, &["match", "mode", "delay_ms", "times"], "tts rule")?;
                let mode = match opt_str(r, "mode")?.as_deref().unwrap_or("ok") {
                    "ok" => SpeechMode::Ok,
                    "refuse" => SpeechMode::Refuse,
                    "silent" => SpeechMode::Silent,
                    "hang" => SpeechMode::Hang,
                    other => {
                        return Err(crate::error::Error::new(format!(
                            "tts rule: unknown mode `{other}`"
                        )))
                    }
                };
                Ok(SpeechRule {
                    matching: opt_str(r, "match")?,
                    mode,
                    delay_ms: opt_u64(r, "delay_ms")?.unwrap_or(0),
                    times: opt_u64(r, "times")?,
                })
            })
            .collect::<Result<Vec<_>>>()?;
        Ok(SpeechScript {
            absent: opt_bool(o, "absent")?.unwrap_or(false),
            rules,
        })
    }
}

/// The text each synthesised wav holds, so the player shim can say what it played.
#[derive(Default)]
pub struct SpeechMap {
    texts: Mutex<HashMap<String, String>>,
}

impl SpeechMap {
    /// Remember that `wav` holds `text`.
    pub fn remember(&self, wav: &str, text: &str) {
        self.texts
            .lock()
            .unwrap_or_else(PoisonError::into_inner)
            .insert(wav.to_string(), text.to_string());
    }

    /// The text of `wav`, if it was synthesised here.
    pub fn text_of(&self, wav: &str) -> Option<String> {
        self.texts
            .lock()
            .unwrap_or_else(PoisonError::into_inner)
            .get(wav)
            .cloned()
    }
}

/// The speech fake's state.
pub struct Speech {
    script: SpeechScript,
    used: Mutex<Vec<u64>>,
    /// Which text each wav holds.
    pub map: Arc<SpeechMap>,
    recorder: Arc<Recorder>,
    norm: Normaliser,
    root: PathBuf,
}

impl Speech {
    /// A speech fake for the sandbox at `root`.
    pub fn new(
        script: SpeechScript,
        map: Arc<SpeechMap>,
        recorder: Arc<Recorder>,
        norm: Normaliser,
        root: &Path,
    ) -> Arc<Speech> {
        let n = script.rules.len();
        Arc::new(Speech {
            script,
            used: Mutex::new(vec![0; n]),
            map,
            recorder,
            norm,
            root: root.to_path_buf(),
        })
    }

    /// The connection handler for a [`UnixServer`].
    pub fn handler(self: &Arc<Self>) -> ConnHandler {
        conn_handler_for(self, Self::serve)
    }

    fn rule_for(&self, text: &str) -> Option<SpeechRule> {
        let mut used = self.used.lock().unwrap_or_else(PoisonError::into_inner);
        for (i, rule) in self.script.rules.iter().enumerate() {
            let applies = rule.matching.as_ref().is_none_or(|m| text.contains(m))
                && rule.times.is_none_or(|t| used[i] < t);
            if applies {
                used[i] += 1;
                return Some(rule.clone());
            }
        }
        None
    }

    /// May a wav be written at `out`? Only where the relay puts its own and in the sandbox.
    fn writable(&self, out: &str) -> bool {
        out.starts_with("/dev/shm/iris-say-") || Path::new(out).starts_with(&self.root)
    }

    fn serve(&self, mut stream: UnixStream) {
        let Some(line) = read_one_line(&stream) else {
            return;
        };
        let request: Value = serde_json::from_str(&line).unwrap_or(Value::Null);
        let text = request["text"].as_str().unwrap_or("").to_string();
        let out = request["out"].as_str().unwrap_or("").to_string();
        let (mode, delay) = self
            .rule_for(&text)
            .map_or((SpeechMode::Ok, 0), |r| (r.mode, r.delay_ms));
        let result = match mode {
            SpeechMode::Ok => "ok",
            SpeechMode::Refuse => "refused",
            SpeechMode::Silent => "silent",
            SpeechMode::Hang => "hang",
        };
        self.recorder.push(
            "tts",
            json!({"via": "socket", "text": self.norm.text(&text), "result": result}),
        );
        thread::sleep(Duration::from_millis(delay));
        match mode {
            SpeechMode::Ok if self.writable(&out) => {
                self.map.remember(&out, &text);
                let _ = std::fs::write(&out, silent_wav());
                let _ = stream.write_all(b"{\"ok\": true}\n");
            }
            SpeechMode::Ok | SpeechMode::Refuse => {
                let _ = stream.write_all(b"{\"ok\": false, \"error\": \"scripted refusal\"}\n");
            }
            SpeechMode::Silent => {}
            SpeechMode::Hang => thread::sleep(Duration::from_secs(40)),
        }
    }
}

/// The voiceprint fake's script.
#[derive(Clone, Debug, Default)]
pub struct VoiceprintScript {
    /// The socket is not created at all.
    pub absent: bool,
    /// The answers in turn: a number, `none`, `hang`, or a line sent as it is. The last repeats.
    pub scores: Vec<String>,
}

impl VoiceprintScript {
    /// Read the script from its JSON.
    pub fn parse(value: &Value) -> Result<VoiceprintScript> {
        let o = as_obj(value, "voiceprint")?;
        unknown_keys(o, &["absent", "scores"], "voiceprint")?;
        let scores = arr(o, "scores")?
            .iter()
            .map(|v| match v {
                Value::String(s) => s.clone(),
                other => other.to_string(),
            })
            .collect();
        Ok(VoiceprintScript {
            absent: opt_bool(o, "absent")?.unwrap_or(false),
            scores,
        })
    }
}

/// The voiceprint fake's state.
pub struct Voiceprint {
    script: VoiceprintScript,
    calls: Mutex<usize>,
    recorder: Arc<Recorder>,
}

impl Voiceprint {
    /// A scorer answering from `script`.
    pub fn new(script: VoiceprintScript, recorder: Arc<Recorder>) -> Arc<Voiceprint> {
        Arc::new(Voiceprint {
            script,
            calls: Mutex::new(0),
            recorder,
        })
    }

    /// The connection handler for a [`UnixServer`].
    pub fn handler(self: &Arc<Self>) -> ConnHandler {
        conn_handler_for(self, Self::serve)
    }

    fn serve(&self, mut stream: UnixStream) {
        let Some(path) = read_one_line(&stream) else {
            return;
        };
        let call = {
            let mut calls = self.calls.lock().unwrap_or_else(PoisonError::into_inner);
            *calls += 1;
            *calls - 1
        };
        let answer = self
            .script
            .scores
            .get(call)
            .or(self.script.scores.last())
            .cloned()
            .unwrap_or_else(|| "0.99".to_string());
        let name = Path::new(&path)
            .file_name()
            .map_or(String::new(), |n| n.to_string_lossy().into_owned());
        self.recorder.push(
            "voiceprint",
            json!({"scored": name, "exists": Path::new(&path).is_file(), "answer": answer}),
        );
        match answer.as_str() {
            "none" => {}
            "hang" => thread::sleep(Duration::from_millis(1500)),
            line => {
                let _ = stream.write_all(format!("{line}\n").as_bytes());
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use iris_core::scratch::Scratch;
    use std::io::Read;

    fn ask(path: &Path, line: &str) -> String {
        let mut conn = UnixStream::connect(path).unwrap();
        conn.write_all(format!("{line}\n").as_bytes()).unwrap();
        let mut answer = String::new();
        conn.read_to_string(&mut answer).unwrap();
        answer
    }

    #[test]
    fn the_wav_is_a_whole_riff_file() {
        let wav = silent_wav();
        assert_eq!(&wav[..4], b"RIFF");
        assert_eq!(&wav[8..12], b"WAVE");
        assert_eq!(wav.len(), 44 + 3200);
    }

    #[test]
    fn speech_writes_the_wav_and_remembers_its_text() {
        let dir = Scratch::new("sock-speech").unwrap();
        let rec = Recorder::new();
        let map = Arc::new(SpeechMap::default());
        let norm = Normaliser::new(dir.path());
        let speech = Speech::new(
            SpeechScript::default(),
            Arc::clone(&map),
            Arc::clone(&rec),
            norm,
            dir.path(),
        );
        let sock = dir.join("tts.sock");
        let _server = UnixServer::start(&sock, speech.handler()).unwrap();
        let wav = dir.join("a.wav");
        let request = json!({"text": "Hello there.", "out": wav.to_string_lossy()}).to_string();
        assert_eq!(ask(&sock, &request), "{\"ok\": true}\n");
        assert!(wav.is_file());
        assert_eq!(
            map.text_of(&wav.to_string_lossy()).as_deref(),
            Some("Hello there.")
        );
        assert!(rec.events()[0].line().contains("socket"));
    }

    #[test]
    fn speech_refuses_a_path_outside_the_sandbox_and_follows_its_rules() {
        let dir = Scratch::new("sock-speech2").unwrap();
        let rec = Recorder::new();
        let script =
            SpeechScript::parse(&json!({"rules": [{"match": "bad", "mode": "refuse"}]})).unwrap();
        let speech = Speech::new(
            script,
            Arc::new(SpeechMap::default()),
            rec,
            Normaliser::new(dir.path()),
            dir.path(),
        );
        let sock = dir.join("tts.sock");
        let _server = UnixServer::start(&sock, speech.handler()).unwrap();
        let elsewhere = json!({"text": "fine", "out": "/home/someone/x.wav"}).to_string();
        assert!(ask(&sock, &elsewhere).contains("\"ok\": false"));
        let inside = dir.join("b.wav");
        let refused = json!({"text": "bad text", "out": inside.to_string_lossy()}).to_string();
        assert!(ask(&sock, &refused).contains("\"ok\": false"));
        assert!(!inside.exists());
    }

    #[test]
    fn the_scorer_answers_its_scores_in_turn_and_repeats_the_last() {
        let dir = Scratch::new("sock-vp").unwrap();
        let script = VoiceprintScript::parse(&json!({"scores": [0.05, "none", "0.9"]})).unwrap();
        let vp = Voiceprint::new(script, Recorder::new());
        let sock = dir.join("vp.sock");
        let _server = UnixServer::start(&sock, vp.handler()).unwrap();
        assert_eq!(ask(&sock, "/x/a.wav"), "0.05\n");
        assert_eq!(ask(&sock, "/x/a.wav"), "");
        assert_eq!(ask(&sock, "/x/a.wav"), "0.9\n");
        assert_eq!(ask(&sock, "/x/a.wav"), "0.9\n");
    }
}
