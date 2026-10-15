//! iris-listen: the voice edge of the desk assistant. Reads the microphone stream,
//! transcribes each utterance, wakes on "Iris" (or "Friday", only at the start of an
//! utterance) and writes finished voice sessions to a spool directory for `iris-voice-relay`.
//!
//! Usage:
//! `pw-record --raw --rate 16000 --channels 1 --format s16 - | iris-listen <kws-dir> <keywords.txt> <parakeet-dir>`
//!
//! stdin is s16le mono 16 kHz. Prints one line per event on stdout.
//!
//! Two detectors run side by side. The keyword spotter (`<kws-dir>`, `<keywords.txt>`) is
//! always built and fed every chunk that does not start a loud capture; a keyword hit
//! starts a capture tagged `HEARD`. With `WAKE_TEXT` (the production setting, which
//! implies `LISTEN_ALL`) a chunk louder than the noise floor + 15 dB starts a capture
//! instead and is not fed to the spotter. Either way the capture is transcribed; without
//! `WAKE_TEXT` that only logs the transcript (a debug mode), with it the transcript decides:
//! a wake phrase opens a session; speech without one is a follow-up when it comes inside
//! the window a wake (or the relay's `.arm`) opened, or is the next phrase of a wake or
//! follow session that has not been written out yet; a short media command with no wake
//! phrase and no such session ("stop the song") is spooled alone as `heard`; anything else
//! is dropped.
//!
//! Environment variables (all optional; "set" means present with any value):
//!
//! | Variable | Default | Meaning |
//! |---|---|---|
//! | `WAKE_TEXT` | unset | Wake on the transcript instead of the keyword spotter. An utterance without a wake phrase is dropped, unless it is a follow-up (inside an open window, or the next phrase of a wake or follow session still open) or a lone media command (`heard`, below). Implies `LISTEN_ALL`. |
//! | `LISTEN_ALL` | unset | Debug: also transcribe any loud sound, no wake word needed. |
//! | `LEVELS` | unset | Print a per-second sound level line when it is above the noise floor. |
//! | `LISTEN_DEBUG` | unset | Print partial barge-in transcripts and spotter timestamps. |
//! | `WAKE_DEBUG` | unset | Also print the transcript of utterances without a wake phrase. |
//! | `EMPTY_DIR` | unset | Debug: keep utterances that transcribed to nothing in this directory. |
//! | `SAVE_DIR` | unset | Keep audio and transcript of every utterance that woke Iris and of the follow-ups in his own wake or follow conversation (the command after a bare wake, the rest of a long request), for training a wake-word model. Speech heard only in the relay's answer window, lone media commands (`heard`) and everything dropped are never saved. |
//! | `SPOOL_DIR` | unset | Write each finished session here as `<ms>.wav` then `<ms>.json` (`text`, `audio`, `origin`: `wake`, `follow`, `armed` or `heard`); also holds the `.arm`, `.speaking` and `.barge` control files. |
//! | `ACK_WAV` | unset | A short clip, or a directory of clips, played after a bare wake phrase. Needs `ACK_SINK` too. |
//! | `ACK_SINK` | unset | PipeWire sink the acknowledgement clip is played on. |
//! | `ACK_DEAF_S` | `0.4` | Seconds the mic ignores sound after the acknowledgement clip ends. |
//! | `ARM_S` | `15.0` | Answer window in seconds after the relay touches `.arm`, in which speech needs no wake word. A short media command in it is still spooled alone as `heard`. If his own wake or follow window is already open, `.arm` only lengthens it (to this many seconds from the touch, if later) and it stays a follow window, so his follow-up keeps its `follow` origin. |
//! | `DISPATCH_S` | `1.5` | Seconds after the end of a session's last utterance at which it is written to the spool, never while he is still talking. Until then, speech without a wake phrase joins a wake or follow session even after its window has ended (see `SESSION_MAX_S`). |
//! | `FOLLOW_S` | `8.0` | Seconds after a wake phrase (bare or with a command) in which speech needs no wake word; speech in that window after a dispatch starts a new session. Only a wake phrase or `.arm` opens or extends the window; a follow-up does not, so background speech cannot keep it open. Nothing is a follow-up before the first wake or arm. |
//! | `SESSION_MAX_S` | `30.0` | Most seconds of audio a wake or follow session may hold and still take more speech without a wake phrase after its window has ended, so the end of a long request is not cut off while the session waits for `DISPATCH_S`. A session that holds this much stops joining (further speech is routed as if no session were open) and is written out as usual; a session opened only by the answer window never joins this way. `0` turns it off. |
//! | `HEARD_MAX_WORDS` | `6` | Most words in a lone media command that needs no wake word (see `heard` below). |
//! | `HEARD_MAX_S` | `4.0` | Longest audio in seconds of such a media command. |
//! | `VAD_MODEL` | unset | Path to `silero_vad.onnx`. When set, the Silero VAD decides whether he is still speaking; otherwise a dB threshold above the noise floor does. |
//! | `END_SILENCE_S` | `0.6` with `VAD_MODEL`, else `0.8` | Seconds without speech that end an utterance. |
//! | `MAX_UTTERANCE_S` | `20.0` | Longest single utterance in seconds. |
//! | `KWS_THRESHOLD` | `0.25` (sherpa-onnx) | Keyword spotter trigger threshold. |
//! | `KWS_SCORE` | `1.0` (sherpa-onnx) | Keyword spotter boosting score. |
//!
//! Event lines on stdout (all start with `t=<seconds>` except `READY`, `VAD`, `LISTENING`,
//! `EOF` and `dbg`): `READY` (once, with the spotter settings), `LISTENING` (after each
//! capture), `EOF`, `WAKE` (a wake phrase, with or without a command, or a spotter keyword
//! hit), `COMMAND` (speech without a wake phrase that joined or opened a session), `SESSION`
//! (a session written to the spool, ending ` origin=wake|follow|armed`, or `SESSION empty
//! (wake only)` for a bare wake or an answer window nobody spoke in), `ARMED` (the relay
//! touched `.arm`; `ARMED (answer without wake word)` when that opened the answer window,
//! `ARMED (follow window kept ...)` when his own wake or follow window was open and only got
//! longer), `BARGE-IN`, `NOTHING after wake`, `ignored` (no wake phrase, no window or session
//! for it, and not a media command; or with `VAD_MODEL` no speech in the capture, which is not
//! even transcribed), `sound` (`LEVELS`), `dbg` (`LISTEN_DEBUG`), `VAD` (once at start when
//! `VAD_MODEL` loaded).
//! `HEARD` has two shapes. With `WAKE_TEXT` it is a lone media command with no wake phrase,
//! written to the spool at once as its own session and logged like a `SESSION` line, ending
//! ` origin=heard`; it plays no ack and does not touch any window. With `WAKE_TEXT` unset,
//! `HEARD` and `SPEECH` are the utterances (after a keyword hit and after a loud sound).
//!
//! A lone media command (`heard`): an utterance with no wake phrase, outside any wake or
//! follow window and with no wake or follow session open (or inside only the relay's answer
//! window), of at most `HEARD_MAX_WORDS` words and `HEARD_MAX_S` seconds that holds one of
//! `song songs music track spotify player playback volume louder quieter softer`. Inside a
//! wake or follow window, or while a wake or follow session is open, the same words are an
//! ordinary follow-up.
//!
//! Control files in `SPOOL_DIR`: the relay creates `.arm` to open the answer window (this
//! program deletes it), keeps `.speaking` while Iris talks, and this program creates
//! `.barge` when her name (`iris` anywhere, or `friday` as a wake at the start of the utterance
//! as in "Friday, stop") or a stop word (`stop wait quiet enough cancel pause`) is heard during
//! that time so the relay stops talking. Other speech, including the looser wake sound-alikes
//! and a TV ("see you Friday"), does not interrupt her.

