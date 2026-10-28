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
//! always built and fed every chunk, during captures too; a hit logs a `KWS` line and is
//! remembered with its audio time, but never starts a capture. With `WAKE_TEXT` (the
//! production setting, which implies `LISTEN_ALL`) a chunk louder than the noise floor + 15 dB
//! starts a capture (the floor stays between -75 and -50 dBFS, so the trigger is between -60 and
//! -35 dBFS, and it drifts up 0.5 dB per second of audio while the level stays up, on every chunk
//! without speech, inside a capture too), which is transcribed (Parakeet, with
//! hotword boosting for "Iris" when `HOTWORDS_FILE` and `BPE_VOCAB` are set). Without
//! `WAKE_TEXT` that only logs the transcript (a debug mode, loud sounds only with `LISTEN_ALL`),
//! with it the transcript decides: a wake phrase opens a session; speech without one is a
//! follow-up when it comes inside the window a wake (or the relay's `.follow` or `.arm`) opened, or is the
//! next phrase of a wake or follow session that has not been written out yet; a short media
//! command with no wake phrase and no such session ("stop the song") is spooled alone as
//! `heard`; anything else is dropped.
//!
//! A wake is `name` (the word "iris" anywhere, or "Friday" at the start) or `weak` (a
//! sound-alike such as "here it is" or "alice", the loose spelling of a short utterance, the
//! bare "it is"). `KWS_MODE` says what the spotter does with a weak wake: nothing (`off`), log
//! whether it heard the keyword (`shadow`), or require a keyword hit (`enforce`). A hit
//! belongs to an utterance when it falls from 0.3 s before the capture to 0.8 s after it
//! (`KWS_LEAD_S`, `KWS_TAIL_S` in `lib.rs`); at the end of every capture the spotter is fed
//! 0.8 s of silence so a hit for the last word is collected before the transcript is routed.
//!
//! Environment variables (all optional; "set" means present with any value):
//!
//! | Variable | Default | Meaning |
//! |---|---|---|
//! | `WAKE_TEXT` | unset | Wake on the transcript. An utterance without a wake phrase is dropped, unless it is a follow-up (inside an open window, or the next phrase of a wake or follow session still open) or a lone media command (`heard`, below). Implies `LISTEN_ALL`. Unset, nothing is spooled (debug): with `LISTEN_ALL` it logs transcripts as `SPEECH`, without it only `KWS` hits. |
//! | `LISTEN_ALL` | unset | Debug: also transcribe any loud sound, no wake word needed. |
//! | `LEVELS` | unset | Print a per-second sound level line when it is above the noise floor. |
//! | `LISTEN_DEBUG` | unset | Print partial transcripts (barge-in and the early close) and spotter timestamps. |
//! | `WAKE_DEBUG` | unset | Also print the transcript of utterances without a wake phrase. |
//! | `EMPTY_DIR` | unset | Debug: keep utterances that transcribed to nothing in this directory. |
//! | `SAVE_DIR` | unset | Keep audio and transcript of every utterance that woke Iris and of the follow-ups in his own wake or follow conversation (the command after a bare wake, the rest of a long request), for training a wake-word model. Speech heard only in the relay's answer window, lone media commands (`heard`) and everything dropped are never saved. |
//! | `SPOOL_DIR` | unset | Write each finished session here as `<ms>.wav` then `<ms>.json` (`text`, `audio`, `origin`: `wake`, `follow`, `armed` or `heard`, and `bare`: `true` only for a session opened by a bare name wake ("Iris" alone, not a sound-alike) whose acknowledgement clip played and whose command came after it; the key is absent otherwise; then `heard_ms` and `spooled_ms`, unix milliseconds when his speech ended and when the file was written; then `early`: `true` only for a session spooled at once after an early close (`EARLY`), and `intent`: `{"name": ..., "args": {...}}` when the relay's own matcher would run the text locally for this session's origin (its intent and argument names; an exact match only, and with a bare "play" only for `wake`, with only the music and volume commands that carry a media word for `armed` and `heard`), early or not; with `EARLY=0` neither key is written, the json is the old one); also holds the `.arm`, `.follow`, `.speaking`, `.barge` and `.mic-silent` control files. |
//! | `ACK_WAV` | unset | A short clip, or a directory of clips, played after a bare wake phrase. Needs `ACK_SINK` too. |
//! | `ACK_SINK` | unset | PipeWire sink the acknowledgement clip is played on. |
//! | `ACK_DEAF_S` | `0.4` | Seconds the mic ignores sound after the acknowledgement clip ends. |
//! | `ARM_S` | `15.0` | Answer window in seconds after the relay touches `.arm`, in which speech needs no wake word. A short media command in it is still spooled alone as `heard`. If his own wake or follow window is already open, `.arm` only lengthens it (to this many seconds from the touch, if later) and it stays a follow window, so his follow-up keeps its `follow` origin. |
//! | `DISPATCH_S` | `1.0` | Seconds after the end of a session's last utterance at which it is written to the spool (an early close skips it, see `EARLY`), never while he is still talking. Until then, speech without a wake phrase joins a wake or follow session even after its window has ended (see `SESSION_MAX_S`). |
//! | `FOLLOW_S` | `8.0` | Seconds after a wake phrase (bare or with a command), or after a reply the relay has finished speaking (its `.follow`), in which speech needs no wake word; speech in that window after a dispatch starts a new session. Only a wake phrase, `.follow` or `.arm` opens or extends the window; a follow-up does not, so background speech cannot keep it open. `.follow` never touches an open answer window. Nothing is a follow-up before the first wake, follow or arm. |
//! | `SESSION_MAX_S` | `30.0` | Most seconds of audio a wake or follow session may hold and still take more speech without a wake phrase after its window has ended, so the end of a long request is not cut off while the session waits for `DISPATCH_S`. A session that holds this much stops joining (further speech is routed as if no session were open) and is written out as usual; a session opened only by the answer window never joins this way. `0` turns it off. |
//! | `HEARD_MAX_WORDS` | `6` | Most words in a lone media command that needs no wake word (see `heard` below). |
//! | `HEARD_MAX_S` | `4.0` | Longest audio in seconds of such a media command. |
//! | `VAD_MODEL` | unset | Path to `silero_vad.onnx`. When set, the Silero VAD decides whether he is still speaking; otherwise a dB threshold above the noise floor does. |
//! | `END_SILENCE_S` | `0.6` with `VAD_MODEL`, else `0.8` | Seconds without speech that end an utterance. |
//! | `MAX_UTTERANCE_S` | `20.0` | Longest single utterance in seconds. |
//! | `EARLY` | `1` | Early close; needs `WAKE_TEXT`. `0`, `off`, `false` or `no` turn it off (nothing is decoded early, behaviour as without it), `1`, `on`, `true` or `yes` leave it on, any other value stops the listener at start. While a capture belongs to a wake or follow conversation (a wake or follow session is open or a follow window covers its start), or its partial carries a wake phrase, the capture so far is decoded every `EARLY_POLL_S` of audio, as long as the command text could still grow into one of the listener's small commands (time, date, music transport and volume, play by name or artist, timers, thanks, goodbye, stop talking) and the capture is under `EARLY_MAX_S`. A capture outside a conversation costs no decode of its own: one that carries a keyword-spotter hit is decoded once at 1.2 s for a wake phrase, and the barge-in partial serves too. When a partial is a finished command (exact, every slot filled, no trailing "and", "then", "also", "but", "or", "the", "a", "an", "my" or "some") and `EARLY_CONFIRM_S` of silence follows, the capture closes at once and the session is spooled at once, skipping `DISPATCH_S`, with `"early": true` and `"intent"` in the json. Never closed on early: a lone "play", "stop" or "cancel", a slipped match (a command word one edit off), and any command that fills a free-text slot (`play <name>`, `play songs by <artist>`, the reminder of "remind me ... to <what>"), which the normal end of the utterance handles; decoding stops once the text enters such a slot. |
//! | `EARLY_POLL_S` | `0.3` | Seconds of audio between two partial decodes of an open capture. The same decode serves barge-in, so a capture is never decoded twice in one chunk. |
//! | `EARLY_CONFIRM_S` | `0.4` | Seconds without speech (the VAD or level, at least one 100 ms chunk) that confirm a complete command is finished. A pause inside a request shorter than this does not cut it ("set a timer for an hour ... and a half"); one longer than this does, when the words so far are a whole command. |
//! | `EARLY_MAX_S` | `8.0` | A capture this long or longer is no longer decoded for the early close. |
//! | `MIC_SILENT_S` | `10.0` | Seconds of digital silence (every sample exactly zero, what a muted or dead microphone delivers) after which the listener logs `MIC SILENT`, runs `MIC_UNMUTE_CMD` and writes `.mic-silent` in `SPOOL_DIR`. `0` turns the watchdog off. |
//! | `MIC_UNMUTE_CMD` | unset | Opt-in: a command run with `sh -c` (no stdin, output discarded, killed after 5 s) when the microphone goes silent, to unmute it, for example `wpctl set-mute @DEFAULT_AUDIO_SOURCE@ 0`. Unset or empty, the default and what the unit sets, the listener only detects and reports: a mute may be deliberate (he mutes the EMEET with its button during calls), so nothing unmutes it unasked. `.mic-silent` says `unmuted` if the command exited 0, else `silent`. The relay only posts a notice about it to the room and never speaks it. |
//! | `KWS_THRESHOLD` | `0.25` (sherpa-onnx) | Keyword spotter trigger threshold for a keywords line without its own `#threshold`. |
//! | `KWS_SCORE` | `1.0` (sherpa-onnx) | Keyword spotter boosting score for a keywords line without its own `:score`. |
//! | `KWS_STEM` | `epoch-13-avg-2-chunk-8-left-64` | The spotter model files are `encoder-<stem>.onnx`, `decoder-<stem>.onnx` and `joiner-<stem>.onnx` in `<kws-dir>`. The old gigaspeech model is `epoch-12-avg-2-chunk-16-left-64`. |
//! | `KWS_MODE` | `off` (the unit sets `shadow`) | What the spotter does with a weak wake: `off` nothing, `shadow` log `SHADOW <name\|weak> wake kws=yes\|no` for every wake and change nothing, `enforce` a weak wake without a keyword hit is not a wake (the utterance is routed as if it had no wake phrase). A name wake is never affected. Any other value stops the listener at start. |
//! | `HOTWORDS_FILE` | unset | Hotwords file for Parakeet (one phrase per line; the shipped file holds `Iris`, casing matters). Needs `BPE_VOCAB` too. |
//! | `BPE_VOCAB` | unset | `bpe.vocab` of the Parakeet model, for encoding the hotwords. With both files present the recognizer uses `modified_beam_search`, `max_active_paths` 1 and `HOTWORDS_SCORE`; if either is unset or missing it decodes greedy and logs one `HOTWORDS off` line. |
//! | `HOTWORDS_SCORE` | `2.5` | Boost for the hotwords. Must be above 0 (the sherpa-onnx Rust default of 0 boosts nothing); 6 and above start turning other words into "Iris". |
//!
//! Event lines on stdout (all start with `t=<seconds>` except `READY`, `HOTWORDS`, `VAD`,
//! `LISTENING`, `EOF` and `dbg`): `READY` (once, with the spotter settings and `KWS_MODE`),
//! `HOTWORDS` (once: `on` or `off (reason)`), `LISTENING` (after each capture), `EOF`, `KWS` (the
//! spotter fired: `keyword=<label>`, at the audio time of the chunk that completed it), `WAKE`
//! (a wake phrase, with or without a command), `SHADOW` (`KWS_MODE=shadow`: the strength of a
//! wake and whether a hit fell in its window), `ENFORCE` (`KWS_MODE=enforce`: a weak wake with
//! no hit was set aside), `COMMAND` (speech without a wake phrase that joined or opened a
//! session), `SESSION` (a session written to the spool, ` origin=wake|follow|armed`, with
//! ` bare=yes` after it when a bare name wake (not a sound-alike) whose acknowledgement clip
//! played opened the session and the command came after it, then ` silence_s=` (`END_SILENCE_S`),
//! ` decode_s=` (the last utterance's Parakeet decode) and ` wait_s=` (the end of his speech to the
//! spool write, so silence, decode and the `DISPATCH_S` pause), or `SESSION empty (wake only)` for a bare wake or an answer window
//! nobody spoke in; ` early=yes` follows `origin` (and `bare=yes`) for an early close, and then ` silence_s=` is the
//! `EARLY_CONFIRM_S` silence that closed it), `EARLY` (`EARLY intent=<name> after_s=<capture seconds>`: a finished
//! command was followed by `EARLY_CONFIRM_S` of silence and the capture was closed; no transcript. `EARLY unconfirmed
//! (...)`: the final transcript was not a finished command after all, so the session waits for `DISPATCH_S` as usual,
//! and its `SESSION` line still gives the `EARLY_CONFIRM_S` the capture waited as ` silence_s=`), `ARMED`
//! (the relay touched `.arm`; `ARMED (answer without wake word)` when that opened the answer
//! window, `ARMED (follow window kept ...)` when his own wake or follow window was open and
//! only got longer), `FOLLOW` (the relay touched `.follow`: a reply was spoken, his follow
//! window is open until the time given; `FOLLOW (answer window kept)` when an answer window
//! was open and stays), `BARGE-IN`, `ignored` (no wake phrase, no window or session for it, and
//! not a media command; or with `VAD_MODEL` no speech in the capture, which is not even
//! transcribed), `sound` (`LEVELS`), `dbg` (`LISTEN_DEBUG`), `VAD` (once at start when
//! `VAD_MODEL` loaded), `MIC SILENT` (digital silence for `MIC_SILENT_S`, once per episode),
//! `MIC UNMUTE ran` or `MIC UNMUTE failed (<reason>)` (`MIC_UNMUTE_CMD`, right after it) and
//! `MIC OK after <secs>s` (sound again). The `t=` of every event is audio time (seconds of PCM read), so a
//! `KWS` line lines up with the `WAKE` and `SHADOW` lines.
//! `HEARD` with `WAKE_TEXT` is a lone media command with no wake phrase, written to the spool
//! at once as its own session and logged like a `SESSION` line, ending ` origin=heard`; it
//! plays no ack and does not touch any window. With `WAKE_TEXT` unset, `SPEECH` is an
//! utterance and its text (after a `LISTEN_ALL` loud capture).
//!
//! A lone media command (`heard`): an utterance with no wake phrase, outside any wake or
//! follow window and with no wake or follow session open (or inside only the relay's answer
//! window), of at most `HEARD_MAX_WORDS` words and `HEARD_MAX_S` seconds that holds one of
//! `song songs music track spotify player playback volume louder quieter softer`. Inside a
//! wake or follow window, or while a wake or follow session is open, the same words are an
//! ordinary follow-up.
//!
//! Early close (`EARLY`): a small command in a wake or follow conversation ("what time is it",
//! "pause the music", "set a timer for 5 minutes") does not wait for `END_SILENCE_S` and
//! `DISPATCH_S`. The grammar lives in `intents.rs` (the relay's intent and argument names and
//! guards; a command word of five letters or more may be one edit off, which keeps a partial
//! alive but is never closed on nor written as `intent`); `lib.rs` holds the decision
//! (`early_decision`, `EarlyState`). The partial decode is shared with barge-in. The capture
//! closes on a finished command (not one that ends in or has entered a free-text slot) plus
//! `EARLY_CONFIRM_S` of silence, the whole capture is decoded as usual, and if that final text
//! is such a command too the session is spooled at once; if not, it waits for `DISPATCH_S` like
//! any other. Speech after the close starts a new utterance. `intent` in the json follows the
//! relay's `match`, `allowed` and `heard_command`, origin by origin (`relay_intent`).
//!
//! Control files in `SPOOL_DIR`: the relay creates `.arm` to open the answer window and
//! `.follow` when a reply has been spoken to the end, to open his follow window (this program
//! deletes both), keeps `.speaking` while Iris talks, and this program creates
//! `.barge` when her name (`iris` anywhere, or `friday` as a wake at the start of the utterance
//! as in "Friday, stop") or a stop word (`stop wait quiet enough cancel pause`) is heard during
//! that time so the relay stops talking. Other speech, including the looser wake sound-alikes
//! and a TV ("see you Friday"), does not interrupt her. It also creates `.mic-silent` (one
//! line, `unmuted` or `silent`) when the microphone has gone silent; the relay reads and
//! deletes it.