use anyhow::{anyhow, bail, Result};
use iris_listen::{
    barge_words, db, now_ms, pick_ack, quiet_chunks, route_utterance, session_due, session_origin,
    skip_decode, spool_body, wav_bytes, Endpoint, OpenSession, Origin, Route, RouteLimits, Window,
    SR,
};
use sherpa_onnx::{
    KeywordSpotter, KeywordSpotterConfig, OfflineRecognizer, OfflineRecognizerConfig,
    OfflineTransducerModelConfig, OnlineStream, SileroVadModelConfig, VadModelConfig,
    VoiceActivityDetector,
};
use std::collections::VecDeque;
use std::io::{Read, Write};
use std::path::Path;
use std::process::{Command, Stdio};
use std::time::Instant;

/// Samples per read: 100 ms of audio.
const CHUNK: usize = 1600;
/// Seconds of audio kept in the ring buffer for the spotter's tail and the capture lead-in.
const RING_S: usize = 2;

/// Settings read once from the environment at start.
struct Config {
    wake_text: bool,
    all: bool,
    levels: bool,
    debug: bool,
    wake_debug: bool,
    empty_dir: Option<String>,
    save_dir: Option<String>,
    spool_dir: Option<String>,
    arm_file: Option<String>,
    speaking_file: Option<String>,
    barge_file: Option<String>,
    ack: Option<(String, String)>,
    ack_deaf: f64,
    arm_s: f64,
    follow_s: f64,
    dispatch_s: f64,
    /// How speech without a wake phrase is routed: the `heard` limits and `SESSION_MAX_S`.
    limits: RouteLimits,
    vad_model: Option<String>,
    /// Quiet chunks that end an utterance.
    end_quiet: usize,
    max_s: f32,
}

/// The commands and audio of the session that is open: opened by a wake phrase, by speech
/// in a follow or answer window, or by the relay's `.arm`, and written out `DISPATCH_S` after
/// its last utterance (held back while he is still talking).
#[derive(Default)]
struct Session {
    texts: Vec<String>,
    audio: Vec<f32>,
    /// Audio time at which the last command ended.
    last_end: f64,
    /// Some utterance in the session held a wake phrase.
    woke: bool,
    /// Opened by speech in the follow window of an earlier wake or follow session.
    opened_in_follow: bool,
}

impl Session {
    /// Add a command and its audio; `now` is when the utterance ended.
    fn push(&mut self, text: String, audio: &[f32], now: f64) {
        self.texts.push(text);
        self.audio.extend_from_slice(audio);
        self.last_end = now;
    }

    /// True once the session holds a command (a bare wake or an answer window does not).
    fn has_text(&self) -> bool {
        self.texts.iter().any(|t| !t.trim().is_empty())
    }

    /// What the router needs to know about this session.
    fn view(&self) -> OpenSession {
        OpenSession {
            woke: self.woke,
            opened_in_follow: self.opened_in_follow,
            audio_s: self.audio.len() as f64 / SR as f64,
        }
    }
}

/// Accumulates one second of chunks for the `LEVELS` debug line.
#[derive(Default)]
struct Meter {
    rms: f64,
    peak: f32,
    n: usize,
}

/// Print one event line on stdout and flush, so the unit's journal sees it at once.
fn log_event(line: &str) {
    let mut out = std::io::stdout().lock();
    let _ = writeln!(out, "{line}");
    let _ = out.flush();
}

/// A numeric environment variable, or `default` when unset or unparsable.
fn env_num<T: std::str::FromStr>(key: &str, default: T) -> T {
    std::env::var(key)
        .ok()
        .and_then(|v| v.parse().ok())
        .unwrap_or(default)
}

/// A control file path inside the spool directory, when there is one.
fn spool_file(spool_dir: &Option<String>, name: &str) -> Option<String> {
    spool_dir.as_ref().map(|d| format!("{d}/{name}"))
}

/// Read every setting from the environment and create the output directories.
fn load_config() -> Result<Config> {
    let wake_text = std::env::var("WAKE_TEXT").is_ok();
    let spool_dir = std::env::var("SPOOL_DIR").ok();
    let save_dir = std::env::var("SAVE_DIR").ok();
    if let Some(d) = &spool_dir {
        std::fs::create_dir_all(d)?;
    }
    if let Some(d) = &save_dir {
        std::fs::create_dir_all(d)?;
    }
    let vad_model = std::env::var("VAD_MODEL").ok();
    let end_silence = env_num("END_SILENCE_S", if vad_model.is_some() { 0.6 } else { 0.8 });
    Ok(Config {
        wake_text,
        all: wake_text || std::env::var("LISTEN_ALL").is_ok(),
        levels: std::env::var("LEVELS").is_ok(),
        debug: std::env::var("LISTEN_DEBUG").is_ok(),
        wake_debug: std::env::var("WAKE_DEBUG").is_ok(),
        empty_dir: std::env::var("EMPTY_DIR").ok(),
        arm_file: spool_file(&spool_dir, ".arm"),
        speaking_file: spool_file(&spool_dir, ".speaking"),
        barge_file: spool_file(&spool_dir, ".barge"),
        ack: std::env::var("ACK_WAV")
            .ok()
            .zip(std::env::var("ACK_SINK").ok()),
        ack_deaf: env_num("ACK_DEAF_S", 0.4),
        arm_s: env_num("ARM_S", 15.0),
        follow_s: env_num("FOLLOW_S", 8.0),
        dispatch_s: env_num("DISPATCH_S", 1.5),
        limits: RouteLimits {
            heard_max_words: env_num("HEARD_MAX_WORDS", 6),
            heard_max_s: env_num("HEARD_MAX_S", 4.0),
            session_max_s: env_num("SESSION_MAX_S", 30.0),
        },
        end_quiet: quiet_chunks(end_silence),
        vad_model,
        max_s: env_num("MAX_UTTERANCE_S", 20.0),
        save_dir,
        spool_dir,
    })
}

/// Build the keyword spotter and the `READY` line that reports its settings.
fn build_spotter(dir: &str, keywords: &str) -> Result<(KeywordSpotter, String)> {
    let mut kc = KeywordSpotterConfig::default();
    let model = |name: &str| Some(format!("{dir}/{name}-epoch-12-avg-2-chunk-16-left-64.onnx"));
    kc.model_config.transducer.encoder = model("encoder");
    kc.model_config.transducer.decoder = model("decoder");
    kc.model_config.transducer.joiner = model("joiner");
    kc.model_config.tokens = Some(format!("{dir}/tokens.txt"));
    kc.model_config.num_threads = 1;
    kc.model_config.provider = Some("cpu".into());
    kc.keywords_file = Some(keywords.to_string());
    if let Ok(v) = std::env::var("KWS_THRESHOLD") {
        kc.keywords_threshold = v.parse()?;
    }
    if let Ok(v) = std::env::var("KWS_SCORE") {
        kc.keywords_score = v.parse()?;
    }
    let ready = format!(
        "READY threshold={} score={}",
        kc.keywords_threshold, kc.keywords_score
    );
    let kws =
        KeywordSpotter::create(&kc).ok_or_else(|| anyhow!("KeywordSpotter::create failed"))?;
    Ok((kws, ready))
}