use anyhow::{anyhow, bail, Result};
use iris_listen::{
    bare_wake_counts, barge_words, db, early_enabled, heard_at_ms, hotwords_score, now_ms,
    pick_ack, plan_hotwords, quiet_chunks, relay_intent, route_utterance_kws, session_due,
    session_origin, skip_decode, spool_body, wav_bytes, Decision, EarlyAction, EarlyCfg,
    EarlyState, Endpoint, Hotwords, Intent, KwsGate, KwsHits, KwsMode, NoiseFloor, OpenSession,
    Origin, Route, RouteLimits, SilenceEvent, SilenceWatch, SpoolExtra, WakeStrength, Window,
    CHUNK_S, HOTWORDS_PATHS, KWS_STEM, KWS_TAIL_S, SR,
};
use sherpa_onnx::{
    KeywordResult, KeywordSpotter, KeywordSpotterConfig, OfflineRecognizer,
    OfflineRecognizerConfig, OfflineTransducerModelConfig, OnlineStream, SileroVadModelConfig,
    VadModelConfig, VoiceActivityDetector,
};
use std::collections::VecDeque;
use std::io::{Read, Write};
use std::path::Path;
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

/// Samples per read: 100 ms of audio.
const CHUNK: usize = 1600;
/// Seconds of audio kept in the ring buffer for the capture lead-in.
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
    /// `.follow` in the spool directory: the relay touches it once a reply was spoken.
    follow_file: Option<String>,
    speaking_file: Option<String>,
    barge_file: Option<String>,
    /// `.mic-silent` in the spool directory: the relay reads and deletes it.
    mic_silent_file: Option<String>,
    /// Seconds of digital silence that raise the alarm (`MIC_SILENT_S`); 0 turns it off.
    mic_silent_s: f64,
    /// `MIC_UNMUTE_CMD`: run with `sh -c` when the microphone goes silent.
    mic_unmute_cmd: Option<String>,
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
    /// `END_SILENCE_S` in use, for the `SESSION` line and the end-of-speech time.
    end_silence_s: f64,
    max_s: f32,
    /// What the keyword spotter does with a weak wake (`KWS_MODE`).
    kws_mode: KwsMode,
    /// Early close: `EARLY` (needs `WAKE_TEXT`), `EARLY_POLL_S`, `EARLY_CONFIRM_S`, `EARLY_MAX_S`.
    early: EarlyCfg,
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
    /// Opened by a bare name wake whose acknowledgement clip played ([`bare_wake_counts`]), so
    /// its command came after the ack. Spooled as `"bare": true`, for the relay to say it
    /// did not catch the command when nothing answers. A sound-alike wake, a wake whose ack
    /// did not play, a wake phrase that carried its command, and every follow, armed or
    /// heard session, is not bare.
    bare: bool,
    /// Unix ms at which the last command's speech ended (see [`Listener::utt_heard_ms`]).
    heard_ms: u64,
    /// Parakeet decode seconds of the last command.
    decode_s: f64,
    /// Commands and bare-wake audio pushed so far, to tell whether an utterance joined it.
    pushes: u32,
    /// Spooled at once after an early close (`"early": true`).
    early: bool,
    /// The silence that closed the last capture, when it was not `END_SILENCE_S` (an early close).
    silence_s: Option<f64>,
}

impl Session {
    /// A bare wake phrase in this session: keep its audio and, when `counts` (an acknowledged
    /// name wake, see [`bare_wake_counts`]) and the session holds no command yet, mark it
    /// bare. After a command the session was not opened by this wake phrase, so the mark
    /// stays as it was.
    fn bare_wake(&mut self, audio: &[f32], counts: bool) {
        self.audio.extend_from_slice(audio);
        if counts && !self.has_text() {
            self.bare = true;
        }
    }

    /// Add a command and its audio; `now` is when the utterance ended.
    fn push(&mut self, text: String, audio: &[f32], now: f64) {
        self.texts.push(text);
        self.audio.extend_from_slice(audio);
        self.last_end = now;
        self.pushes += 1;
        self.silence_s = None;
    }

    /// The text of the whole session, as it is spooled.
    fn text(&self) -> String {
        self.texts.join(" ")
    }

    /// The session's origin, as spooled.
    fn origin(&self) -> Origin {
        session_origin(self.woke, self.opened_in_follow)
    }

    /// The command the whole text is, when the relay would run it for this origin and it is
    /// one an early close may be spooled on ([`Intent::closable`]).
    fn closable_intent(&self) -> Option<Intent> {
        relay_intent(&self.text(), self.origin()).filter(Intent::closable)
    }

    /// After an early close of `silence_s`: remember the silence that closed the capture and,
    /// when the final text is a command that may be spooled at once, mark the session early.
    /// False leaves it to the usual `DISPATCH_S`.
    fn confirm_early(&mut self, silence_s: f64) -> bool {
        self.silence_s = Some(silence_s);
        self.early = self.closable_intent().is_some();
        self.early
    }

    /// Record when the command just pushed was heard (unix ms) and how long it took to decode.
    fn timed(&mut self, heard_ms: u64, decode_s: f64) {
        self.heard_ms = heard_ms;
        self.decode_s = decode_s;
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

/// `KWS_MODE`: `off` (the default), `shadow` or `enforce`; anything else is an error, so a
/// typo cannot leave the gate off without notice.
fn kws_mode_from_env() -> Result<KwsMode> {
    match std::env::var("KWS_MODE") {
        Err(_) => Ok(KwsMode::Off),
        Ok(v) => KwsMode::parse(&v)
            .ok_or_else(|| anyhow!("KWS_MODE must be off, shadow or enforce, got {v:?}")),
    }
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
    let early_on = early_enabled(std::env::var("EARLY").ok().as_deref()).map_err(|e| anyhow!(e))?;
    Ok(Config {
        wake_text,
        all: wake_text || std::env::var("LISTEN_ALL").is_ok(),
        levels: std::env::var("LEVELS").is_ok(),
        debug: std::env::var("LISTEN_DEBUG").is_ok(),
        wake_debug: std::env::var("WAKE_DEBUG").is_ok(),
        empty_dir: std::env::var("EMPTY_DIR").ok(),
        arm_file: spool_file(&spool_dir, ".arm"),
        follow_file: spool_file(&spool_dir, ".follow"),
        speaking_file: spool_file(&spool_dir, ".speaking"),
        barge_file: spool_file(&spool_dir, ".barge"),
        mic_silent_file: spool_file(&spool_dir, ".mic-silent"),
        mic_silent_s: env_num("MIC_SILENT_S", 10.0),
        mic_unmute_cmd: std::env::var("MIC_UNMUTE_CMD")
            .ok()
            .filter(|c| !c.trim().is_empty()),
        ack: std::env::var("ACK_WAV")
            .ok()
            .zip(std::env::var("ACK_SINK").ok()),
        ack_deaf: env_num("ACK_DEAF_S", 0.4),
        arm_s: env_num("ARM_S", 15.0),
        follow_s: env_num("FOLLOW_S", 8.0),
        dispatch_s: env_num("DISPATCH_S", 1.0),
        limits: RouteLimits {
            heard_max_words: env_num("HEARD_MAX_WORDS", 6),
            heard_max_s: env_num("HEARD_MAX_S", 4.0),
            session_max_s: env_num("SESSION_MAX_S", 30.0),
        },
        end_quiet: quiet_chunks(end_silence),
        end_silence_s: end_silence,
        vad_model,
        max_s: env_num("MAX_UTTERANCE_S", 20.0),
        kws_mode: kws_mode_from_env()?,
        early: EarlyCfg::new(
            early_on && wake_text,
            env_num("EARLY_POLL_S", EarlyCfg::POLL_S),
            env_num("EARLY_CONFIRM_S", EarlyCfg::CONFIRM_S),
            env_num("EARLY_MAX_S", EarlyCfg::MAX_S),
        ),
        save_dir,
        spool_dir,
    })
}

/// The keyword spotter config: the `encoder-`, `decoder-` and `joiner-` files for `stem` and
/// `tokens.txt` in `dir`, one thread on the CPU, and the keywords in `keywords`. The keywords
/// file lists tokens that are in the model's `tokens.txt` (phones for the zh-en model, BPE
/// pieces for the old gigaspeech one), so the spotter needs no lexicon or BPE model of its own.
fn spotter_config(dir: &str, keywords: &str, stem: &str) -> KeywordSpotterConfig {
    let mut kc = KeywordSpotterConfig::default();
    let model = |name: &str| Some(format!("{dir}/{name}-{stem}.onnx"));
    kc.model_config.transducer.encoder = model("encoder");
    kc.model_config.transducer.decoder = model("decoder");
    kc.model_config.transducer.joiner = model("joiner");
    kc.model_config.tokens = Some(format!("{dir}/tokens.txt"));
    kc.model_config.num_threads = 1;
    kc.model_config.provider = Some("cpu".into());
    kc.keywords_file = Some(keywords.to_string());
    kc
}

/// Build the keyword spotter and the `READY` line that reports its settings.
fn build_spotter(dir: &str, keywords: &str, mode: KwsMode) -> Result<(KeywordSpotter, String)> {
    let stem = std::env::var("KWS_STEM").unwrap_or_else(|_| KWS_STEM.to_string());
    let mut kc = spotter_config(dir, keywords, &stem);
    if let Ok(v) = std::env::var("KWS_THRESHOLD") {
        kc.keywords_threshold = v.parse()?;
    }
    if let Ok(v) = std::env::var("KWS_SCORE") {
        kc.keywords_score = v.parse()?;
    }
    let ready = format!(
        "READY threshold={} score={} stem={stem} kws_mode={}",
        kc.keywords_threshold,
        kc.keywords_score,
        mode.as_str()
    );
    let kws =
        KeywordSpotter::create(&kc).ok_or_else(|| anyhow!("KeywordSpotter::create failed"))?;
    Ok((kws, ready))
}

/// The Parakeet recognizer config for the int8 model files in `dir`. With [`Hotwords::On`] it
/// decodes with `modified_beam_search` and `max_active_paths` 1 (4 drops words), the hotwords
/// file, the boost (the Rust default of 0.0 would boost nothing) and the BPE vocabulary; with
/// [`Hotwords::Off`] it keeps greedy decoding.
fn recognizer_config(dir: &str, hotwords: &Hotwords) -> OfflineRecognizerConfig {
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
    if let Hotwords::On { file, vocab, score } = hotwords {
        rc.decoding_method = Some("modified_beam_search".into());
        rc.max_active_paths = HOTWORDS_PATHS;
        rc.hotwords_file = Some(file.clone());
        rc.hotwords_score = *score;
        rc.model_config.modeling_unit = Some("bpe".into());
        rc.model_config.bpe_vocab = Some(vocab.clone());
    }
    rc
}

/// The hotword plan from `HOTWORDS_FILE`, `BPE_VOCAB` and `HOTWORDS_SCORE`.
fn hotwords_from_env() -> Result<Hotwords> {
    let score =
        hotwords_score(std::env::var("HOTWORDS_SCORE").ok().as_deref()).map_err(|e| anyhow!(e))?;
    let (file, vocab) = (
        std::env::var("HOTWORDS_FILE").ok(),
        std::env::var("BPE_VOCAB").ok(),
    );
    Ok(plan_hotwords(
        file.as_deref(),
        vocab.as_deref(),
        score,
        |p| Path::new(p).is_file(),
    ))
}

/// Build the offline Parakeet recognizer from the int8 model files in `dir`.
fn build_recognizer(dir: &str, hotwords: &Hotwords) -> Result<OfflineRecognizer> {
    OfflineRecognizer::create(&recognizer_config(dir, hotwords))
        .ok_or_else(|| anyhow!("OfflineRecognizer::create failed"))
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

/// What a spooled json carries beyond its old fields.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Extras {
    /// `EARLY=0`: exactly the json of a listener without the early close.
    Off,
    /// `"intent"`, when the text is one the relay would run for the session's origin.
    Intent,
    /// `"intent"` and `"early": true`: the capture was closed early.
    Early,
}

impl Extras {
    /// What a normally dispatched session carries with `EARLY` on or off.
    fn of(early_on: bool) -> Extras {
        if early_on {
            Extras::Intent
        } else {
            Extras::Off
        }
    }
}

/// SPOOL_DIR: when a session is dispatched (DISPATCH_S after its last command), write
/// `<ms>.wav` and then `<ms>.json` (`{"text": ..., "audio": ..., "origin": ...}`, plus
/// `"bare": true` for a session opened by an acknowledged bare name wake, see [`Session::bare`],
/// then `"heard_ms"` and `"spooled_ms"`, then `"early": true` after an early close and
/// `"intent"` when the relay's matcher would run the text for `origin`, see [`Extras`]) for
/// iris-voice-relay. The .json is written last, via rename, so the relay never sees a
/// half-written session. A lone `heard` command can be written in the same millisecond as a
/// session, so the name is bumped until neither file exists. `heard_ms` is when his speech
/// ended; the json also records the unix ms of the write, which is returned.
fn write_spool(
    dir: &str,
    text: &str,
    audio: &[f32],
    origin: Origin,
    bare: bool,
    heard_ms: u64,
    extras: Extras,
) -> u64 {
    let mut ts = now_ms();
    while ["wav", "json"]
        .iter()
        .any(|ext| Path::new(&format!("{dir}/{ts}.{ext}")).exists())
    {
        ts += 1;
    }
    let _ = std::fs::write(format!("{dir}/{ts}.wav"), wav_bytes(audio));
    let tmp = format!("{dir}/.{ts}.json.tmp");
    let spooled_ms = now_ms() as u64;
    let intent = (extras != Extras::Off)
        .then(|| relay_intent(text, origin))
        .flatten();
    let extra = SpoolExtra {
        early: extras == Extras::Early,
        intent: intent.as_ref(),
    };
    let body = spool_body(
        text,
        &format!("{ts}.wav"),
        origin,
        bare,
        heard_ms,
        spooled_ms,
        &extra,
    );
    if std::fs::write(&tmp, body).is_ok() {
        let _ = std::fs::rename(&tmp, format!("{dir}/{ts}.json"));
    }
    spooled_ms
}

/// Write a due session to the spool (when there is a spool directory) and return its `SESSION`
/// event line: ` bare=yes` is appended for a session opened by an acknowledged bare name wake, and
/// a session with no command in it (a bare wake nobody followed, an answer window nobody
/// spoke in) is not written at all. ` early=yes` follows when the capture was closed early.
/// The line then ends ` silence_s=` (`silence_s`, the `END_SILENCE_S` in use, or the shorter
/// silence that closed the capture early), ` decode_s=` and ` wait_s=` (end of his speech to
/// the write). `early_on` is `EARLY`: off, the json is the old one, with no `intent` either.
fn spool_session(
    dir: Option<&str>,
    sess: &Session,
    now: f64,
    silence_s: f64,
    early_on: bool,
) -> String {
    let text = sess.text();
    if text.trim().is_empty() {
        return format!("t={now:.1} SESSION empty (wake only)");
    }
    let origin = sess.origin();
    let extras = if sess.early {
        Extras::Early
    } else {
        Extras::of(early_on)
    };
    let spooled_ms = match dir {
        Some(d) => write_spool(
            d,
            &text,
            &sess.audio,
            origin,
            sess.bare,
            sess.heard_ms,
            extras,
        ),
        None => now_ms() as u64,
    };
    let wait_s = spooled_ms.saturating_sub(sess.heard_ms) as f64 / 1000.0;
    let silence_s = sess.silence_s.unwrap_or(silence_s);
    format!(
        "t={now:.1} SESSION audio_s={:.1} text={text:?} origin={}{}{} silence_s={silence_s:.2} decode_s={:.2} wait_s={wait_s:.2}",
        sess.audio.len() as f32 / SR as f32,
        origin.as_str(),
        if sess.bare { " bare=yes" } else { "" },
        if sess.early { " early=yes" } else { "" },
        sess.decode_s
    )
}

/// Longest a `MIC_UNMUTE_CMD` may run before it is killed, so a stuck `wpctl` cannot stop the
/// listener from reading the microphone.
const UNMUTE_TIMEOUT: Duration = Duration::from_secs(5);

/// Run `cmd` with `sh -c`, with no stdin and its output thrown away. `Ok` when it exits 0,
/// else the reason as `exit <code>`, `killed by a signal`, `timed out after 5s` (it is
/// killed) or `could not start: <error>`.
fn run_unmute(cmd: &str) -> Result<(), String> {
    let mut child = Command::new("sh")
        .args(["-c", cmd])
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
        .map_err(|e| format!("could not start: {e}"))?;
    let start = Instant::now();
    loop {
        match child.try_wait() {
            Ok(Some(status)) if status.success() => return Ok(()),
            Ok(Some(status)) => return Err(exit_reason(status)),
            Ok(None) if start.elapsed() >= UNMUTE_TIMEOUT => {
                let _ = child.kill();
                let _ = child.wait();
                return Err(format!("timed out after {}s", UNMUTE_TIMEOUT.as_secs()));
            }
            Ok(None) => std::thread::sleep(Duration::from_millis(20)),
            Err(e) => return Err(format!("could not wait: {e}")),
        }
    }
}

/// Why a finished unmute command counts as failed: its exit code, or a signal.
fn exit_reason(status: std::process::ExitStatus) -> String {
    match status.code() {
        Some(code) => format!("exit {code}"),
        None => "killed by a signal".to_string(),
    }
}

/// Write the control file `.mic-silent` (through a temp file and a rename, so the relay never
/// reads half a line): one line, `unmuted` when the unmute command ran and succeeded, else
/// `silent`. The relay reads and deletes it.
fn write_mic_silent(path: &str, unmuted: bool) {
    let tmp = format!("{path}.tmp");
    let body = if unmuted { "unmuted\n" } else { "silent\n" };
    if std::fs::write(&tmp, body).is_ok() {
        let _ = std::fs::rename(&tmp, path);
    }
}

/// Act on a [`SilenceEvent`] and return the event lines to log. On `Silent`: the `MIC SILENT`
/// line, then, if `MIC_UNMUTE_CMD` is set, run it and add `MIC UNMUTE ran` or `MIC UNMUTE
/// failed (<reason>)`, then write `.mic-silent` (when there is a spool directory) for the
/// relay. On `Recovered`: the `MIC OK` line.
fn on_mic_event(event: SilenceEvent, now: f64, cfg: &Config) -> Vec<String> {
    match event {
        SilenceEvent::None => Vec::new(),
        SilenceEvent::Silent { secs } => {
            let mut lines = vec![format!(
                "t={now:.1} MIC SILENT (digital silence for {secs:.0}s)"
            )];
            let unmuted = cfg.mic_unmute_cmd.as_deref().map(run_unmute);
            match &unmuted {
                None => {}
                Some(Ok(())) => lines.push(format!("t={now:.1} MIC UNMUTE ran")),
                Some(Err(why)) => lines.push(format!("t={now:.1} MIC UNMUTE failed ({why})")),
            }
            if let Some(f) = &cfg.mic_silent_file {
                write_mic_silent(f, matches!(unmuted, Some(Ok(()))));
            }
            lines
        }
        SilenceEvent::Recovered { secs } => vec![format!("t={now:.1} MIC OK after {secs:.0}s")],
    }
}

/// Play a clip on `sink` in the background (reaped, so no zombies). True when the player
/// started.
fn spawn_player(sink: &str, wav: &str) -> bool {
    let child = Command::new("pw-play")
        .args(["--target", sink, wav])
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn();
    let Ok(mut child) = child else {
        return false;
    };
    std::thread::spawn(move || {
        let _ = child.wait();
    });
    true
}

/// The listener: audio pipeline state plus the models.
struct Listener {
    cfg: Config,
    rec: OfflineRecognizer,
    kws: KeywordSpotter,
    vad: Option<VoiceActivityDetector>,
    stream: OnlineStream,
    /// Samples read; the follow-up window runs on audio time.
    audio_n: usize,
    /// Running noise floor.
    floor: NoiseFloor,
    /// Digital silence on the input (a muted or dead microphone).
    silence: SilenceWatch,
    meter: Meter,
    /// Audio of the utterance being captured, if one is open.
    capture: Option<Vec<f32>>,
    end: Endpoint,
    /// Last `RING_S` seconds, for the lead-in of a new capture.
    ring: VecDeque<f32>,
    /// Audio times at which the spotter fired and no utterance has claimed yet.
    hits: KwsHits,
    session: Option<Session>,
    /// Unix ms at which the utterance being routed ended (capture close minus the silence that
    /// closed it) and its decode seconds, for the session it joins.
    utt_heard_ms: u64,
    utt_decode_s: f64,
    /// Where speech needs no wake word: opened by a wake phrase or the relay's `.arm` (which
    /// only lengthens a wake or follow window that is already open).
    window: Window,
    deaf_until: f64,
    /// Barge-in checkpoints passed for this utterance (at 1.2 s and 2.4 s).
    barge_checks: u8,
    /// Early close state of the open capture.
    early: EarlyState,
    /// Audio time at which the open capture began (its lead-in included).
    capture_start: f64,
}

/// How a capture ended: by the end-of-utterance silence, by `MAX_UTTERANCE_S`, or early.
struct Ended {
    /// Silence closed it (see [`heard_at_ms`]); false for `MAX_UTTERANCE_S`.
    by_silence: bool,
    /// The seconds of silence that closed it: `END_SILENCE_S`, or what an early close waited.
    silence_s: f64,
    /// The command that closed it early.
    early: Option<Intent>,
}

/// Whether the final transcript of a capture closed early (`ended`) joined the open session,
/// which had `before` commands pushed and has `after` now: only then is there a session to spool
/// at once. A transcript that was dropped or went to a heard command leaves the count alone.
fn joined_after_early(ended: &Ended, before: u32, after: u32) -> bool {
    ended.early.is_some() && after > before
}

impl Listener {
    fn new(
        cfg: Config,
        rec: OfflineRecognizer,
        kws: KeywordSpotter,
        vad: Option<VoiceActivityDetector>,
    ) -> Self {
        let stream = kws.create_stream();
        let silence = SilenceWatch::new(cfg.mic_silent_s);
        Listener {
            cfg,
            rec,
            kws,
            vad,
            stream,
            audio_n: 0,
            floor: NoiseFloor::new(),
            silence,
            meter: Meter::default(),
            capture: None,
            end: Endpoint::default(),
            ring: VecDeque::with_capacity(RING_S * SR as usize),
            hits: KwsHits::default(),
            session: None,
            utt_heard_ms: 0,
            utt_decode_s: 0.0,
            window: Window::closed(),
            deaf_until: 0.0,
            barge_checks: 0,
            early: EarlyState::new(0.0),
            capture_start: 0.0,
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

    /// Handle one 100 ms chunk. The spotter hears every chunk first, so a keyword hit for this
    /// chunk is known before a capture that ends in it is routed.
    fn step(&mut self, s: &[f32]) {
        let rms = rms_of(s);
        let rdb = db(rms);
        self.watch_mic(s);
        self.update_meter(s, rms);
        // dispatch waits while he is speaking: a capture in progress joins the session
        if self.capture.is_none() {
            self.poll_arm_file();
        }
        self.poll_follow_file();
        self.close_idle_session();
        self.feed_spotter(s);
        if self.capture.is_some() {
            self.continue_capture(s, rdb);
        } else {
            self.listen_for_sound(s, rdb);
        }
        // Every chunk, during captures too, so the half-second lead-in of a capture that
        // starts right after another one is the audio that really came before it (it used
        // to be stale: the ring was only filled between captures).
        self.remember(s);
    }

    /// No capture is open: follow the noise floor and start a capture on a loud sound.
    fn listen_for_sound(&mut self, s: &[f32], rdb: f32) {
        self.floor.update(rdb);
        self.begin_loud_capture(s, rdb);
    }

    /// Feed the digital-silence watch a chunk (every sample exactly 0.0 counts as silent) and
    /// act on its events.
    fn watch_mic(&mut self, s: &[f32]) {
        let now = self.now_s();
        let event = self.silence.feed(s.iter().all(|&x| x == 0.0), now);
        for line in on_mic_event(event, now, &self.cfg) {
            log_event(&line);
        }
    }

    /// Keep a chunk in the ring buffer, from which a later capture takes its lead-in.
    fn remember(&mut self, s: &[f32]) {
        for x in s {
            if self.ring.len() == RING_S * SR as usize {
                self.ring.pop_front();
            }
            self.ring.push_back(*x);
        }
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
        if self.cfg.levels && r > self.floor.db() + 10.0 {
            log_event(&format!(
                "t={:.0} sound rms={r:.0}dBFS peak={:.0}dBFS floor={:.0}",
                self.now_s(),
                db(self.meter.peak),
                self.floor.db()
            ));
        }
        self.meter = Meter::default();
    }

    /// Add a chunk to the open capture and end it when the speaker stops.
    fn continue_capture(&mut self, s: &[f32], rdb: f32) {
        let speech = self.is_speech(s, rdb);
        // chunks without speech keep feeding the floor: in a capture storm every chunk is
        // inside a capture, and the floor would otherwise move once per capture
        self.floor.update_in_capture(speech, rdb);
        let Some(c) = self.capture.as_mut() else {
            return;
        };
        c.extend_from_slice(s);
        let secs = c.len() as f32 / SR as f32;
        self.end.push(speech);
        let early = self.tick_partials(secs);
        if let Some(ended) = self.capture_end(secs, early) {
            self.finish_capture(secs, ended);
        }
    }

    /// Whether the capture ends at this chunk: early (the command `early` is complete and the
    /// silence is confirmed), by `END_SILENCE_S` of silence, or at `MAX_UTTERANCE_S`.
    fn capture_end(&self, secs: f32, early: Option<Intent>) -> Option<Ended> {
        if early.is_some() {
            let silence_s = self.end.quiet() as f64 * CHUNK_S;
            return Some(Ended {
                by_silence: true,
                silence_s,
                early,
            });
        }
        let by_silence = self.end.ended(self.cfg.end_quiet);
        (by_silence || secs >= self.cfg.max_s).then_some(Ended {
            by_silence,
            silence_s: self.cfg.end_silence_s,
            early: None,
        })
    }

    /// Is he speaking in this chunk: the Silero VAD when there is one, else the level.
    fn is_speech(&self, s: &[f32], rdb: f32) -> bool {
        let Some(v) = &self.vad else {
            return rdb > self.floor.db() + 8.0;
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

    /// Decode the open capture so far (a partial transcript) at most once for this chunk, for
    /// whichever of the two users wants one: barge-in ([`Listener::barge_due`]) and the early
    /// close ([`Listener::early_due`]). Returns the command that closes the capture early, if any.
    fn tick_partials(&mut self, secs: f32) -> Option<Intent> {
        let barge = self.barge_due(secs);
        let early = self.early_due(secs);
        if barge || early {
            let partial = self.partial_decode();
            if barge {
                self.try_barge_in(&partial);
            }
            if self.cfg.early.on {
                let conversation = self.in_conversation();
                self.early.record(secs as f64, &partial, conversation);
            }
        }
        self.early_verdict(secs)
    }

    /// The partial transcript of the open capture, lower case; under `LISTEN_DEBUG` it is logged.
    fn partial_decode(&self) -> String {
        let Some(c) = &self.capture else {
            return String::new();
        };
        let partial = transcribe(&self.rec, c).to_lowercase();
        if self.cfg.debug {
            log_event(&format!("dbg partial={partial:?}"));
        }
        partial
    }

    /// Barge-in checkpoints: at 1.2 s and 2.4 s into the utterance. True when this chunk is one
    /// and a partial is wanted: Iris is speaking (the relay keeps `.speaking`).
    fn barge_due(&mut self, secs: f32) -> bool {
        if self.barge_checks >= 2 || secs < 1.2 * (self.barge_checks + 1) as f32 {
            return false;
        }
        self.barge_checks += 1;
        let (Some(sp), Some(_)) = (&self.cfg.speaking_file, &self.cfg.barge_file) else {
            return false;
        };
        Path::new(sp).exists()
    }

    /// Barge-in: once a partial transcript of the utterance holds her name (Iris), starts with a
    /// "Friday" wake or holds a stop word, touch `.barge` so the relay stops talking. Other
    /// speech (a TV) does not interrupt her.
    fn try_barge_in(&mut self, partial: &str) {
        let Some(bf) = &self.cfg.barge_file else {
            return;
        };
        if barge_words(partial) {
            self.barge_checks = 2;
            let _ = std::fs::write(bf, b"");
            log_event(&format!("t={:.1} BARGE-IN", self.now_s()));
        }
    }

    /// Whether the capture belongs to his own wake or follow conversation: such a session is
    /// open, or a follow window (not an answer window) covered the start of the capture.
    fn in_conversation(&self) -> bool {
        let own = self
            .session
            .as_ref()
            .is_some_and(|s| s.view().is_conversation());
        own || (!self.window.armed() && self.window.covers(self.capture_start))
    }

    /// Whether the early close wants a partial at this chunk ([`EarlyState::poll_due`]).
    fn early_due(&self, secs: f32) -> bool {
        self.early.poll_due(
            &self.cfg.early,
            secs as f64,
            self.end.quiet(),
            self.in_conversation(),
            self.end.heard(),
            self.hits.any(self.capture_start, self.now_s()),
        )
    }

    /// The command to close the capture on at this chunk, if the latest partial is a complete
    /// one and the silence that confirms it has come ([`EarlyState::decide`]).
    fn early_verdict(&mut self, secs: f32) -> Option<Intent> {
        let quiet = self.end.quiet();
        match self.early.decide(&self.cfg.early, secs as f64, quiet) {
            EarlyAction::Close(intent) => Some(intent),
            _ => None,
        }
    }

    /// Close the capture: collect the spotter's last hits, transcribe it (unless it held no
    /// speech), then restart the spotter stream.
    /// `ended` says how it closed (see [`heard_at_ms`]); an early close logs `EARLY` and, once
    /// the final transcript is routed, spools the session at once ([`Listener::dispatch_early`]).
    fn finish_capture(&mut self, secs: f32, ended: Ended) {
        let Some(c) = self.capture.take() else {
            return;
        };
        // read before the spotter flush and the decode, which are not part of his speech
        let heard_ms = heard_at_ms(now_ms() as u64, ended.by_silence, ended.silence_s);
        if let Some(intent) = &ended.early {
            let line = format!(
                "t={:.1} EARLY intent={} after_s={secs:.1}",
                self.now_s(),
                intent.name
            );
            log_event(&line);
        }
        // Safety margin, not covered by a test: on the 29 real calls every hit arrived before
        // the capture closed, so the flush has not yet been seen to add one.
        self.flush_spotter();
        let now = self.now_s();
        let hit = self.hits.take(now - secs as f64, now);
        if skip_decode(self.vad.is_some(), self.end.heard()) {
            log_event(&format!("t={now:.1} ignored (no speech)"));
        } else {
            let pushes = self.pushes();
            self.handle_utterance(&c, secs, hit, heard_ms);
            if joined_after_early(&ended, pushes, self.pushes()) {
                self.dispatch_early(ended.silence_s);
            }
        }
        self.stream = self.kws.create_stream();
        log_event("LISTENING");
    }

    /// Commands pushed into the open session so far (0 with none open).
    fn pushes(&self) -> u32 {
        self.session.as_ref().map_or(0, |s| s.pushes)
    }

    /// After an early close: the final transcript joined the open session. When the session is
    /// now a command that may be spooled at once ([`Session::confirm_early`]) it is, without
    /// waiting for `DISPATCH_S`; else (the final decode read something else) it waits and is
    /// dispatched as usual, its `SESSION` line still giving the silence the capture waited.
    fn dispatch_early(&mut self, silence_s: f64) {
        let now = self.now_s();
        let confirmed = self
            .session
            .as_mut()
            .is_some_and(|s| s.confirm_early(silence_s));
        if confirmed {
            self.dispatch_session(now);
        } else {
            log_event(&format!(
                "t={now:.1} EARLY unconfirmed (final text is not a finished command)"
            ));
        }
    }

    /// Transcribe a finished utterance and route it by what it says. `hit` says whether the
    /// spotter fired inside the utterance's window.
    fn handle_utterance(&mut self, c: &[f32], secs: f32, hit: bool, heard_ms: u64) {
        let t1 = Instant::now();
        let text = transcribe(&self.rec, c);
        let now = self.now_s();
        let decode_s = t1.elapsed().as_secs_f64();
        self.utt_decode_s = decode_s;
        self.utt_heard_ms = heard_ms;
        if !self.cfg.wake_text {
            log_event(&format!(
                "t={now:.1} SPEECH audio_s={secs:.1} decode_s={decode_s:.2} text={:?}",
                text.trim()
            ));
            return;
        }
        let dec = format!("audio_s={secs:.1} decode_s={decode_s:.2}");
        let decision = route_utterance_kws(
            &text,
            secs as f64,
            now - secs as f64,
            &self.window,
            self.session.as_ref().map(Session::view),
            &self.cfg.limits,
            KwsGate {
                mode: self.cfg.kws_mode,
                hit,
            },
        );
        self.log_gate(&decision, hit, now);
        // the only place a wake phrase opens or extends the follow window
        self.window.after(&decision.route, now, self.cfg.follow_s);
        match decision.route {
            Route::WakeCommand(cmd) => self.on_wake_command(&text, c, now, &dec, cmd),
            Route::BareWake => self.on_bare_wake(&text, c, now, &dec, decision.strength),
            Route::FollowUp => self.on_follow_up(&text, c, now, &dec),
            Route::Heard => self.on_heard(&text, c, now),
            Route::Ignored => self.on_ignored(&text, c, now, &dec),
        }
    }

    /// `KWS_MODE=shadow`: one line per wake with its strength and whether the spotter heard it,
    /// so recall and false wakes can be compared with and without the gate. `enforce`: one line
    /// per weak wake it set aside. No transcript in either.
    fn log_gate(&self, d: &Decision, hit: bool, now: f64) {
        let Some(strength) = d.strength else {
            return;
        };
        let kws = if hit { "yes" } else { "no" };
        match self.cfg.kws_mode {
            KwsMode::Shadow => log_event(&format!(
                "t={now:.1} SHADOW {} wake kws={kws}",
                strength.as_str()
            )),
            KwsMode::Enforce if d.dropped => log_event(&format!(
                "t={now:.1} ENFORCE {} wake dropped kws={kws}",
                strength.as_str()
            )),
            _ => {}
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
        let (heard_ms, decode_s) = (self.utt_heard_ms, self.utt_decode_s);
        let ss = self.wake_session();
        ss.push(cmd.clone(), c, now);
        ss.timed(heard_ms, decode_s);
        log_event(&format!("t={now:.1} WAKE {dec} command={cmd:?}"));
    }

    /// A wake phrase alone: acknowledge and wait for the command. The session is marked
    /// `bare` only for a name wake (`strength`) whose acknowledgement clip really played.
    fn on_bare_wake(
        &mut self,
        text: &str,
        c: &[f32],
        now: f64,
        dec: &str,
        strength: Option<WakeStrength>,
    ) {
        self.save_conversation("wake", text, c);
        let acked = self.play_ack(now);
        self.wake_session()
            .bare_wake(c, bare_wake_counts(strength, acked));
        log_event(&format!("t={now:.1} WAKE {dec} (waiting for command)"));
    }

    /// ACK_WAV + ACK_SINK: after a bare wake phrase, say a short "Yes?" so he knows she heard;
    /// the mic ignores sound for ACK_DEAF_S so the ack itself is never taken as a command.
    /// True when the clip was started; false when it was skipped (she is speaking, no clip is
    /// set or readable) or the player could not start.
    fn play_ack(&mut self, now: f64) -> bool {
        // no ack while Iris is already talking (replies stay one at a time)
        let talking = self
            .cfg
            .speaking_file
            .as_ref()
            .is_some_and(|f| Path::new(f).exists());
        let Some((src, sink)) = self.cfg.ack.as_ref().filter(|_| !talking) else {
            return false;
        };
        let Some((wav, ack_len)) = pick_ack(src) else {
            return false;
        };
        let started = spawn_player(sink, &wav);
        self.deaf_until = now + ack_len + self.cfg.ack_deaf;
        started
    }

    /// Speech without a wake phrase: inside the window a wake or the relay opened, or the
    /// next phrase of a wake or follow session still open. It joins the open session (or
    /// starts one) but leaves the window as it is. It is saved for training only when the
    /// session is his own wake or follow conversation; speech in an answer window that no
    /// wake or follow session backs may be the TV and is never kept.
    fn on_follow_up(&mut self, text: &str, c: &[f32], now: f64, dec: &str) {
        // the window keeps its kind: a follow-up to an armed session is still armed-only
        let in_follow = !self.window.armed();
        let (heard_ms, decode_s) = (self.utt_heard_ms, self.utt_decode_s);
        let ss = self.open_session(in_follow);
        ss.push(text.trim().to_string(), c, now);
        ss.timed(heard_ms, decode_s);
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
            write_spool(
                d,
                text,
                c,
                Origin::Heard,
                false,
                self.utt_heard_ms,
                Extras::of(self.cfg.early.on),
            );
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

    /// The relay touches `.follow` once a reply has been spoken to the end: his follow-up
    /// needs no wake word for FOLLOW_S seconds, as after a wake phrase. Polled twice a second,
    /// also while a capture is open (an utterance he began as she finished is covered: the
    /// window is checked against when it started). Opens no session: his words do. An open
    /// answer window is left alone, see [`Window::follow`].
    fn poll_follow_file(&mut self) {
        let Some(f) = &self.cfg.follow_file else {
            return;
        };
        if self.audio_n % (SR as usize / 2) < CHUNK && std::fs::remove_file(f).is_ok() {
            let now = self.now_s();
            let before = self.window;
            self.window.follow(now, self.cfg.follow_s);
            if self.window == before && self.window.armed() {
                log_event(&format!("t={now:.1} FOLLOW (answer window kept)"));
            } else {
                log_event(&format!(
                    "t={now:.1} FOLLOW (reply spoken, window ends t={:.1})",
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
        self.dispatch_session(now);
    }

    /// Take the open session and write it to the spool, logging its `SESSION` line.
    fn dispatch_session(&mut self, now: f64) {
        let Some(sess) = self.session.take() else {
            return;
        };
        log_event(&spool_session(
            self.cfg.spool_dir.as_deref(),
            &sess,
            now,
            self.cfg.end_silence_s,
            self.cfg.early.on,
        ));
    }

    /// LISTEN_ALL / WAKE_TEXT: any loud sound starts a capture, with half a second of lead-in.
    /// Returns true when a capture began.
    fn begin_loud_capture(&mut self, s: &[f32], rdb: f32) -> bool {
        let loud = self.floor.triggers(rdb) && self.now_s() >= self.deaf_until;
        if !(self.cfg.all && loud) {
            return false;
        }
        let skip = self.ring.len().saturating_sub(SR as usize / 2);
        let mut c: Vec<f32> = self.ring.iter().skip(skip).copied().collect();
        c.extend_from_slice(s);
        // without a VAD the level that started the capture is itself the speech evidence
        let heard = self.seed_vad(&c) || self.vad.is_none();
        let start_s = c.len() as f64 / SR as f64;
        self.capture_start = self.now_s() - start_s;
        self.early = EarlyState::new(start_s);
        self.capture = Some(c);
        self.end = Endpoint::new(true);
        if heard {
            self.end.push(true);
        }
        self.barge_checks = 0;
        true
    }

    /// Feed one chunk to the keyword spotter, during a capture too.
    fn feed_spotter(&mut self, s: &[f32]) {
        self.stream.accept_waveform(SR, s);
        self.drain_spotter(self.now_s());
    }

    /// At the end of a capture, give the spotter the silence it needs to finish a word said
    /// just before it: `KWS_TAIL_S` of zeros, stamped after the end of the capture as the
    /// evaluation did, then end the stream. The stream is replaced right after, so the zeros
    /// never mix with live audio.
    fn flush_spotter(&mut self) {
        let silence = vec![0.0f32; CHUNK];
        let end = self.now_s();
        for i in 1..=quiet_chunks(KWS_TAIL_S) {
            self.stream.accept_waveform(SR, &silence);
            self.drain_spotter(end + i as f64 * CHUNK_S);
        }
        self.stream.input_finished();
        self.drain_spotter(end + KWS_TAIL_S);
    }

    /// Decode what the spotter can and take its hits, stamping them with audio time `t`.
    fn drain_spotter(&mut self, t: f64) {
        while self.kws.is_ready(&self.stream) {
            self.kws.decode(&self.stream);
            let Some(r) = self.kws.get_result(&self.stream) else {
                continue;
            };
            if !r.keyword.is_empty() {
                self.on_keyword(t, &r);
            }
        }
    }

    /// The spotter fired: remember the audio time and restart its search.
    fn on_keyword(&mut self, t: f64, r: &KeywordResult) {
        self.kws.reset(&self.stream);
        self.hits.record(t);
        log_event(&format!("t={t:.1} KWS keyword={}", r.keyword));
        if self.cfg.debug {
            log_event(&format!("dbg start={} ts={:?}", r.start_time, r.timestamps));
        }
    }
}

fn main() -> Result<()> {
    let a: Vec<String> = std::env::args().collect();
    if a.len() != 4 {
        bail!("usage: {} <kws-dir> <keywords.txt> <parakeet-dir>", a[0]);
    }
    let cfg = load_config()?;
    let (kws, ready) = build_spotter(&a[1], &a[2], cfg.kws_mode)?;
    let hotwords = hotwords_from_env()?;
    let rec = build_recognizer(&a[3], &hotwords)?;
    log_event(&ready);
    log_event(&hotwords.log_line());
    let vad = cfg.vad_model.as_deref().map(build_vad).transpose()?;
    if vad.is_some() {
        log_event(&format!("VAD silero end_silence_chunks={}", cfg.end_quiet));
    }
    Listener::new(cfg, rec, kws, vad).run();
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn on() -> Hotwords {
        Hotwords::On {
            file: "/d/hotwords-iris.txt".into(),
            vocab: "/d/bpe.vocab".into(),
            score: hotwords_score(None).unwrap(),
        }
    }

    #[test]
    fn hotwords_on_sets_every_field_the_boost_needs() {
        let rc = recognizer_config("/m", &on());
        assert_eq!(rc.decoding_method.as_deref(), Some("modified_beam_search"));
        assert_eq!(rc.max_active_paths, 1, "the default of 4 drops words");
        assert_eq!(rc.hotwords_file.as_deref(), Some("/d/hotwords-iris.txt"));
        assert_eq!(
            rc.hotwords_score, 2.5,
            "the Rust default of 0.0 boosts nothing"
        );
        assert_eq!(rc.model_config.modeling_unit.as_deref(), Some("bpe"));
        assert_eq!(rc.model_config.bpe_vocab.as_deref(), Some("/d/bpe.vocab"));
    }

    #[test]
    fn the_model_files_are_the_same_with_and_without_hotwords() {
        let (a, b) = (
            recognizer_config("/m", &on()),
            recognizer_config("/m", &Hotwords::Off("test".into())),
        );
        assert_eq!(a.model_config.tokens.as_deref(), Some("/m/tokens.txt"));
        assert_eq!(a.model_config.tokens, b.model_config.tokens);
        assert_eq!(
            a.model_config.model_type.as_deref(),
            Some("nemo_transducer")
        );
        assert_eq!(
            a.model_config.transducer.encoder.as_deref(),
            Some("/m/encoder.int8.onnx")
        );
    }

    #[test]
    fn without_hotwords_the_decoding_stays_greedy() {
        let rc = recognizer_config("/m", &Hotwords::Off("test".into()));
        assert_eq!(rc.decoding_method, None);
        assert_eq!(rc.hotwords_file, None);
        assert_eq!(rc.model_config.modeling_unit, None);
        assert_eq!(rc.model_config.bpe_vocab, None);
    }

    #[test]
    fn the_unmute_command_runs_through_sh_and_reports_its_exit() {
        assert_eq!(run_unmute("true"), Ok(()));
        assert_eq!(run_unmute("exit 3"), Err("exit 3".to_string()));
        // sh -c, so a pipeline and a quoted argument work
        assert_eq!(run_unmute("echo 'a b' | grep -q 'a b'"), Ok(()));
        // nothing is inherited from stdin: reading it ends at once instead of eating audio
        assert_eq!(run_unmute("[ -z \"$(cat)\" ]"), Ok(()));
        let err = run_unmute("kill -9 $$").unwrap_err();
        assert_eq!(err, "killed by a signal");
    }

    #[test]
    fn the_mic_silent_file_holds_one_word_and_leaves_no_temp_file() {
        let dir = std::env::temp_dir().join(format!("iris-listen-mic-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let path = format!("{}/.mic-silent", dir.display());
        write_mic_silent(&path, false);
        assert_eq!(std::fs::read_to_string(&path).unwrap(), "silent\n");
        write_mic_silent(&path, true);
        assert_eq!(std::fs::read_to_string(&path).unwrap(), "unmuted\n");
        assert!(!Path::new(&format!("{path}.tmp")).exists());
        std::fs::remove_dir_all(&dir).unwrap();
    }

    /// A config with only the microphone watchdog settings; the rest is default.
    fn mic_cfg(cmd: Option<&str>, file: Option<&str>) -> Config {
        let mut cfg = load_config().expect("the default config loads");
        cfg.mic_unmute_cmd = cmd.map(str::to_string);
        cfg.mic_silent_file = file.map(str::to_string);
        cfg
    }

    #[test]
    fn a_silent_mic_is_logged_unmuted_and_reported_to_the_relay() {
        let dir = std::env::temp_dir().join(format!("iris-listen-ev-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let file = format!("{}/.mic-silent", dir.display());
        let silent = SilenceEvent::Silent { secs: 10.0 };
        let word = || std::fs::read_to_string(&file).unwrap();
        let _ = std::fs::remove_file(&file);

        // detect and report only: no command, the relay is told `silent`
        let lines = on_mic_event(silent, 42.04, &mic_cfg(None, Some(&file)));
        assert_eq!(lines, ["t=42.0 MIC SILENT (digital silence for 10s)"]);
        assert_eq!(word(), "silent\n");

        // the command ran: `unmuted`
        let lines = on_mic_event(silent, 42.04, &mic_cfg(Some("true"), Some(&file)));
        assert_eq!(
            lines,
            [
                "t=42.0 MIC SILENT (digital silence for 10s)",
                "t=42.0 MIC UNMUTE ran"
            ]
        );
        assert_eq!(word(), "unmuted\n");

        // the command failed: back to `silent`
        let lines = on_mic_event(silent, 42.04, &mic_cfg(Some("exit 2"), Some(&file)));
        assert_eq!(lines[1], "t=42.0 MIC UNMUTE failed (exit 2)");
        assert_eq!(word(), "silent\n");

        // no spool directory: the lines only, nothing written
        let _ = std::fs::remove_file(&file);
        let lines = on_mic_event(silent, 42.04, &mic_cfg(Some("true"), None));
        assert_eq!(lines.len(), 2);
        assert!(!Path::new(&file).exists());

        // sound again, and the idle event, write nothing
        let lines = on_mic_event(
            SilenceEvent::Recovered { secs: 7200.4 },
            7300.0,
            &mic_cfg(Some("true"), Some(&file)),
        );
        assert_eq!(lines, ["t=7300.0 MIC OK after 7200s"]);
        assert!(
            on_mic_event(SilenceEvent::None, 1.0, &mic_cfg(Some("true"), Some(&file))).is_empty()
        );
        assert!(!Path::new(&file).exists());
        std::fs::remove_dir_all(&dir).unwrap();
    }

    /// What `wake_session()` gives a handler: a session that holds a wake phrase.
    fn wake_session() -> Session {
        Session {
            woke: true,
            ..Session::default()
        }
    }

    /// What `on_bare_wake` passes for a name wake whose acknowledgement clip played.
    fn acked_name() -> bool {
        bare_wake_counts(Some(WakeStrength::Name), true)
    }

    /// The one json in `dir`, if any; removes `dir`.
    fn take_json(dir: &std::path::Path) -> Option<String> {
        let json = std::fs::read_dir(dir)
            .unwrap()
            .map(|e| e.unwrap().path())
            .find(|p| p.extension().is_some_and(|x| x == "json"))
            .map(|p| std::fs::read_to_string(p).unwrap());
        std::fs::remove_dir_all(dir).unwrap();
        json
    }

    /// Spool `sess` into a fresh directory: the `SESSION` line and the one json written, if any.
    fn spooled(name: &str, sess: &Session) -> (String, Option<String>) {
        spooled_with(name, sess, true)
    }

    /// [`spooled`] with `EARLY` on (`early_on`) or off.
    fn spooled_with(name: &str, sess: &Session, early_on: bool) -> (String, Option<String>) {
        let dir = std::env::temp_dir().join(format!("iris-listen-{name}-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        let line = spool_session(dir.to_str(), sess, 12.0, 0.6, early_on);
        let json = take_json(&dir);
        (line, json)
    }

    /// A wake session holding `texts`, one utterance each.
    fn command_session(texts: &[&str]) -> Session {
        let mut sess = wake_session();
        for (i, t) in texts.iter().enumerate() {
            sess.push(t.to_string(), &[0.1f32; 1600], 12.0 + i as f64);
        }
        sess.timed(1000, 0.11);
        sess
    }

    #[test]
    fn an_early_session_says_so_and_carries_its_intent() {
        let mut sess = command_session(&["What time is it?"]);
        sess.early = true;
        sess.silence_s = Some(0.2);
        let (line, json) = spooled("early", &sess);
        let json = json.expect("the session is written");
        let tail = ",\"early\":true,\"intent\":{\"name\":\"time\",\"args\":{}}}\n";
        assert!(json.ends_with(tail), "{json}");
        assert!(
            line.contains(" origin=wake early=yes silence_s=0.20 "),
            "{line}"
        );
    }

    #[test]
    fn a_session_spooled_the_normal_way_carries_the_intent_but_not_early() {
        let sess = command_session(&["Set a timer for 5 minutes."]);
        let (line, json) = spooled("normal-intent", &sess);
        let json = json.expect("the session is written");
        let intent =
            "\"intent\":{\"name\":\"timer_set\",\"args\":{\"n\":\"5\",\"u\":\"minutes\"}}}\n";
        assert!(json.ends_with(intent), "{json}");
        assert!(!json.contains("early"), "{json}");
        assert!(line.contains(" origin=wake silence_s=0.60 "), "{line}");
        assert!(!line.contains("early"), "{line}");
    }

    #[test]
    fn a_session_that_is_not_a_command_has_no_intent() {
        for texts in [
            &["Tell me about the weather."][..],
            &["Pause the music and"][..],
        ] {
            let (_, json) = spooled("no-intent", &command_session(texts));
            let json = json.expect("the session is written");
            assert!(
                !json.contains("intent") && !json.contains("early"),
                "{json}"
            );
        }
    }

    #[test]
    fn the_intent_is_read_from_the_whole_session_text() {
        let sess = command_session(&["Pause the", "music."]);
        assert_eq!(sess.closable_intent().map(|i| i.name), Some("pause"));
        assert_eq!(command_session(&["Pause the"]).closable_intent(), None);
        assert_eq!(
            command_session(&["Pause the music", "and"]).closable_intent(),
            None
        );
        assert_eq!(command_session(&[]).closable_intent(), None);
        assert_eq!(command_session(&["Pause", "the music", "and"]).pushes, 3);
    }

    /// A session of the given origin holding `text`.
    fn origin_session(origin: Origin, text: &str) -> Session {
        let mut sess = Session::default();
        match origin {
            Origin::Wake => sess.woke = true,
            Origin::Follow => sess.opened_in_follow = true,
            Origin::Armed | Origin::Heard => {}
        }
        sess.push(text.to_string(), &[0.1f32; 1600], 12.0);
        sess.timed(1000, 0.11);
        assert!(origin == Origin::Heard || sess.origin() == origin);
        sess
    }

    /// The json `write_spool` writes for a lone `heard` command (never a session).
    fn heard_json(name: &str, text: &str, extras: Extras) -> String {
        let dir = std::env::temp_dir().join(format!("iris-listen-{name}-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        let d = dir.to_str().unwrap();
        write_spool(d, text, &[0.1; 1600], Origin::Heard, false, 1000, extras);
        let json = take_json(&dir);
        json.expect("the json is written")
    }

    /// The spooled json for `text` said in a session of `origin`, with `EARLY` on.
    fn json_of(name: &str, origin: Origin, text: &str) -> String {
        if origin == Origin::Heard {
            return heard_json(name, text, Extras::Intent);
        }
        spooled(name, &origin_session(origin, text))
            .1
            .expect("the session is written")
    }

    #[test]
    fn early_off_spools_exactly_the_old_json() {
        let sess = command_session(&["What time is it?"]);
        let (line, json) = spooled_with("early-off", &sess, false);
        let json = json.expect("the session is written");
        let (head, tail) = json.split_once("\"spooled_ms\":").expect("spooled_ms");
        assert!(
            head.starts_with("{\"text\":\"What time is it?\",\"audio\":\""),
            "{json}"
        );
        assert!(
            head.ends_with(".wav\",\"origin\":\"wake\",\"heard_ms\":1000,"),
            "{json}"
        );
        let digits = tail.strip_suffix("}\n").expect("the json ends there");
        assert!(digits.bytes().all(|b| b.is_ascii_digit()), "{json}");
        assert!(
            !json.contains("intent") && !json.contains("early"),
            "{json}"
        );
        assert!(!line.contains("early"), "{line}");
        // heard commands are written by `write_spool` with the same switch
        assert!(!heard_json("heard-off", "Stop the song", Extras::of(false)).contains("intent"));
        let on = heard_json("heard-on", "Stop the song", Extras::of(true));
        assert!(on.contains("\"intent\":{\"name\":\"pause\""), "{on}");
    }

    #[test]
    fn the_intent_follows_the_relays_rules_for_the_sessions_origin() {
        let has = |j: &str| j.contains("\"intent\"");
        // what the relay would refuse to run locally has no intent
        assert!(!has(&json_of("o1", Origin::Armed, "What time is it?")));
        assert!(!has(&json_of("o2", Origin::Heard, "What time is it?")));
        assert!(!has(&json_of("o3", Origin::Armed, "Play some music.")));
        assert!(!has(&json_of("o4", Origin::Heard, "Play some music.")));
        assert!(!has(&json_of("o5", Origin::Follow, "Play.")));
        assert!(!has(&json_of("o6", Origin::Armed, "Pause.")));
        // and what it would run has one
        assert!(has(&json_of("o7", Origin::Wake, "Play.")));
        assert!(has(&json_of("o8", Origin::Follow, "What time is it?")));
        assert!(has(&json_of("o9", Origin::Armed, "Pause the music.")));
        assert!(has(&json_of("o10", Origin::Follow, "Play some music.")));
    }

    #[test]
    fn a_slipped_command_has_no_intent_in_the_json() {
        for text in [
            "Play sons of anarchy.",
            "Stop the time.",
            "Cancel the time.",
            "Cause the music.",
            "Stop paying.",
            "Quit.",
            "Pasue the music.",
        ] {
            let json = json_of("slip", Origin::Wake, text);
            if text == "Play sons of anarchy." {
                // the relay's own match: a name, not an artist
                assert!(
                    json.contains("\"name\":\"play_named\",\"args\":{\"q\":\"sons of anarchy\"}"),
                    "{json}"
                );
            } else {
                assert!(!json.contains("intent"), "{text:?}: {json}");
            }
        }
    }

    #[test]
    fn an_unconfirmed_early_close_reports_the_silence_it_waited() {
        // the final text is not a command that may be spooled at once
        let mut sess = command_session(&["Play Bohemian Rhapsody."]);
        assert!(!sess.confirm_early(0.4));
        assert!(!sess.early);
        let (line, json) = spooled("unconfirmed", &sess);
        assert!(line.contains(" silence_s=0.40 "), "{line}");
        assert!(!line.contains("early"), "{line}");
        let json = json.expect("the session is written");
        assert!(!json.contains("\"early\""), "{json}");
        // a later capture that closed the usual way clears it
        sess.push("More.".to_string(), &[0.1; 1600], 13.0);
        assert_eq!(sess.silence_s, None);
        for text in ["Pasue the music.", "Pause the music and", "Tell me a joke."] {
            assert!(!command_session(&[text]).confirm_early(0.4), "{text:?}");
        }
        let mut follow = origin_session(Origin::Follow, "Play.");
        assert!(
            !follow.confirm_early(0.4),
            "a bare play is not the relay's in a follow session"
        );
    }

    #[test]
    fn a_confirmed_early_close_is_spooled_early_with_the_silence_it_waited() {
        let mut sess = command_session(&["What time is it?"]);
        assert!(sess.confirm_early(0.4));
        assert!(sess.early);
        let (line, json) = spooled("confirmed", &sess);
        assert!(line.contains(" early=yes silence_s=0.40 "), "{line}");
        let json = json.expect("the session is written");
        assert!(
            json.contains("\"early\":true,\"intent\":{\"name\":\"time\""),
            "{json}"
        );
    }

    #[test]
    fn an_early_dispatch_needs_the_final_transcript_to_join_the_session() {
        let early = |n| Ended {
            by_silence: true,
            silence_s: 0.4,
            early: iris_listen::match_intent(n),
        };
        let usual = Ended {
            by_silence: true,
            silence_s: 0.6,
            early: None,
        };
        let time = early("what time is it");
        assert!(joined_after_early(&time, 0, 1));
        assert!(joined_after_early(&time, 2, 3));
        assert!(
            !joined_after_early(&time, 1, 1),
            "dropped or heard: nothing joined"
        );
        assert!(!joined_after_early(&usual, 0, 1), "not an early close");
    }

    #[test]
    fn a_bare_wake_then_its_command_is_spooled_bare() {
        let audio = [0.1f32; 1600];
        // "Iris" (acknowledged), then "all the songs for me" as a follow-up in the session
        let mut bare = wake_session();
        bare.bare_wake(&audio, acked_name());
        assert!(bare.bare && !bare.has_text());
        bare.push("All the songs for me.".into(), &audio, 12.0);
        // a further phrase joining the session does not clear the mark
        bare.push("please".into(), &audio, 13.0);
        assert!(bare.bare);
        let (line, json) = spooled("bare", &bare);
        let json = json.expect("the session is written");
        assert!(
            json.contains(",\"origin\":\"wake\",\"bare\":true,\"heard_ms\":"),
            "{json}"
        );
        assert_eq!(json.matches('\n').count(), 1, "one line: {json}");
        assert!(line.contains(" origin=wake bare=yes silence_s="), "{line}");
        // the bare wake opened a session with no command: nothing is written for it alone
        let mut alone = wake_session();
        alone.bare_wake(&audio, acked_name());
        let (line, json) = spooled("bare-alone", &alone);
        assert_eq!(line, "t=12.0 SESSION empty (wake only)");
        assert_eq!(json, None);
    }

    #[test]
    fn a_wake_with_its_command_a_follow_and_an_armed_session_are_not_bare() {
        let audio = [0.1f32; 1600];
        let mut with_command = wake_session();
        with_command.push("play some jazz".into(), &audio, 12.0);
        let mut follow = Session {
            opened_in_follow: true,
            ..Session::default()
        };
        follow.push("and the next one".into(), &audio, 12.0);
        let mut armed = Session::default();
        armed.push("yes".into(), &audio, 12.0);
        for (name, sess, origin) in [
            ("command", with_command, "wake"),
            ("follow", follow, "follow"),
            ("armed", armed, "armed"),
        ] {
            assert!(!sess.bare, "{name}");
            let (line, json) = spooled(name, &sess);
            let json = json.expect("the session is written");
            assert!(
                json.contains(&format!(",\"origin\":\"{origin}\",\"heard_ms\":")),
                "{name}: {json}"
            );
            assert!(!json.contains("bare"), "{name}: {json}");
            assert!(!line.contains("bare"), "{name}: {line}");
        }
    }

    #[test]
    fn the_session_line_and_json_carry_the_listener_timing() {
        let audio = [0.1f32; 1600];
        let mut s = wake_session();
        s.push("play some jazz".into(), &audio, 12.0);
        // his speech ended 5 s ago (wall clock), the decode took 0.43 s
        let heard = now_ms() as u64 - 5000;
        s.timed(heard, 0.43);
        let (line, json) = spooled("timing", &s);
        let json = json.expect("the session is written");
        let (head, wait) = line.split_once(" wait_s=").expect("wait_s field");
        assert!(
            head.ends_with(" origin=wake silence_s=0.60 decode_s=0.43"),
            "{line}"
        );
        let wait: f64 = wait.parse().expect("wait_s is a number");
        assert!((5.0..6.0).contains(&wait), "{line}");
        assert!(
            json.contains(&format!(",\"heard_ms\":{heard},\"spooled_ms\":")),
            "{json}"
        );
        assert!(json.ends_with("}\n"), "{json}");
        assert_eq!(json.matches('\n').count(), 1, "one line: {json}");
        // a bare session keeps the timing after its mark
        let mut b = wake_session();
        b.bare_wake(&audio, acked_name());
        b.push("play some jazz".into(), &audio, 12.0);
        b.timed(heard, 0.43);
        let (line, _) = spooled("timing-bare", &b);
        assert!(
            line.contains(" bare=yes silence_s=0.60 decode_s=0.43 wait_s="),
            "{line}"
        );
    }

    #[test]
    fn a_weak_wake_or_a_wake_without_its_ack_does_not_make_the_session_bare() {
        let audio = [0.1f32; 1600];
        for (name, strength, acked, bare) in [
            // "It is." from a TV, ack played
            ("weak-acked", WakeStrength::Weak, true, false),
            ("weak-no-ack", WakeStrength::Weak, false, false),
            // "Iris", but the clip was skipped (she was speaking, or no ACK_WAV)
            ("name-no-ack", WakeStrength::Name, false, false),
            ("name-acked", WakeStrength::Name, true, true),
        ] {
            let mut s = wake_session();
            s.bare_wake(&audio, bare_wake_counts(Some(strength), acked));
            s.push("All the songs for me.".into(), &audio, 12.0);
            assert_eq!(s.bare, bare, "{name}");
            let (line, json) = spooled(name, &s);
            let json = json.expect("the session is written");
            assert_eq!(json.contains("\"bare\":true"), bare, "{name}: {json}");
            assert_eq!(line.contains(" bare=yes"), bare, "{name}: {line}");
        }
    }

    #[test]
    fn a_bare_wake_after_a_command_does_not_make_the_session_bare() {
        let audio = [0.1f32; 1600];
        let mut s = wake_session();
        s.push("play some jazz".into(), &audio, 12.0);
        s.bare_wake(&audio, acked_name());
        assert!(!s.bare);
        assert_eq!(s.audio.len(), 1600 * 2, "its audio is still kept");
        let (line, json) = spooled("late-bare", &s);
        assert!(!json.expect("written").contains("bare"));
        assert!(!line.contains("bare"), "{line}");
    }

    #[test]
    fn the_spotter_files_are_named_by_the_stem() {
        let kc = spotter_config("/k", "/kw.txt", KWS_STEM);
        let t = &kc.model_config.transducer;
        assert_eq!(
            t.encoder.as_deref(),
            Some("/k/encoder-epoch-13-avg-2-chunk-8-left-64.onnx")
        );
        assert_eq!(
            t.decoder.as_deref(),
            Some("/k/decoder-epoch-13-avg-2-chunk-8-left-64.onnx")
        );
        assert_eq!(
            t.joiner.as_deref(),
            Some("/k/joiner-epoch-13-avg-2-chunk-8-left-64.onnx")
        );
        assert_eq!(kc.model_config.tokens.as_deref(), Some("/k/tokens.txt"));
        assert_eq!(kc.keywords_file.as_deref(), Some("/kw.txt"));
        let old = spotter_config("/k", "/kw.txt", "epoch-12-avg-2-chunk-16-left-64");
        assert_eq!(
            old.model_config.transducer.encoder.as_deref(),
            Some("/k/encoder-epoch-12-avg-2-chunk-16-left-64.onnx")
        );
    }

    /// Loading the real models (`cargo test -- --ignored`). Each test reads the directory named
    /// by an environment variable and says so when it is unset: `IRIS_TEST_KWS_DIR`
    /// (`sherpa-onnx-kws-zipformer-zh-en-3M-2025-12-20`, whose `test_wavs/` are used) and
    /// `IRIS_TEST_PARAKEET_DIR` (`sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8`).
    fn model_dir(var: &str) -> Option<String> {
        let dir = std::env::var(var).ok().filter(|d| Path::new(d).is_dir());
        if dir.is_none() {
            eprintln!("skipped: {var} does not name a directory");
        }
        dir
    }

    fn data_file(name: &str) -> String {
        format!("{}/data/{name}", env!("CARGO_MANIFEST_DIR"))
    }

    fn wav(dir: &str, name: &str) -> Vec<f32> {
        let w = sherpa_onnx::Wave::read(&format!("{dir}/test_wavs/{name}")).expect("test wav");
        assert_eq!(w.sample_rate(), SR);
        w.samples().to_vec()
    }

    /// A keyword hit: its label, the audio time of the chunk that completed it and the end of
    /// the word as the model timed it.
    type Hit = (String, f64, f64);

    /// Take the hits `kws` has ready on `stream` at audio time `t`, restarting its search after each.
    fn take_hits(kws: &KeywordSpotter, stream: &OnlineStream, t: f64, hits: &mut Vec<Hit>) {
        while kws.is_ready(stream) {
            kws.decode(stream);
            let hit = kws.get_result(stream).filter(|r| !r.keyword.is_empty());
            if let Some(r) = hit {
                let end = r.start_time + r.timestamps.last().copied().unwrap_or(0.0);
                hits.push((r.keyword, t, f64::from(end)));
                kws.reset(stream);
            }
        }
    }

    /// Feed `audio` to a fresh stream in 100 ms chunks like the listener, then `tail_chunks`
    /// chunks of silence (what it adds at the end of a capture), and return the hits.
    fn spot_hits(kws: &KeywordSpotter, audio: &[f32], tail_chunks: usize) -> Vec<Hit> {
        let stream = kws.create_stream();
        let mut hits = Vec::new();
        let silence = vec![0.0f32; CHUNK * tail_chunks];
        let mut fed = 0;
        for chunk in audio.chunks(CHUNK).chain(silence.chunks(CHUNK)) {
            stream.accept_waveform(SR, chunk);
            fed += chunk.len();
            take_hits(kws, &stream, fed as f64 / f64::from(SR), &mut hits);
        }
        hits
    }

    /// The keyword labels that fire on `audio` followed by the listener's silence.
    fn spot(kws: &KeywordSpotter, audio: &[f32]) -> Vec<String> {
        let tail = quiet_chunks(KWS_TAIL_S);
        spot_hits(kws, audio, tail)
            .into_iter()
            .map(|h| h.0)
            .collect()
    }

    fn transcript(rec: &OfflineRecognizer, audio: &[f32]) -> String {
        transcribe(rec, audio).trim().to_lowercase()
    }

    #[test]
    #[ignore = "needs the zh-en keyword spotter model (IRIS_TEST_KWS_DIR)"]
    fn the_zh_en_spotter_loads_the_iris_keywords_and_stays_quiet_on_other_speech() {
        let Some(dir) = model_dir("IRIS_TEST_KWS_DIR") else {
            return;
        };
        let cfg = spotter_config(&dir, &data_file("keywords-iris.txt"), KWS_STEM);
        let kws = KeywordSpotter::create(&cfg).expect("the spotter loads the Iris keywords");
        for name in ["en_0.wav", "en_1.wav"] {
            assert_eq!(spot(&kws, &wav(&dir, name)), Vec::<String>::new(), "{name}");
        }
    }

    #[test]
    #[ignore = "needs the zh-en keyword spotter model (IRIS_TEST_KWS_DIR)"]
    fn the_zh_en_spotter_fires_on_a_keyword_in_a_test_wav() {
        let Some(dir) = model_dir("IRIS_TEST_KWS_DIR") else {
            return;
        };
        // the model's own phone-format keywords file: "light up" is said in en_0.wav
        let cfg = spotter_config(&dir, &format!("{dir}/test_wavs/keywords.txt"), KWS_STEM);
        let kws = KeywordSpotter::create(&cfg).expect("the spotter loads its own keywords");
        assert_eq!(
            spot(&kws, &wav(&dir, "en_0.wav")),
            vec!["LIGHT_UP".to_string()]
        );
        assert_eq!(
            spot(&kws, &wav(&dir, "en_1.wav")),
            vec!["LOVELY_CHILD".to_string()]
        );
    }

    #[test]
    #[ignore = "needs the zh-en keyword spotter model (IRIS_TEST_KWS_DIR)"]
    fn a_word_at_the_very_end_fires_only_after_trailing_silence() {
        let Some(dir) = model_dir("IRIS_TEST_KWS_DIR") else {
            return;
        };
        let cfg = spotter_config(&dir, &format!("{dir}/test_wavs/keywords.txt"), KWS_STEM);
        let kws = KeywordSpotter::create(&cfg).expect("the spotter loads");
        // en_0.wav says "light up" mid-sentence; cut it where the model puts the word's end
        let audio = wav(&dir, "en_0.wav");
        let (_, at, word_end) = spot_hits(&kws, &audio, 8).remove(0);
        eprintln!("hit at {at:.2} s, word ends at {word_end:.2} s (model timing)");
        assert!(at > word_end, "the hit comes after the word");
        let cut = &audio[..(word_end * f64::from(SR)) as usize];
        assert!(
            spot_hits(&kws, cut, 0).is_empty(),
            "no hit without trailing audio"
        );
        let late = spot_hits(&kws, cut, quiet_chunks(KWS_TAIL_S));
        assert_eq!(late.len(), 1, "the tail silence collects it");
        assert!(
            late[0].1 <= word_end + KWS_TAIL_S,
            "within the tail: {late:?}"
        );
    }

    #[test]
    #[ignore = "needs the Parakeet model (IRIS_TEST_PARAKEET_DIR, IRIS_TEST_KWS_DIR for a wav)"]
    fn parakeet_loads_with_the_hotwords_and_decodes_like_greedy() {
        let (Some(pdir), Some(wdir)) = (
            model_dir("IRIS_TEST_PARAKEET_DIR"),
            model_dir("IRIS_TEST_KWS_DIR"),
        ) else {
            return;
        };
        let plan = plan_hotwords(
            Some(&data_file("hotwords-iris.txt")),
            Some(&data_file("parakeet-tdt-0.6b-v3.bpe.vocab")),
            hotwords_score(None).unwrap(),
            |p| Path::new(p).is_file(),
        );
        assert!(matches!(plan, Hotwords::On { .. }), "{plan:?}");
        let boosted = build_recognizer(&pdir, &plan).expect("hotword recognizer loads");
        let greedy = build_recognizer(&pdir, &Hotwords::Off("test".into())).expect("greedy loads");
        for name in ["en_0.wav", "en_1.wav"] {
            let audio = wav(&wdir, name);
            let text = transcript(&boosted, &audio);
            assert!(!text.is_empty(), "{name}");
            assert_eq!(text, transcript(&greedy, &audio), "{name}");
        }
    }
}