/// Build the offline Parakeet recognizer from the int8 model files in `dir`.
fn build_recognizer(dir: &str) -> Result<OfflineRecognizer> {
    let mut rc = OfflineRecognizerConfig::default();
    rc.model_config.num_threads = 4;
    rc.model_config.provider = Some("cpu".into());
    rc.model_config.transducer = OfflineTransducerModelConfig {
        encoder: Some(format!("{dir}/encoder.int8.onnx")),
        decoder: Some(format!("{dir}/decoder.int8.onnx")),
        joiner: Some(format!("{dir}/joiner.int8.onnx")),
    };
    rc.model_config.tokens = Some(format!("{dir}/tokens.txt"));
    rc.model_config.model_type = Some("nemo_transducer".into());
    OfflineRecognizer::create(&rc).ok_or_else(|| anyhow!("OfflineRecognizer::create failed"))
}

/// Build the Silero voice activity detector from `model`. It is only asked whether speech
/// is going on right now, so the silence hold is short and the end-of-utterance wait is
/// counted by the listener (`END_SILENCE_S`).
fn build_vad(model: &str) -> Result<VoiceActivityDetector> {
    let vc = VadModelConfig {
        silero_vad: SileroVadModelConfig {
            model: Some(model.to_string()),
            threshold: 0.5,
            min_silence_duration: 0.1,
            min_speech_duration: 0.1,
            window_size: 512,
            max_speech_duration: 60.0,
        },
        sample_rate: SR,
        num_threads: 1,
        provider: Some("cpu".into()),
        debug: false,
        ..Default::default()
    };
    VoiceActivityDetector::create(&vc, 30.0)
        .ok_or_else(|| anyhow!("VoiceActivityDetector::create failed for {model}"))
}

/// Transcribe a complete utterance.
fn transcribe(rec: &OfflineRecognizer, audio: &[f32]) -> String {
    let st = rec.create_stream();
    st.accept_waveform(SR, audio);
    rec.decode(&st);
    st.get_result().map(|r| r.text).unwrap_or_default()
}

/// Convert s16le bytes to samples in -1.0 to 1.0.
// `as_chunks` (what clippy suggests) needs Rust 1.88; the box toolchain may be older.
#[allow(clippy::chunks_exact_to_as_chunks)]
fn decode_pcm(bytes: &[u8]) -> Vec<f32> {
    bytes
        .chunks_exact(2)
        .map(|b| i16::from_le_bytes([b[0], b[1]]) as f32 / 32768.0)
        .collect()
}

/// Root mean square of a chunk.
fn rms_of(s: &[f32]) -> f32 {
    (s.iter().map(|x| x * x).sum::<f32>() / s.len() as f32).sqrt()
}

/// SAVE_DIR: keep the audio and transcript of every utterance that woke Iris and of the
/// follow-ups in his own wake or follow conversation (the command after a bare wake phrase,
/// the rest of a long request), for training a wake-word model on his voice later. Speech
/// heard only in the relay's answer window and lone media commands are never saved.
fn save_sample(dir: &str, kind: &str, text: &str, audio: &[f32]) {
    let name = format!("{}-{kind}.wav", now_ms());
    if std::fs::write(format!("{dir}/{name}"), wav_bytes(audio)).is_err() {
        return;
    }
    let index = std::fs::OpenOptions::new()
        .create(true)
        .append(true)
        .open(format!("{dir}/index.jsonl"));
    if let Ok(mut f) = index {
        let _ = writeln!(
            f,
            "{{\"file\":{name:?},\"kind\":{kind:?},\"text\":{text:?}}}"
        );
    }
}

/// SPOOL_DIR: when a session is dispatched (DISPATCH_S after its last command), write
/// `<ms>.wav` and then `<ms>.json` (`{"text": ..., "audio": ..., "origin": ...}`) for
/// iris-voice-relay. The .json is written last, via rename, so the relay never sees a
/// half-written session. A lone `heard` command can be written in the same millisecond as a
/// session, so the name is bumped until neither file exists.
fn write_spool(dir: &str, text: &str, audio: &[f32], origin: Origin) {
    let mut ts = now_ms();
    while ["wav", "json"]
        .iter()
        .any(|ext| Path::new(&format!("{dir}/{ts}.{ext}")).exists())
    {
        ts += 1;
    }
    let _ = std::fs::write(format!("{dir}/{ts}.wav"), wav_bytes(audio));
    let tmp = format!("{dir}/.{ts}.json.tmp");
    let body = spool_body(text, &format!("{ts}.wav"), origin);
    if std::fs::write(&tmp, body).is_ok() {
        let _ = std::fs::rename(&tmp, format!("{dir}/{ts}.json"));
    }
}

/// Play a clip on `sink` in the background (reaped, so no zombies).
fn spawn_player(sink: &str, wav: &str) {
    let child = Command::new("pw-play")
        .args(["--target", sink, wav])
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn();
    if let Ok(mut child) = child {
        std::thread::spawn(move || {
            let _ = child.wait();
        });
    }
}

/// The listener: audio pipeline state plus the models.
struct Listener {
    cfg: Config,
    rec: OfflineRecognizer,
    kws: KeywordSpotter,
    vad: Option<VoiceActivityDetector>,
    stream: OnlineStream,
    t0: Instant,
    /// Samples read; the follow-up window runs on audio time.
    audio_n: usize,
    /// Running noise floor in dBFS.
    floor_db: f32,
    meter: Meter,
    /// Audio of the utterance being captured, if one is open.
    capture: Option<Vec<f32>>,
    end: Endpoint,
    /// Last `RING_S` seconds, for audio the spotter saw after the keyword.
    ring: VecDeque<f32>,
    /// Samples fed to the current spotter stream.
    fed: usize,
    session: Option<Session>,
    /// Where speech needs no wake word: opened by a wake phrase or the relay's `.arm` (which
    /// only lengthens a wake or follow window that is already open).
    window: Window,
    deaf_until: f64,
    /// Partial decodes done for this utterance (at 1.2 s and 2.4 s).
    barge_checks: u8,
    tag: &'static str,
}

impl Listener {
    fn new(
        cfg: Config,
        rec: OfflineRecognizer,
        kws: KeywordSpotter,
        vad: Option<VoiceActivityDetector>,
    ) -> Self {
        let stream = kws.create_stream();
        Listener {
            cfg,
            rec,
            kws,
            vad,
            stream,
            t0: Instant::now(),
            audio_n: 0,
            floor_db: -60.0,
            meter: Meter::default(),
            capture: None,
            end: Endpoint::default(),
            ring: VecDeque::with_capacity(RING_S * SR as usize),
            fed: 0,
            session: None,
            window: Window::closed(),
            deaf_until: 0.0,
            barge_checks: 0,
            tag: "HEARD",
        }
    }

    /// Seconds of audio read so far.
    fn now_s(&self) -> f64 {
        self.audio_n as f64 / SR as f64
    }

    /// Read chunks from stdin until it closes.
    fn run(&mut self) {
        let mut stdin = std::io::stdin().lock();
        let mut buf = vec![0u8; CHUNK * 2];
        while stdin.read_exact(&mut buf).is_ok() {
            self.audio_n += CHUNK;
            let s = decode_pcm(&buf);
            self.step(&s);
        }
        log_event("EOF");
    }

    /// Handle one 100 ms chunk.
    fn step(&mut self, s: &[f32]) {
        let rms = rms_of(s);
        let rdb = db(rms);
        self.update_meter(s, rms);
        // dispatch waits while he is speaking: a capture in progress joins the session
        if self.capture.is_none() {
            self.poll_arm_file();
        }
        self.close_idle_session();
        if self.capture.is_some() {
            self.continue_capture(s, rdb);
            return;
        }
        if rdb < self.floor_db + 6.0 {
            self.floor_db = 0.95 * self.floor_db + 0.05 * rdb;
        }
        if self.begin_loud_capture(s, rdb) {
            return;
        }
        self.feed_spotter(s, rdb);
    }

    /// Add a chunk to the one-second level meter and print it when the second is full.
    fn update_meter(&mut self, s: &[f32], rms: f32) {
        self.meter.rms += (rms * rms) as f64;
        self.meter.peak = s.iter().fold(self.meter.peak, |m, x| m.max(x.abs()));
        self.meter.n += 1;
        if self.meter.n < 10 {
            return;
        }
        let r = db((self.meter.rms / 10.0).sqrt() as f32);
        if self.cfg.levels && r > self.floor_db + 10.0 {
            log_event(&format!(
                "t={:.0} sound rms={r:.0}dBFS peak={:.0}dBFS floor={:.0}",
                self.t0.elapsed().as_secs_f64(),
                db(self.meter.peak),
                self.floor_db
            ));
        }
        self.meter = Meter::default();
    }

    /// Add a chunk to the open capture and end it when the speaker stops.
    fn continue_capture(&mut self, s: &[f32], rdb: f32) {
        let speech = self.is_speech(s, rdb);
        let Some(c) = self.capture.as_mut() else {
            return;
        };
        c.extend_from_slice(s);
        let secs = c.len() as f32 / SR as f32;
        self.end.push(speech);
        self.try_barge_in(secs);
        let silent_end = self.end.ended(self.cfg.end_quiet);
        let nothing_said = !self.end.spoke() && secs >= 4.0;
        if silent_end || nothing_said || secs >= self.cfg.max_s {
            self.finish_capture(secs);
        }
    }

    /// Is he speaking in this chunk: the Silero VAD when there is one, else the level.
    fn is_speech(&self, s: &[f32], rdb: f32) -> bool {
        let Some(v) = &self.vad else {
            return rdb > self.floor_db + 8.0;
        };
        v.accept_waveform(s);
        // only the live state is used; finished segments would pile up in the queue
        v.clear();
        v.detected()
    }

    /// Start the VAD afresh on the audio a new capture begins with; true when it already
    /// hears speech in that audio.
    fn seed_vad(&self, c: &[f32]) -> bool {
        let Some(v) = &self.vad else {
            return false;
        };
        v.reset();
        v.accept_waveform(c);
        v.clear();
        v.detected()
    }

    /// Barge-in: while Iris speaks (the relay keeps `.speaking`), once a partial transcript
    /// of the utterance holds her name (Iris), starts with a "Friday" wake or holds a stop
    /// word, touch `.barge` so the relay stops talking. Other speech (a TV) does not interrupt
    /// her.
    fn try_barge_in(&mut self, secs: f32) {
        if self.barge_checks >= 2 || secs < 1.2 * (self.barge_checks + 1) as f32 {
            return;
        }
        self.barge_checks += 1;
        let (Some(sp), Some(bf)) = (&self.cfg.speaking_file, &self.cfg.barge_file) else {
            return;
        };
        let Some(c) = &self.capture else {
            return;
        };
        if !Path::new(sp).exists() {
            return;
        }
        let partial = transcribe(&self.rec, c).to_lowercase();
        if self.cfg.debug {
            log_event(&format!("dbg partial={partial:?}"));
        }
        if barge_words(&partial) {
            self.barge_checks = 2;
            let _ = std::fs::write(bf, b"");
            log_event(&format!("t={:.1} BARGE-IN", self.now_s()));
        }
    }

    /// Close the capture: transcribe it (unless it held no speech), then restart the spotter
    /// stream.
    fn finish_capture(&mut self, secs: f32) {
        let Some(c) = self.capture.take() else {
            return;
        };
        if !self.end.spoke() {
            log_event(&format!(
                "t={:.1} NOTHING after wake (4 s of quiet)",
                self.t0.elapsed().as_secs_f64()
            ));
        } else if skip_decode(self.vad.is_some(), self.end.heard()) {
            log_event(&format!("t={:.1} ignored (no speech)", self.now_s()));
        } else {
            self.handle_utterance(&c, secs);
        }
        self.stream = self.kws.create_stream();
        self.fed = 0;
        log_event("LISTENING");
    }

    /// Transcribe a finished utterance and route it by what it says.
    fn handle_utterance(&mut self, c: &[f32], secs: f32) {
        let t1 = Instant::now();
        let text = transcribe(&self.rec, c);
        let now = self.now_s();
        let decode_s = t1.elapsed().as_secs_f64();
        if !self.cfg.wake_text {
            log_event(&format!(
                "t={:.1} {} audio_s={secs:.1} decode_s={decode_s:.2} text={:?}",
                self.t0.elapsed().as_secs_f64(),
                self.tag,
                text.trim()
            ));
            return;
        }
        let dec = format!("audio_s={secs:.1} decode_s={decode_s:.2}");
        let route = route_utterance(
            &text,
            secs as f64,
            now - secs as f64,
            &self.window,
            self.session.as_ref().map(Session::view),
            &self.cfg.limits,
        );
        // the only place a wake phrase opens or extends the follow window
        self.window.after(&route, now, self.cfg.follow_s);
        match route {
            Route::WakeCommand(cmd) => self.on_wake_command(&text, c, now, &dec, cmd),
            Route::BareWake => self.on_bare_wake(&text, c, now, &dec),
            Route::FollowUp => self.on_follow_up(&text, c, now, &dec),
            Route::Heard => self.on_heard(&text, c, now),
            Route::Ignored => self.on_ignored(&text, c, now, &dec),
        }
    }

    /// Keep an utterance of his own wake or follow conversation for training when SAVE_DIR
    /// is set. `kind` is `wake` for the wake phrase's utterance and `command` for a follow-up.
    fn save_conversation(&self, kind: &str, text: &str, c: &[f32]) {
        if let Some(d) = &self.cfg.save_dir {
            save_sample(d, kind, text.trim(), c);
        }
    }

    /// The open session, created empty if there is none; `in_follow` says whether a new
    /// one is opened by speech in a follow window.
    fn open_session(&mut self, in_follow: bool) -> &mut Session {
        self.session.get_or_insert_with(|| Session {
            opened_in_follow: in_follow,
            ..Session::default()
        })
    }

    /// The open session, marked as holding a wake phrase.
    fn wake_session(&mut self) -> &mut Session {
        let ss = self.open_session(false);
        ss.woke = true;
        ss
    }

    /// A wake phrase followed by a command in the same utterance.
    fn on_wake_command(&mut self, text: &str, c: &[f32], now: f64, dec: &str, cmd: String) {
        self.save_conversation("wake", text, c);
        self.wake_session().push(cmd.clone(), c, now);
        log_event(&format!("t={now:.1} WAKE {dec} command={cmd:?}"));
    }

    /// A wake phrase alone: acknowledge and wait for the command.
    fn on_bare_wake(&mut self, text: &str, c: &[f32], now: f64, dec: &str) {
        self.save_conversation("wake", text, c);
        self.wake_session().audio.extend_from_slice(c);
        self.play_ack(now);
        log_event(&format!("t={now:.1} WAKE {dec} (waiting for command)"));
    }

    /// ACK_WAV + ACK_SINK: after a bare wake phrase, say a short "Yes?" so he knows she heard;
    /// the mic ignores sound for ACK_DEAF_S so the ack itself is never taken as a command.
    fn play_ack(&mut self, now: f64) {
        // no ack while Iris is already talking (replies stay one at a time)
        let talking = self
            .cfg
            .speaking_file
            .as_ref()
            .is_some_and(|f| Path::new(f).exists());
        let Some((src, sink)) = self.cfg.ack.as_ref().filter(|_| !talking) else {
            return;
        };
        let Some((wav, ack_len)) = pick_ack(src) else {
            return;
        };
        spawn_player(sink, &wav);
        self.deaf_until = now + ack_len + self.cfg.ack_deaf;
    }

    /// Speech without a wake phrase: inside the window a wake or the relay opened, or the
    /// next phrase of a wake or follow session still open. It joins the open session (or
    /// starts one) but leaves the window as it is. It is saved for training only when the
    /// session is his own wake or follow conversation; speech in an answer window that no
    /// wake or follow session backs may be the TV and is never kept.
    fn on_follow_up(&mut self, text: &str, c: &[f32], now: f64, dec: &str) {
        // the window keeps its kind: a follow-up to an armed session is still armed-only
        let in_follow = !self.window.armed();
        let ss = self.open_session(in_follow);
        ss.push(text.trim().to_string(), c, now);
        let conversation = ss.view().is_conversation();
        if conversation {
            self.save_conversation("command", text, c);
        }
        log_event(&format!(
            "t={now:.1} COMMAND {dec} command={:?}",
            text.trim()
        ));
    }

    /// A short media command with no wake phrase ("stop the song"), outside any wake or
    /// follow window and with no wake or follow session open: spooled at once as its own
    /// session. It never joins the open session, plays no ack, is not saved for training and
    /// does not touch the window.
    fn on_heard(&self, text: &str, c: &[f32], now: f64) {
        let text = text.trim();
        if let Some(d) = &self.cfg.spool_dir {
            write_spool(d, text, c, Origin::Heard);
        }
        log_event(&format!(
            "t={now:.1} HEARD audio_s={:.1} text={text:?} origin={}",
            c.len() as f32 / SR as f32,
            Origin::Heard.as_str()
        ));
    }

    /// Speech without a wake phrase that is in no window, joins no session and is not a
    /// media command: dropped.
    fn on_ignored(&self, text: &str, c: &[f32], now: f64, dec: &str) {
        // EMPTY_DIR (debug only): keep utterances that transcribed to nothing
        if text.trim().is_empty() {
            if let Some(d) = &self.cfg.empty_dir {
                save_sample(d, "empty", "", c);
            }
        }
        // WAKE_DEBUG=1: also print the transcript of utterances without a wake phrase
        if self.cfg.wake_debug {
            log_event(&format!("t={now:.1} ignored {dec} text={:?}", text.trim()));
        } else {
            log_event(&format!("t={now:.1} ignored (no wake phrase) {dec}"));
        }
    }

    /// The relay touches `.arm` when it puts a yes/no question to him: take the next
    /// utterance without the wake word. Polled twice a second. When his own wake or follow
    /// window is open it only gets longer and stays a follow window (no answer window and no
    /// armed session), so what he says in it is not taken for background speech.
    fn poll_arm_file(&mut self) {
        let Some(a) = &self.cfg.arm_file else {
            return;
        };
        if self.audio_n % (SR as usize / 2) < CHUNK && std::fs::remove_file(a).is_ok() {
            let now = self.now_s();
            self.window.arm(now, self.cfg.arm_s);
            if self.window.armed() {
                self.open_session(false);
                log_event(&format!("t={now:.1} ARMED (answer without wake word)"));
            } else {
                log_event(&format!(
                    "t={now:.1} ARMED (follow window kept, now ends t={:.1})",
                    self.window.end()
                ));
            }
        }
    }

    /// Spool the open session DISPATCH_S after its last utterance, so a command goes out
    /// at once, but never while a capture that has heard speech is open: he is still talking
    /// and the utterance joins the session. Until the dispatch, speech without a wake phrase
    /// joins a wake or follow session even after its window ended (SESSION_MAX_S bounds
    /// that); speech inside the FOLLOW_S window after the dispatch starts a new session. A
    /// session with no command (a bare wake or an answer window) closes when that window ends.
    fn close_idle_session(&mut self) {
        let now = self.now_s();
        let talking = self.capture.is_some() && self.end.heard();
        let due = self.session.as_ref().is_some_and(|ss| {
            session_due(
                ss.has_text(),
                now,
                ss.last_end,
                self.window.end(),
                self.cfg.dispatch_s,
                talking,
            )
        });
        // check before taking: take() empties the slot, so a session not yet due must stay
        if !due {
            return;
        }
        let Some(sess) = self.session.take() else {
            return;
        };
        let text = sess.texts.join(" ");
        if text.trim().is_empty() {
            log_event(&format!("t={now:.1} SESSION empty (wake only)"));
            return;
        }
        let origin = session_origin(sess.woke, sess.opened_in_follow);
        if let Some(d) = &self.cfg.spool_dir {
            write_spool(d, &text, &sess.audio, origin);
        }
        log_event(&format!(
            "t={now:.1} SESSION audio_s={:.1} text={text:?} origin={}",
            sess.audio.len() as f32 / SR as f32,
            origin.as_str()
        ));
    }

    /// LISTEN_ALL / WAKE_TEXT: any loud sound starts a capture, with half a second of lead-in.
    /// Returns true when a capture began.
    fn begin_loud_capture(&mut self, s: &[f32], rdb: f32) -> bool {
        let loud = rdb > self.floor_db + 15.0 && self.now_s() >= self.deaf_until;
        if !(self.cfg.all && loud) {
            return false;
        }
        let skip = self.ring.len().saturating_sub(SR as usize / 2);
        let mut c: Vec<f32> = self.ring.iter().skip(skip).copied().collect();
        c.extend_from_slice(s);
        // without a VAD the level that started the capture is itself the speech evidence
        let heard = self.seed_vad(&c) || self.vad.is_none();
        self.capture = Some(c);
        self.end = Endpoint::new(true);
        if heard {
            self.end.push(true);
        }
        self.tag = "SPEECH";
        self.barge_checks = 0;
        true
    }

    /// Feed the keyword spotter and the ring buffer; a keyword hit starts a capture.
    fn feed_spotter(&mut self, s: &[f32], rdb: f32) {
        self.stream.accept_waveform(SR, s);
        self.fed += s.len();
        for x in s {
            if self.ring.len() == RING_S * SR as usize {
                self.ring.pop_front();
            }
            self.ring.push_back(*x);
        }
        while self.kws.is_ready(&self.stream) {
            self.kws.decode(&self.stream);
            let Some(r) = self.kws.get_result(&self.stream) else {
                continue;
            };
            if r.keyword.is_empty() {
                continue;
            }
            log_event(&format!(
                "t={:.1} WAKE keyword={} level={rdb:.0}dBFS",
                self.t0.elapsed().as_secs_f64(),
                r.keyword
            ));
            self.kws.reset(&self.stream);
            // the spotter fires a few hundred ms late; keep what was said after the keyword
            let end_s = r.start_time + r.timestamps.last().copied().unwrap_or(0.0);
            if self.cfg.debug {
                log_event(&format!(
                    "dbg start={} ts={:?} fed_s={:.2}",
                    r.start_time,
                    r.timestamps,
                    self.fed as f32 / SR as f32
                ));
            }
            self.start_tail_capture(end_s);
        }
    }

    /// Start a capture from the part of the ring that came after the keyword ended.
    fn start_tail_capture(&mut self, end_s: f32) {
        let tail = self
            .fed
            .saturating_sub((end_s * SR as f32) as usize)
            .min(self.ring.len());
        let mut c = Vec::with_capacity(SR as usize * 10);
        c.extend(self.ring.iter().skip(self.ring.len() - tail));
        let heard = self.seed_vad(&c);
        self.capture = Some(c);
        self.tag = "HEARD";
        self.end = Endpoint::new(false);
        if heard {
            self.end.push(true);
        }
    }
}

fn main() -> Result<()> {
    let a: Vec<String> = std::env::args().collect();
    if a.len() != 4 {
        bail!("usage: {} <kws-dir> <keywords.txt> <parakeet-dir>", a[0]);
    }
    let (kws, ready) = build_spotter(&a[1], &a[2])?;
    let rec = build_recognizer(&a[3])?;
    log_event(&ready);
    let cfg = load_config()?;
    let vad = cfg.vad_model.as_deref().map(build_vad).transpose()?;
    if vad.is_some() {
        log_event(&format!("VAD silero end_silence_chunks={}", cfg.end_quiet));
    }
    Listener::new(cfg, rec, kws, vad).run();
    Ok(())
}
