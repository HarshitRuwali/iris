//! Pure logic for `iris-listen`: the routing of a transcribed utterance (wake, follow-up, lone
//! media command, ignored), the follow and answer window, WAV encoding, the acknowledgement
//! clip picker, the end-of-utterance and dispatch decisions, the running noise floor and the
//! digital-silence watch. The wake decision itself (the wake phrases, her names, the matching
//! rules, their strength and the barge-in words) is in [`wake`]. Nothing here touches the audio
//! stack, so it is unit tested; the audio pipeline lives in `main.rs`.

pub mod duck;
pub mod room;
pub mod roomlog;
pub mod spool;
pub mod turn;
pub mod wake;
pub use iris_intents::{
    bare_opener, closable_prefix, live_prefix, match_intent, relay_intent, starts_another,
    EarlyIntent as Intent, Origin, MEDIA_WORDS,
};
pub use wake::{
    barge_action, barge_words, friday_wake, leading_barge, loose_bare_wake, match_wake,
    name_position, partial_barge, wake_command, wake_strength, whole_barge, BargeAction, BargeCtx,
    BargeKind, NamePos, WakeMatch, WakeRule, WakeStrength, FILLER, HOLD_PHRASES, LEAD_WORDS, NAMES,
    SLOW_WAKES, STOP_PHRASES, STOP_WORDS, WAKE,
};

/// Sample rate of the PCM stream and of every WAV written, in Hz.
pub const SR: i32 = 16000;

/// Milliseconds since the Unix epoch (0 if the clock is before it).
pub fn now_ms() -> u128 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_millis())
        .unwrap_or(0)
}

// ---- call mode --------------------------------------------------------------------------

/// The relay's control file for call mode, in `SPOOL_DIR`: one line, the unix time in seconds
/// at which call mode ends. Only the relay writes (and deletes) it; the listener only reads.
pub const CALL_FILE: &str = ".call";
/// The relay's `.call-wake`: the listener touches it when it drops a wake that said her name
/// during call mode, and the relay posts a notice to the room (never spoken).
pub const CALL_WAKE_FILE: &str = ".call-wake";
/// How long a read of [`CALL_FILE`] is trusted, in seconds of audio time.
pub const CALL_CACHE_S: f64 = 1.0;
/// How long the listener goes on treating a heard `call_start` as call mode while the relay's
/// `.call` has not appeared yet, in seconds of audio time.
pub const CALL_ASSUME_S: f64 = 10.0;

/// When call mode ends (unix seconds), from the contents of [`CALL_FILE`] (`None`: no file or
/// unreadable) at unix time `now_s`; `None` when call mode is off: no file, nothing but a
/// finite number on the line, or a time that is not in the future.
pub fn call_until(contents: Option<&str>, now_s: f64) -> Option<f64> {
    let t: f64 = contents?.trim().parse().ok()?;
    (t.is_finite() && t > now_s).then_some(t)
}

/// Call mode started or ended, as seen by [`CallState::check`].
#[derive(Clone, Copy, Debug, PartialEq)]
pub enum CallChange {
    /// Call mode is on until this unix time.
    On(f64),
    Off,
}

/// Whether `command` (the text after the wake phrase) is the whole `call_end` command: the one
/// thing a listener in call mode still hands to the relay.
pub fn is_call_end(command: &str) -> bool {
    relay_intent(command, Origin::Wake).is_some_and(|i| i.name == "call_end")
}

/// Whether `command` starts with a `call_start` phrase (a wake session's command; the rest of
/// the words do not matter, see the `iris-intents` crate).
pub fn is_call_start(command: &str) -> bool {
    relay_intent(command, Origin::Wake).is_some_and(|i| i.name == "call_start")
}

/// Whether a routed utterance may go on in call mode: only a wake whose command is `call_end`
/// (also a bare wake, which waits for one quietly, and speech nobody routed anywhere), or the
/// `call_end` that follows a bare wake. Everything else is dropped.
pub fn call_passes(route: &Route, text: &str) -> bool {
    match route {
        Route::WakeCommand(cmd) => is_call_end(cmd),
        Route::FollowUp => is_call_end(text),
        Route::BareWake | Route::Ignored => true,
        // far-end speech must not cancel her: the whole-utterance stop and hold phrases are
        // not acted on in call mode (the partial barge-in is unchanged)
        Route::Heard | Route::Barge(_) => false,
    }
}

/// What `iris-listen` knows about call mode: the last read of [`CALL_FILE`], trusted for
/// [`CALL_CACHE_S`] (and never past its end time), and whether a `call_start` it has just
/// spooled is assumed to be on until the relay's file shows up ([`CALL_ASSUME_S`]).
#[derive(Clone, Copy, Debug, Default)]
pub struct CallState {
    until: Option<f64>,
    read_at: Option<f64>,
    assumed: Option<f64>,
}

impl CallState {
    /// Whether call mode was on at the last look (no read): the file said so, or a heard
    /// `call_start` is still assumed.
    pub fn on(&self) -> bool {
        self.until.is_some() || self.assumed.is_some()
    }

    /// A `call_start` was just spooled at audio time `mono_s`: treat call mode as on at once,
    /// until the file shows up or [`CALL_ASSUME_S`] has passed. True when that turned it on.
    pub fn assume(&mut self, mono_s: f64) -> bool {
        let was = self.on();
        self.assumed = Some(mono_s + CALL_ASSUME_S);
        self.read_at = None;
        !was
    }

    /// Whether call mode is on at `mono_s` (a clock that only runs forward, audio time) and
    /// unix time `unix_s`. `read` returns the contents of [`CALL_FILE`]; it is called only
    /// when the last read is older than [`CALL_CACHE_S`], call mode ran out meanwhile or an
    /// assumed call mode is over. The second value says when call mode was seen to start
    /// or end.
    pub fn poll_file(
        &mut self,
        mono_s: f64,
        unix_s: f64,
        read: impl FnOnce() -> Option<String>,
    ) -> (bool, Option<CallChange>) {
        let was = self.on();
        let assume_over = self.assumed.is_some_and(|t| mono_s >= t);
        let ran_out = self.until.is_some_and(|u| u <= unix_s);
        let fresh = self.read_at.is_some_and(|t| mono_s - t < CALL_CACHE_S);
        if fresh && !ran_out && !assume_over {
            return (was, None);
        }
        self.until = call_until(read().as_deref(), unix_s);
        self.read_at = Some(mono_s);
        if self.until.is_some() || assume_over {
            self.assumed = None; // the file speaks for itself, or the wait is over
        }
        let change = match (was, self.on()) {
            (false, true) => Some(CallChange::On(self.until.unwrap_or(unix_s))),
            (true, false) => Some(CallChange::Off),
            _ => None,
        };
        (self.on(), change)
    }
}

/// Pick an acknowledgement clip. `path` may be one file or a directory of short clips;
/// one is chosen at random. Returns the file and its length in seconds (from the WAV
/// header's byte rate), or `None` when there is no readable clip.
pub fn pick_ack(path: &str) -> Option<(String, f64)> {
    let mut files: Vec<String> = match std::fs::read_dir(path) {
        Ok(rd) => rd
            .filter_map(|e| e.ok())
            .map(|e| e.path().to_string_lossy().to_string())
            .filter(|p| p.ends_with(".wav"))
            .collect(),
        Err(_) => vec![path.to_string()],
    };
    files.sort();
    if files.is_empty() {
        return None;
    }
    let n = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.subsec_nanos() as usize)
        .unwrap_or(0);
    let f = files[n % files.len()].clone();
    let b = std::fs::read(&f).ok()?;
    let byte_rate = u32::from_le_bytes(b.get(28..32)?.try_into().ok()?) as f64;
    let secs = if byte_rate > 0.0 {
        (b.len().saturating_sub(44)) as f64 / byte_rate
    } else {
        1.0
    };
    Some((f, secs))
}

/// The acknowledgement clips' texts, as in the relay's `phrases/ack.txt` (a test keeps the two
/// in step).
pub const ACK_PHRASES: [&str; 7] = [
    "Yeah?",
    "Sup?",
    "Here.",
    "Yep?",
    "What's up?",
    "I'm here.",
    "Go ahead.",
];

/// Other ways the recogniser writes what the short clips say ("Mm-hm" reads as the two words
/// "Mm hm").
const ACK_VARIANTS: [&str; 7] = ["Mm hmm", "Mm hm", "Mhm", "Hmm", "Hm", "Mm", "Um"];

/// Words the recogniser swaps for one another when it hears a clip: "Yeah?" and "Yep?", and
/// "Here." (two edits from "hear", so the edit rule does not reach it).
const ACK_SAME: [&[&str]; 2] = [
    &["yeah", "yea", "ya", "yeh", "yes", "yep", "yup"],
    &["here", "hear"],
];

/// A word of a transcript: its byte range and its lower-case letters and digits.
fn words_of(text: &str) -> Vec<(usize, usize, String)> {
    let mut out = Vec::new();
    let mut start = None;
    let mut close = |s: usize, e: usize| {
        let w: String = text[s..e]
            .chars()
            .filter(|c| c.is_alphanumeric())
            .flat_map(char::to_lowercase)
            .collect();
        if !w.is_empty() {
            out.push((s, e, w));
        }
    };
    for (i, c) in text.char_indices() {
        let in_word = c.is_alphanumeric() || c == '\'';
        match (in_word, start) {
            (true, None) => start = Some(i),
            (false, Some(s)) => {
                close(s, i);
                start = None;
            }
            _ => {}
        }
    }
    if let Some(s) = start {
        close(s, text.len());
    }
    out
}

/// Whether the recogniser's `heard` word is the `said` word of a clip: the same word, one of
/// a group of words it swaps ([`ACK_SAME`]), or (both at least three letters) one edit away.
fn ack_word_matches(heard: &str, said: &str) -> bool {
    heard == said
        || ACK_SAME
            .iter()
            .any(|g| g.contains(&heard) && g.contains(&said))
        || (heard.len() >= 3 && said.len() >= 3 && lev(heard, said) <= 1)
}

/// The text after an acknowledgement clip's own words at the start of `text`, trimmed, or
/// `None` when `text` does not start with one. The clip is a short fixed phrase, so only a
/// leading match counts, and the longest phrase that fits wins ("I'm here" before "here").
pub fn strip_leading_ack(text: &str) -> Option<String> {
    let words = words_of(text);
    let mut phrases: Vec<Vec<String>> = ACK_PHRASES
        .iter()
        .chain(&ACK_VARIANTS)
        .map(|p| words_of(p).into_iter().map(|(_, _, w)| w).collect())
        .collect();
    phrases.sort_by_key(|p| std::cmp::Reverse(p.len()));
    let k = phrases
        .iter()
        .find(|p| {
            p.len() <= words.len()
                && words
                    .iter()
                    .zip(p.iter())
                    .all(|((_, _, h), s)| ack_word_matches(h, s))
        })?
        .len();
    let rest = words.get(k).map_or("", |&(s, _, _)| &text[s..]);
    Some(rest.trim().to_string())
}

/// An acknowledgement clip that was started: when (audio time) and how long it is.
#[derive(Clone, Copy, Debug, PartialEq)]
pub struct AckPlay {
    /// Audio time at which the clip was started.
    pub start: f64,
    /// Length of the clip in seconds.
    pub len: f64,
}

impl AckPlay {
    /// Whether sound that began at audio time `first_sound` can be the clip itself or speech
    /// over it: it began before the clip ended plus `tail` seconds (`ACK_TAIL_S`: the player's
    /// start-up and the room's echo).
    pub fn overlaps(&self, first_sound: f64, tail: f64) -> bool {
        first_sound < self.start + self.len + tail
    }

    /// What an utterance whose first sound was at `first_sound` says once the clip is taken
    /// out of it. The mic is never deaf while the clip plays, so a capture can hold the clip
    /// alone, his command alone, or the clip followed by his command. When the sound began
    /// while the clip played (or just after, [`AckPlay::overlaps`]) the clip's own words at the
    /// start of the transcript are cut off ([`strip_leading_ack`]) and what is left is the
    /// command; `None` when nothing is left, which is the clip itself and no command. A
    /// capture that began later is returned as it is.
    pub fn command_in(&self, text: &str, first_sound: f64, tail: f64) -> Option<String> {
        if !self.overlaps(first_sound, tail) {
            return Some(text.to_string());
        }
        let rest = strip_leading_ack(text).unwrap_or_else(|| text.trim().to_string());
        (!words_of(&rest).is_empty()).then_some(rest)
    }
}

/// Levenshtein edit distance between two strings, in characters.
pub fn lev(a: &str, b: &str) -> usize {
    let (a, b): (Vec<char>, Vec<char>) = (a.chars().collect(), b.chars().collect());
    let mut prev: Vec<usize> = (0..=b.len()).collect();
    for i in 1..=a.len() {
        let mut cur = vec![i; b.len() + 1];
        for j in 1..=b.len() {
            cur[j] = (prev[j] + 1)
                .min(cur[j - 1] + 1)
                .min(prev[j - 1] + usize::from(a[i - 1] != b[j - 1]));
        }
        prev = cur;
    }
    prev[b.len()]
}

/// Words a lone utterance may hold beyond `max_words` when it names a playlist: the name is
/// free text ("play from the playlist ABC").
pub const PLAYLIST_EXTRA_WORDS: usize = 4;

/// A lone utterance with no wake phrase that is nevertheless a media command: not empty, at
/// most `max_words` words, at most `max_s` seconds of audio, and at least one of
/// [`MEDIA_WORDS`] ("stop the song", "volume down"). The speech model often writes "playlist"
/// as two words, so "play" "list" after the, my, a, from, this or that (the relay's rule, see
/// [`iris_intents::text::has_split_playlist`]) count as that media word; an utterance with one
/// may hold [`PLAYLIST_EXTRA_WORDS`] more words than `max_words`. Long sentences that merely
/// mention music are TV or talk, not a command.
pub fn heard_command(text: &str, audio_s: f64, max_words: usize, max_s: f64) -> bool {
    let words = wake::words(text);
    let said: Vec<&str> = words.iter().map(|w| w.text.as_str()).collect();
    let split_playlist = iris_intents::text::has_split_playlist(&said);
    let playlist = split_playlist || said.contains(&"playlist");
    let cap = max_words + if playlist { PLAYLIST_EXTRA_WORDS } else { 0 };
    !words.is_empty()
        && words.len() <= cap
        && audio_s <= max_s
        && (split_playlist || said.iter().any(|w| MEDIA_WORDS.contains(w)))
}

/// Encode mono float samples (-1.0 to 1.0) as a 16-bit PCM WAV at [`SR`].
pub fn wav_bytes(audio: &[f32]) -> Vec<u8> {
    let mut b: Vec<u8> = Vec::with_capacity(44 + audio.len() * 2);
    let n = (audio.len() * 2) as u32;
    b.extend_from_slice(b"RIFF");
    b.extend_from_slice(&(36 + n).to_le_bytes());
    b.extend_from_slice(b"WAVEfmt ");
    b.extend_from_slice(&16u32.to_le_bytes());
    b.extend_from_slice(&1u16.to_le_bytes());
    b.extend_from_slice(&1u16.to_le_bytes());
    b.extend_from_slice(&(SR as u32).to_le_bytes());
    b.extend_from_slice(&(SR as u32 * 2).to_le_bytes());
    b.extend_from_slice(&2u16.to_le_bytes());
    b.extend_from_slice(&16u16.to_le_bytes());
    b.extend_from_slice(b"data");
    b.extend_from_slice(&n.to_le_bytes());
    for x in audio {
        b.extend_from_slice(&((x.clamp(-1.0, 1.0) * 32767.0) as i16).to_le_bytes());
    }
    b
}

/// Write `audio` to `dir` as `<unix ms>-<kind>.wav` and return the file name. The millisecond
/// is bumped until the name is free, so two clips written in one go never overwrite each other.
/// `None` when the file cannot be written.
pub fn save_wav(dir: &str, kind: &str, audio: &[f32]) -> Option<String> {
    let mut ms = now_ms();
    while std::path::Path::new(&format!("{dir}/{ms}-{kind}.wav")).exists() {
        ms += 1;
    }
    let name = format!("{ms}-{kind}.wav");
    std::fs::write(format!("{dir}/{name}"), wav_bytes(audio)).ok()?;
    Some(name)
}

/// The Silero VAD settings both binaries use (16 kHz, one CPU thread, 512-sample windows,
/// threshold 0.5); only the silence hold, the shortest speech and the longest segment differ.
pub fn silero_vad_config(
    model: &str,
    min_silence_s: f32,
    min_speech_s: f32,
    max_speech_s: f32,
) -> sherpa_onnx::VadModelConfig {
    sherpa_onnx::VadModelConfig {
        silero_vad: sherpa_onnx::SileroVadModelConfig {
            model: Some(model.to_string()),
            threshold: 0.5,
            min_silence_duration: min_silence_s,
            min_speech_duration: min_speech_s,
            window_size: 512,
            max_speech_duration: max_speech_s,
        },
        sample_rate: SR,
        num_threads: 1,
        provider: Some("cpu".into()),
        debug: false,
        ..Default::default()
    }
}

/// Level of a linear amplitude in dBFS, floored at -120 dB so silence does not give -inf.
pub fn db(x: f32) -> f32 {
    20.0 * x.max(1e-6).log10()
}

/// Seconds of audio in one chunk (100 ms), the unit the end-of-utterance count runs in.
pub const CHUNK_S: f64 = 0.1;

/// How many quiet chunks make `secs` of silence, at least one.
pub fn quiet_chunks(secs: f64) -> usize {
    ((secs / CHUNK_S).round() as usize).max(1)
}

/// The quiet chunk at which the final decode is done ahead of the close (`PAUSE_DECODE_S`):
/// `None` when unset, empty or 0 (off). It must be under the `end_quiet` chunks that close a
/// capture, since at the close itself there is nothing left to get ahead of.
pub fn pause_decode_chunks(raw: Option<&str>, end_quiet: usize) -> Result<Option<usize>, String> {
    let secs = non_negative(raw.filter(|v| !v.trim().is_empty()), "PAUSE_DECODE_S", 0.0)?;
    if secs == 0.0 {
        return Ok(None);
    }
    let at = quiet_chunks(secs);
    if at >= end_quiet {
        return Err(format!(
            "PAUSE_DECODE_S must be under END_SILENCE_S, got {secs}"
        ));
    }
    Ok(Some(at))
}

/// The final decode of a capture done ahead of its close, during the closing silence. At the
/// `at`-th quiet chunk the capture so far, with digital silence in place of the chunks still to
/// come, is decoded; when the capture then closes by silence with nothing but quiet in between,
/// that text is the final one and the close does not wait for the decoder. Speech in between
/// makes it stale.
///
/// What it buys: the text is there sooner, so whatever acts on the transcript itself (the
/// acknowledgement of a bare wake, stop and hold phrases, a lone media command) acts sooner. A
/// session still waits `DISPATCH_S` or `DISPATCH_FINAL_S` of audio after the close, which the
/// input keeps filling during a decode, so it reaches the spool sooner only by the part of the
/// decode that is longer than that wait.
#[derive(Debug)]
pub struct PauseDecode {
    at: usize,
    end_quiet: usize,
    held: Option<Ahead>,
}

/// A decode done ahead of the close.
#[derive(Clone, Debug, PartialEq)]
pub struct Ahead {
    /// The capture length in samples at the decode.
    len: usize,
    /// Unix ms at which the decode started.
    at_ms: u64,
    pub text: String,
    /// Seconds the decode took.
    pub decode_s: f64,
}

impl PauseDecode {
    /// Decode ahead at quiet chunk `at` of the `end_quiet` that close a capture.
    pub fn new(at: usize, end_quiet: usize) -> Self {
        PauseDecode {
            at,
            end_quiet,
            held: None,
        }
    }

    /// Decode the open capture now when its pause just reached `at` after speech and it is
    /// `ours`: part of a wake or follow conversation, or carrying a keyword-spotter hit, so that
    /// room talk costs no decode. The capture is padded with silence to the length it closes at.
    /// `now_ms` is the unix time before the decode. Returns the seconds the decode took.
    pub fn run(
        &mut self,
        capture: &[f32],
        quiet: usize,
        heard: bool,
        ours: bool,
        now_ms: u64,
        decode: impl FnOnce(&[f32]) -> String,
    ) -> Option<f64> {
        if !(heard && ours && quiet == self.at) {
            return None;
        }
        let mut audio = capture.to_vec();
        audio.resize(capture.len() + self.tail(), 0.0);
        let t = std::time::Instant::now();
        let text = decode(&audio);
        let decode_s = t.elapsed().as_secs_f64();
        self.held = Some(Ahead {
            len: capture.len(),
            at_ms: now_ms,
            text,
            decode_s,
        });
        Some(decode_s)
    }

    /// The held decode, when it stands for the capture of `len` samples closing now after `quiet`
    /// quiet chunks: a close by the full silence whose chunks since the decode were all quiet.
    /// Either way nothing is held afterwards.
    pub fn take(&mut self, len: usize, quiet: usize) -> Option<Ahead> {
        let held = self.held.take()?;
        (quiet == self.end_quiet && len == held.len + self.tail()).then_some(held)
    }

    /// Unix ms at which his speech ended, from a held decode: it started `at` quiet chunks after
    /// that. The close itself is read late when the decode outlasts the quiet left, because the
    /// audio loop stands still meanwhile.
    pub fn heard_at_ms(&self, held: &Ahead) -> u64 {
        heard_at_ms(held.at_ms, true, self.at as f64 * CHUNK_S)
    }

    /// Samples in the quiet chunks between the decode and the close.
    fn tail(&self) -> usize {
        (self.end_quiet - self.at) * (CHUNK_S * SR as f64).round() as usize
    }
}

/// The final decode of `audio`: the text decoded ahead when `audio` is the capture it stands for
/// (`capture_len` samples), else a decode now. The padded retry of an empty text is longer than
/// the capture, so it is decoded as ever.
pub fn held_or_decode(
    held: Option<&Ahead>,
    capture_len: usize,
    audio: &[f32],
    decode: impl FnOnce(&[f32]) -> String,
) -> String {
    match held {
        Some(a) if audio.len() == capture_len => a.text.clone(),
        _ => decode(audio),
    }
}

/// Where the noise floor starts, in dBFS.
pub const FLOOR_START_DB: f32 = -60.0;

/// Lowest value the noise floor takes, in dBFS, so a capture needs a chunk louder than -60
/// dBFS (this plus [`FLOOR_TRIGGER_DB`]). Digital silence from a muted source reads as -120
/// dBFS ([`db`] floors there); without a minimum the floor sinks to it, and once the source
/// returns even a quiet room (-85 to -88 dBFS on the EMEET) is more than 15 dB above it and
/// starts a capture on every chunk. Real room noise on the EMEET sits below this minimum, so
/// the floor rests on it there and the trigger stays at -60 dBFS, far under speech at the
/// desk (-23 to -32 dBFS).
pub const FLOOR_MIN_DB: f32 = -75.0;

/// Highest value the noise floor takes, in dBFS, so the capture trigger never exceeds -35
/// dBFS (this plus [`FLOOR_TRIGGER_DB`]) and speech at the desk (-23 to -32 dBFS) always
/// starts a capture, even over loud background sound that the floor has followed up.
pub const FLOOR_MAX_DB: f32 = -50.0;

/// How far above the floor a chunk must be to start a capture, in dB.
pub const FLOOR_TRIGGER_DB: f32 = 15.0;

/// How far above the floor a chunk must be to count as sound and not noise, in dB: below it
/// the floor follows the level down (and up) as noise, from it the floor only drifts up.
pub const FLOOR_NOISE_DB: f32 = 6.0;

/// How fast the floor drifts up while the level stays above it, in dB per second of audio
/// (0.05 dB per [`CHUNK_S`] chunk). A source whose level moved up for good (unmuted, new gain)
/// stops starting captures within about a minute (up to the level at which [`FLOOR_MAX_DB`]
/// stops the floor), while a 2 s burst of sound moves the floor by 1 dB at most. That rate
/// holds only if every chunk without speech feeds the floor, inside a capture too
/// ([`NoiseFloor::update_in_capture`]): during a storm every chunk is in a capture.
pub const FLOOR_RISE_DB_PER_S: f32 = 0.5;

/// The running noise floor in dBFS: what a quiet room reads, so a capture can start on a
/// chunk well above it. Fed the level of every 100 ms chunk that holds no speech: between
/// captures by [`NoiseFloor::update`], inside one by [`NoiseFloor::update_in_capture`].
#[derive(Clone, Copy, Debug, PartialEq)]
pub struct NoiseFloor {
    db: f32,
}

impl Default for NoiseFloor {
    fn default() -> Self {
        NoiseFloor::new()
    }
}

impl NoiseFloor {
    /// A floor at [`FLOOR_START_DB`].
    pub fn new() -> Self {
        NoiseFloor { db: FLOOR_START_DB }
    }

    /// The floor in dBFS.
    pub fn db(&self) -> f32 {
        self.db
    }

    /// Take in the level `rdb` (dBFS) of one chunk. Less than [`FLOOR_NOISE_DB`] above the
    /// floor it is room noise and the floor follows it (`0.95 * floor + 0.05 * rdb`). Louder,
    /// it drifts up by [`FLOOR_RISE_DB_PER_S`] per second of audio and never past
    /// `rdb - FLOOR_NOISE_DB`, so a level that stays up becomes the new floor instead of a
    /// capture on every chunk. Either way it stays between [`FLOOR_MIN_DB`] and
    /// [`FLOOR_MAX_DB`].
    pub fn update(&mut self, rdb: f32) {
        if rdb < self.db + FLOOR_NOISE_DB {
            self.db = (0.95 * self.db + 0.05 * rdb).clamp(FLOOR_MIN_DB, FLOOR_MAX_DB);
        } else {
            let step = FLOOR_RISE_DB_PER_S * CHUNK_S as f32;
            self.db = (self.db + step).min(rdb - FLOOR_NOISE_DB).min(FLOOR_MAX_DB);
        }
    }

    /// A chunk inside an open capture: it feeds the floor like [`NoiseFloor::update`] when the
    /// speech detector heard no speech in it, and is left out when it did, so the speaker's
    /// own voice never raises the floor. Without this a capture storm (a level above the
    /// trigger that keeps opening captures of a few chunks each) would update the floor only
    /// once per capture, several times slower than the audio runs.
    pub fn update_in_capture(&mut self, speech: bool, rdb: f32) {
        if !speech {
            self.update(rdb);
        }
    }

    /// Whether `rdb` is loud enough to start a capture: [`FLOOR_TRIGGER_DB`] above the floor.
    pub fn triggers(&self, rdb: f32) -> bool {
        rdb > self.db + FLOOR_TRIGGER_DB
    }
}

/// What [`SilenceWatch::feed`] found in one chunk.
#[derive(Clone, Copy, Debug, PartialEq)]
pub enum SilenceEvent {
    /// Nothing to report.
    None,
    /// The run of all-zero chunks just reached the threshold: the source is muted or dead.
    /// Returned once per silent episode; `secs` is the length of the run so far.
    Silent { secs: f64 },
    /// The first chunk with sound after a [`SilenceEvent::Silent`] was reported; `secs` is
    /// how long the silence lasted, up to this chunk. Returned once per episode.
    Recovered { secs: f64 },
}

/// Watches for digital silence: chunks whose every sample is exactly zero, which is what a
/// muted or unplugged source delivers (a live microphone always has some noise). Fed one flag
/// per chunk with the audio time, it reports a long enough run once and its end once.
#[derive(Clone, Copy, Debug, PartialEq)]
pub struct SilenceWatch {
    threshold_s: f64,
    /// Time of the first chunk of the current run of all-zero chunks.
    since: Option<f64>,
    /// `Silent` was returned for the current run.
    reported: bool,
}

impl SilenceWatch {
    /// A watch that reports silence of `threshold_s` seconds. Zero (or below, or not a
    /// number) turns it off: [`SilenceWatch::feed`] then always returns [`SilenceEvent::None`].
    pub fn new(threshold_s: f64) -> Self {
        SilenceWatch {
            threshold_s,
            since: None,
            reported: false,
        }
    }

    /// Record one chunk: `all_zero` when every sample in it is exactly 0.0, `now_s` the audio
    /// time of the chunk. A run is measured from the first all-zero chunk to the current
    /// one; a chunk with any sound ends it, so a run shorter than the threshold reports
    /// nothing.
    pub fn feed(&mut self, all_zero: bool, now_s: f64) -> SilenceEvent {
        if self.threshold_s.is_nan() || self.threshold_s <= 0.0 {
            return SilenceEvent::None;
        }
        if all_zero {
            let since = *self.since.get_or_insert(now_s);
            let secs = now_s - since;
            if !self.reported && secs >= self.threshold_s {
                self.reported = true;
                return SilenceEvent::Silent { secs };
            }
            return SilenceEvent::None;
        }
        let event = match (self.since.take(), self.reported) {
            (Some(since), true) => SilenceEvent::Recovered {
                secs: now_s - since,
            },
            _ => SilenceEvent::None,
        };
        self.reported = false;
        event
    }
}

/// Decides when `.mic-state` changes, one chunk at a time. It answers with the state to write
/// only on a change: `silent` when the silence watch reports a silence (since its start),
/// `ok` when sound comes back, and `ok` once at the first sound after the listener started.
/// Never once per chunk.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct MicStateTracker {
    /// `ok` is what the file says now (or was just returned).
    ok_written: bool,
    /// When the file found at start already said `silent`: that `since`, kept for the first
    /// silence this run reports, so a listener restart during a mute does not reset it. Dropped
    /// as soon as sound is heard.
    resumed_since: Option<u64>,
}

impl MicStateTracker {
    /// A tracker for a listener that has just started: no state is written yet.
    pub fn new() -> Self {
        Self::default()
    }

    /// A tracker for a listener that has just started and found `prior` in `.mic-state`.
    pub fn resume(prior: Option<iris_spool::MicState>) -> Self {
        let resumed_since = prior
            .filter(|p| p.level == iris_spool::MicLevel::Silent)
            .map(|p| p.since);
        MicStateTracker {
            ok_written: false,
            resumed_since,
        }
    }

    /// Feed the watch's `event` for a chunk (`all_zero`: every sample was exactly 0.0) at unix
    /// time `now_unix`. The state to write, if any; a new `silent` state says the unmute
    /// command has not run (`Unmute::None`), which the command's own end updates.
    pub fn on_chunk(
        &mut self,
        event: SilenceEvent,
        all_zero: bool,
        now_unix: u64,
    ) -> Option<iris_spool::MicState> {
        let state = |level, since, unmute| iris_spool::MicState {
            level,
            since,
            unmute,
        };
        match event {
            SilenceEvent::Silent { secs } => {
                self.ok_written = false;
                let began = now_unix.saturating_sub(secs.max(0.0) as u64);
                let since = self
                    .resumed_since
                    .take()
                    .map_or(began, |old| old.min(began));
                Some(state(
                    iris_spool::MicLevel::Silent,
                    since,
                    Some(iris_spool::Unmute::None),
                ))
            }
            SilenceEvent::Recovered { .. } => {
                self.ok_written = true;
                self.resumed_since = None;
                Some(state(iris_spool::MicLevel::Ok, now_unix, None))
            }
            SilenceEvent::None if !all_zero && !self.ok_written => {
                self.ok_written = true;
                self.resumed_since = None;
                Some(state(iris_spool::MicLevel::Ok, now_unix, None))
            }
            SilenceEvent::None => None,
        }
    }
}

/// Write `state` to `path` (`.mic-state`) through a temp file of this process and a rename, so a
/// reader never sees half a file. No `fsync`: the file is a report that the next change or the
/// next start rewrites, and a lost write costs nothing. A failure is ignored.
pub fn write_mic_state(path: &str, state: &iris_spool::MicState) {
    let dest = std::path::Path::new(path);
    let tmp = iris_core::atomic::temp_path_for(dest);
    let written = std::fs::write(&tmp, state.to_json()).and_then(|()| std::fs::rename(&tmp, dest));
    if written.is_err() {
        let _ = std::fs::remove_file(&tmp);
    }
}

/// What the [`MicStateWriter`] thread is told.
enum MicMsg {
    State(iris_spool::MicState),
    Unmute { ran: bool },
}

/// The one place that writes `.mic-state`: a thread that takes the states the audio loop decides
/// ([`MicStateTracker`]) and the outcome of the unmute command, in the order they were sent, so
/// the audio loop never waits on the disk and the file never goes back to `silent` once `ok` has
/// been sent. Cloned for the unmute thread; it ends when the last clone is dropped.
#[derive(Clone)]
pub struct MicStateWriter {
    tx: std::sync::mpsc::Sender<MicMsg>,
}

impl MicStateWriter {
    /// Start the thread for the file `path`. The handle is for tests to wait for the last write;
    /// the listener drops it.
    pub fn start(path: String) -> std::io::Result<(MicStateWriter, std::thread::JoinHandle<()>)> {
        let (tx, rx) = std::sync::mpsc::channel::<MicMsg>();
        let handle = std::thread::Builder::new()
            .name("mic-state".to_string())
            .spawn(move || {
                let mut last: Option<iris_spool::MicState> = None;
                for msg in rx {
                    match msg {
                        MicMsg::State(state) => last = Some(state),
                        MicMsg::Unmute { ran } => match last.as_mut() {
                            // only while the last state sent is `silent`
                            Some(s) if s.level == iris_spool::MicLevel::Silent => {
                                s.unmute = Some(if ran {
                                    iris_spool::Unmute::Ran
                                } else {
                                    iris_spool::Unmute::Failed
                                });
                            }
                            _ => continue,
                        },
                    }
                    if let Some(state) = &last {
                        write_mic_state(&path, state);
                    }
                }
            })?;
        Ok((MicStateWriter { tx }, handle))
    }

    /// Hand over a state to write. Never blocks.
    pub fn state(&self, state: iris_spool::MicState) {
        let _ = self.tx.send(MicMsg::State(state));
    }

    /// Hand over the outcome of the unmute command. Recorded only if the last state sent is still
    /// `silent`.
    pub fn unmute(&self, ran: bool) {
        let _ = self.tx.send(MicMsg::Unmute { ran });
    }
}

/// Whether the open session is ready to leave the listener. While a capture that has heard speech
/// and may still join the session is open (`capturing_speech`, see [`can_join_session`]) nothing
/// leaves, so a short pause inside one request ("Yes. ... but don't restart it") never splits it;
/// that wait is bounded by the longest utterance. Otherwise a session with a command is dispatched
/// `dispatch_s` after its last utterance ended, and one without (a bare wake or an opened answer
/// window) is dropped once the window that waits for the command has passed.
pub fn session_due(
    has_text: bool,
    now: f64,
    last_end: f64,
    window_end: f64,
    dispatch_s: f64,
    capturing_speech: bool,
) -> bool {
    if capturing_speech {
        return false;
    }
    if has_text {
        now >= last_end + dispatch_s
    } else {
        now > window_end
    }
}

/// True when `text` ends a sentence: its last character, past closing quotes and brackets, is
/// `.`, `?` or `!`. Parakeet writes the punctuation, so a request that trails off or is still
/// being built ("I'm not sure if I can do", "Wait, and") has none. An ellipsis (`...` or `\u{2026}`)
/// is a trailing-off, not an end.
pub fn ends_sentence(text: &str) -> bool {
    let t =
        text.trim_end_matches(|c: char| c.is_whitespace() || "\"')]}\u{201d}\u{2019}".contains(c));
    if t.ends_with("..") || t.ends_with('\u{2026}') {
        return false;
    }
    t.ends_with(['.', '?', '!'])
}

/// True when every word of `text` is a plain yes or no ("Yes.", "No, no.", "Okay."). Such a
/// reply answers a question the relay asked, and a correction may follow it ("Yes. ... but
/// don't restart it"), so it never takes the shorter dispatch wait.
pub fn is_bare_answer(text: &str) -> bool {
    const ANSWERS: [&str; 10] = [
        "yes", "yeah", "yep", "yup", "no", "nope", "nah", "ok", "okay", "sure",
    ];
    let mut words = text
        .split(|c: char| !c.is_alphanumeric() && c != '\'')
        .filter(|w| !w.is_empty())
        .peekable();
    words.peek().is_some() && words.all(|w| ANSWERS.contains(&w.to_lowercase().as_str()))
}

/// How long after its last utterance the session with `text` is dispatched: `final_s`
/// (`DISPATCH_FINAL_S`) when the text ends a sentence and that is shorter, else `dispatch_s`
/// (`DISPATCH_S`). A sentence that is finished is unlikely to be continued, so it need not wait
/// out the pause that protects a request still being said. Two cases keep the full
/// `dispatch_s` whatever the text ends in, because the wait exists so a correction joins them:
/// an `armed` session (an answer to an open question) and a bare yes or no ([`is_bare_answer`]),
/// so "Yes." followed by "No wait, don't" within `dispatch_s` is still one session.
pub fn dispatch_wait(text: &str, armed: bool, dispatch_s: f64, final_s: f64) -> f64 {
    if !armed && ends_sentence(text) && !is_bare_answer(text) {
        dispatch_s.min(final_s.max(0.0))
    } else {
        dispatch_s
    }
}

/// Take the value out of `slot` when `due` says it is ready, and leave it where it is when it is
/// not. The check comes first: taking the value to look at it and dropping it when it is not
/// ready loses a session that has only not been due yet.
pub fn take_if_due<T>(slot: &mut Option<T>, due: impl FnOnce(&T) -> bool) -> Option<T> {
    if slot.as_ref().is_some_and(due) {
        slot.take()
    } else {
        None
    }
}

/// The origin of a session built in the session slot: `woke` when any utterance had a wake
/// phrase, else `follow` when it was opened by speech inside a follow window, else `armed`.
/// Never `Heard`: those utterances skip the session slot ([`Route::Heard`]).
pub fn session_origin(woke: bool, opened_in_follow: bool) -> Origin {
    if woke {
        Origin::Wake
    } else if opened_in_follow {
        Origin::Follow
    } else {
        Origin::Armed
    }
}

/// Whether a bare wake phrase makes its session `bare`: only the name itself ([`WakeStrength::Name`];
/// a sound-alike may be a TV, and the keyword spotter only watches those), and only when the
/// acknowledgement clip really played (`acked`: it is skipped while she is speaking or when no
/// clip is configured, and then he was never told she was listening). The relay answers an
/// ignored `bare` session with "Sorry, I didn't catch that.", so it must not fire for either.
pub fn bare_wake_counts(strength: Option<WakeStrength>, acked: bool) -> bool {
    strength == Some(WakeStrength::Name) && acked
}

/// What a bare wake phrase does out loud.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct BareWakePlan {
    /// Start the acknowledgement clip (it still needs a clip set, and she must not be speaking).
    pub ack: bool,
    /// Turn the music down.
    pub duck: bool,
}

/// What a bare `wake` does out loud: in call mode nothing, and for a weak wake
/// ([`WakeInfo::silent`]) nothing either, in a quiet room or a busy one. Only her name gets the
/// clip and the duck. Every wake opens the follow window and waits for the command, whatever
/// this says.
pub fn plan_bare_wake(call_on: bool, wake: &WakeInfo) -> BareWakePlan {
    let aloud = !call_on && !wake.silent();
    BareWakePlan {
        ack: aloud,
        duck: aloud,
    }
}

/// Unix ms at which his speech ended, for a capture that closed at `close_ms`. When silence
/// closed it (`by_silence`), the `end_silence_s` of quiet that did so (`END_SILENCE_S`) is
/// taken off; a capture cut at `MAX_UTTERANCE_S` closed while he was still talking, so its
/// close time is the end of his speech.
pub fn heard_at_ms(close_ms: u64, by_silence: bool, end_silence_s: f64) -> u64 {
    if by_silence {
        close_ms.saturating_sub((end_silence_s.max(0.0) * 1000.0).round() as u64)
    } else {
        close_ms
    }
}

/// How a wake session was woken, for the relay: the strength of the wake match and how busy
/// the room was just before it ([`room::Busy`]).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct WakeInfo {
    /// `name` or `weak`.
    pub strength: WakeStrength,
    /// Utterances without a wake phrase that ended in the `WAKE_BUSY_S` before the wake.
    pub busy: u32,
    /// Of those, the ones with words in them. Not spooled: it decides whether the wake keeps
    /// missed captures ([`WakeInfo::over_other_talk`]).
    pub spoken: u32,
    /// Where her name stood in the wake ([`NamePos`]); `None` for "Friday" and for a
    /// sound-alike wake.
    pub name_at: Option<NamePos>,
}

impl WakeInfo {
    /// The info of a wake with `busy` utterances before it, none of them known to have words and
    /// no name position. A match with no strength (it cannot happen for a wake route) counts as
    /// weak.
    pub fn of(strength: Option<WakeStrength>, busy: u32) -> WakeInfo {
        WakeInfo {
            strength: strength.unwrap_or(WakeStrength::Weak),
            busy,
            spoken: 0,
            name_at: None,
        }
    }

    /// The same, with `spoken` of the `busy` utterances holding words.
    pub fn with_spoken(self, spoken: u32) -> WakeInfo {
        WakeInfo { spoken, ..self }
    }

    /// The same, with her name at `name_at`.
    pub fn with_name_at(self, name_at: Option<NamePos>) -> WakeInfo {
        WakeInfo { name_at, ..self }
    }

    /// The info of a session that has seen one more wake, `new`, after `prev`: the first
    /// wake's counts stay (they are what the room was like when the session opened), and a
    /// name wake outranks a weak one, so a "yeah it is" followed by "Iris, ..." is a name wake.
    /// The name position is the first one given: a session that began with a bare name keeps
    /// `alone` when its command comes later, as a follow-up.
    pub fn merged(prev: Option<WakeInfo>, new: WakeInfo) -> WakeInfo {
        match prev {
            None => new,
            Some(p) => WakeInfo {
                strength: if p.strength == WakeStrength::Name {
                    WakeStrength::Name
                } else {
                    new.strength
                },
                name_at: p.name_at.or(new.name_at),
                ..p
            },
        }
    }

    /// Whether this is a weak wake with other people talking ([`room::NOISY_WAKE_MIN`] or more
    /// utterances with words in them just before it): most likely the TV or a call, which the
    /// relay drops. Such a wake keeps no missed captures. His own failed tries are empty
    /// captures and never count, and a name wake is never over other talk.
    pub fn over_other_talk(&self) -> bool {
        self.strength == WakeStrength::Weak && self.spoken >= room::NOISY_WAKE_MIN
    }

    /// Whether this wake is silent: a weak one (a sound-alike, a loose spelling, "it is") plays no
    /// acknowledgement clip and turns no music down, in a quiet room or a busy one. Only her name
    /// ([`WakeStrength::Name`]) is answered out loud.
    pub fn silent(&self) -> bool {
        self.strength == WakeStrength::Weak
    }
}

/// The ` name_at=<pos>` field the `WAKE`, `SHADOW` and `ENFORCE` lines end with for a wake by her
/// name ([`NamePos::as_str`]); empty for "Friday" and for a sound-alike wake, which has none.
pub fn name_at_field(name_at: Option<NamePos>) -> String {
    name_at
        .map(|p| format!(" name_at={}", p.as_str()))
        .unwrap_or_default()
}

/// The line `iris-listen --match` prints for the transcript `text`: tab separated `wake` or
/// `none`, the rule ([`WakeRule::as_str`]), the strength ([`WakeStrength::as_str`]), where her
/// name stood ([`NamePos::as_str`]) and the command, each `-` when empty. A transcript that does
/// not wake because her name stands in the middle of a sentence gives `none` with `mid` in the
/// name column.
pub fn match_line(text: &str) -> String {
    let dash = |s: &str| {
        if s.is_empty() {
            "-".to_string()
        } else {
            s.to_string()
        }
    };
    let Some(m) = match_wake(text) else {
        let mid = name_position(text).filter(|p| *p == NamePos::Mid);
        let at = mid.map_or("-", NamePos::as_str);
        return format!("none\t-\t-\t{at}\t-");
    };
    let at = m.name_at.map_or("-", NamePos::as_str);
    let command = dash(&m.command.replace('\t', " "));
    format!(
        "wake\t{}\t{}\t{at}\t{command}",
        m.rule.as_str(),
        m.strength.as_str()
    )
}

/// What the early-close work and the wake report add to the json of a spooled session
/// ([`spool_body`]).
#[derive(Clone, Copy, Debug, Default)]
pub struct SpoolExtra<'a> {
    /// How the session was woken: `"wake"` and `"busy"` in the json, for a `wake` origin only,
    /// whether or not `EARLY` is on.
    pub wake: Option<WakeInfo>,
    /// The capture was closed early ([`early_decision`]).
    pub early: bool,
    /// The text is a command the relay's matcher would run for the session's origin
    /// ([`relay_intent`]).
    pub intent: Option<&'a Intent>,
}

/// The JSON body of a spooled session (one line, newline-terminated). `bare` says the session
/// was opened by a bare name wake that was acknowledged ("Iris", then the ack clip, then the
/// command, see [`bare_wake_counts`]): it adds `"bare":true` after `origin`, so the relay can say it did not catch the
/// command when nothing answers. False leaves the key out, and a reader takes a missing key
/// as false. `heard_ms` and `spooled_ms` (unix milliseconds when his speech ended and when the
/// file was written) follow, always, so the relay can log how long the listener took. Then
/// `"early":true` when the capture was closed early ([`early_decision`]; the key is left out
/// otherwise) and `"intent":{"name":...,"args":{...}}` when the relay's matcher would run the
/// text for this origin ([`relay_intent`]; left out otherwise, and with `EARLY=0` always).
/// A `wake` session also carries `"wake":"name"|"weak"` and `"busy":<n>` ([`WakeInfo`]) right
/// after `bare`, with `EARLY` on or off, and `"name_at":"alone"|"first"|"last"` after them when
/// the wake was by her name ([`NamePos`]; left out for "Friday" and for a sound-alike); the keys
/// are left out for the other origins.
pub fn spool_body(
    text: &str,
    audio: &str,
    origin: Origin,
    bare: bool,
    heard_ms: u64,
    spooled_ms: u64,
    extra: &SpoolExtra,
) -> String {
    let bare = if bare { ",\"bare\":true" } else { "" };
    let wake = extra
        .wake
        .filter(|_| origin == Origin::Wake)
        .map(|w| {
            let at = w
                .name_at
                .map(|p| format!(",\"name_at\":\"{}\"", p.as_str()))
                .unwrap_or_default();
            format!(
                ",\"wake\":\"{}\",\"busy\":{}{at}",
                w.strength.as_str(),
                w.busy
            )
        })
        .unwrap_or_default();
    let early = if extra.early { ",\"early\":true" } else { "" };
    let intent = extra
        .intent
        .map(|i| format!(",\"intent\":{}", i.json()))
        .unwrap_or_default();
    format!(
        "{{\"text\":{text:?},\"audio\":{audio:?},\"origin\":\"{}\"{bare}{wake},\"heard_ms\":{heard_ms},\"spooled_ms\":{spooled_ms}{early}{intent}}}\n",
        origin.as_str()
    )
}

/// The window in which speech needs no wake word: a follow window opened by a wake phrase
/// or by the relay's `.follow` once a reply was spoken, or an answer window opened by the
/// relay's `.arm`. Only those open or extend it; a follow-up does not, or background speech
/// would keep it open forever. The relay's `.arm` never turns a window that is already open
/// into an answer window ([`Window::arm`]), and `.follow` never touches an open answer window
/// ([`Window::follow`]). It starts closed.
#[derive(Clone, Copy, Debug, PartialEq)]
pub struct Window {
    end: f64,
    armed: bool,
}

impl Window {
    /// No window: nothing is a follow-up until a wake phrase or the relay opens one.
    pub const fn closed() -> Self {
        Window {
            end: f64::NEG_INFINITY,
            armed: false,
        }
    }

    /// A wake phrase (bare or with a command) ending at `now` opens a follow window of
    /// `follow_s` seconds.
    pub fn wake(&mut self, now: f64, follow_s: f64) {
        self.end = now + follow_s;
        self.armed = false;
    }

    /// The relay's `.arm` file, seen at `now`, opens an answer window of `arm_s` seconds.
    /// While his own wake or follow window is still open at `now` it only lengthens that
    /// window (to `now + arm_s` if that is later) and leaves it a follow window: what he
    /// says in it is his conversation, not an answer the relay may mistake for background
    /// speech. An answer window that is already open is renewed.
    pub fn arm(&mut self, now: f64, arm_s: f64) {
        let until = now + arm_s;
        if self.covers(now) && !self.armed {
            self.end = self.end.max(until);
        } else {
            self.end = until;
            self.armed = true;
        }
    }

    /// The relay's `.follow` file, seen at `now`: a reply has just been spoken to the end,
    /// so what he says next is his follow-up and needs no wake word for `follow_s` seconds,
    /// as after a wake phrase. His own follow window that is still open only gets longer (to
    /// `now + follow_s` if that is later). An answer window that is still open is left as it
    /// is: his answer to the question is expected, and the relay judges it with its own
    /// checks. An answer window that has run out is no window, so a follow window opens.
    pub fn follow(&mut self, now: f64, follow_s: f64) {
        if self.armed && self.covers(now) {
            return;
        }
        self.end = self.end.max(now + follow_s);
        self.armed = false;
    }

    /// Update the window after an utterance was routed at `now`. Only a wake extends it;
    /// a follow-up, a lone media command and ignored speech leave it as it is.
    pub fn after(&mut self, route: &Route, now: f64, follow_s: f64) {
        if matches!(route, Route::WakeCommand(_) | Route::BareWake) {
            self.wake(now, follow_s);
        }
    }

    /// Audio time at which the window ends (negative infinity while it is closed).
    pub fn end(&self) -> f64 {
        self.end
    }

    /// True when the window was opened by the relay, not by a wake phrase.
    pub fn armed(&self) -> bool {
        self.armed
    }

    /// Whether an utterance that began at `started_at` began inside the window.
    pub fn covers(&self, started_at: f64) -> bool {
        started_at <= self.end
    }
}

/// What to do with a transcribed utterance.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Route {
    /// A wake phrase followed by this command.
    WakeCommand(String),
    /// A wake phrase on its own.
    BareWake,
    /// Speech without a wake phrase inside the window, or the next phrase of a wake or follow
    /// session that is still open; joins or opens a session.
    FollowUp,
    /// A lone media command; spooled at once as its own session ([`Origin::Heard`]).
    Heard,
    /// Anything else without a wake phrase: dropped.
    Ignored,
    /// A whole-utterance stop or hold phrase heard while she speaks or a request is working
    /// ([`wake::whole_barge`]): written to `.barge`, never spooled, never a request.
    Barge(BargeKind),
}

/// The open session, as far as routing is concerned (the session itself lives in `main.rs`).
#[derive(Clone, Copy, Debug, PartialEq)]
pub struct OpenSession {
    /// Some utterance in it held a wake phrase.
    pub woke: bool,
    /// It was opened by speech in a follow window.
    pub opened_in_follow: bool,
    /// Seconds of audio it holds so far.
    pub audio_s: f64,
}

impl OpenSession {
    /// Whether it is his own wake or follow conversation: a wake phrase is in it, or speech
    /// in a follow window opened it. False for a session only the relay's answer window
    /// opened, which may hold nothing but background speech.
    pub fn is_conversation(&self) -> bool {
        self.woke || self.opened_in_follow
    }
}

/// The limits on how an utterance with no wake phrase is routed.
#[derive(Clone, Copy, Debug, PartialEq)]
pub struct RouteLimits {
    /// Most words in a lone media command ([`heard_command`]).
    pub heard_max_words: usize,
    /// Longest audio in seconds of a lone media command.
    pub heard_max_s: f64,
    /// Most seconds of audio an open wake or follow session may hold and still take more
    /// speech after its window has ended ([`joins_open_session`]).
    pub session_max_s: f64,
}

/// Whether an utterance with no wake phrase joins the session that is open, whatever the
/// window says. A session that holds a wake phrase, or was opened in a follow window, is his
/// own conversation: its next phrase belongs to it even when a long request has outlasted the
/// window, because the session is only written out `DISPATCH_S` after its last utterance.
/// A session opened only by the relay's answer window never takes it (that could be the TV),
/// and neither does one that already holds `session_max_s` seconds of audio, so background
/// speech with short gaps cannot hold a session open forever: it is then dispatched as usual.
pub fn joins_open_session(open: Option<OpenSession>, session_max_s: f64) -> bool {
    open.is_some_and(|s| s.is_conversation() && s.audio_s < session_max_s)
}

/// Whether an utterance with no wake phrase that began at `started_at` can still become part of
/// the session that is `open`: it began inside the window, or it joins whenever it comes
/// ([`joins_open_session`]). A capture that cannot has nothing to add to a session that is ready,
/// so the session does not wait for it (`false`: [`session_due`] need not hold it back). A wake
/// phrase in such a capture opens a session of its own.
pub fn can_join_session(
    started_at: f64,
    window: &Window,
    open: Option<OpenSession>,
    session_max_s: f64,
) -> bool {
    window.covers(started_at) || joins_open_session(open, session_max_s)
}

/// Decide what a transcribed utterance is. A wake phrase wins. Without one, speech inside a
/// wake/follow window, or the next phrase of a wake or follow session that is still `open`
/// ([`joins_open_session`]), is a follow-up, even if it is a media command (inside his own
/// conversation it stays a follow-up). Otherwise a short media command ([`heard_command`])
/// with no window, or with only the relay's answer window open, is `Heard`; any other speech
/// in the answer window is a follow-up (the answer to the relay's question). Empty text is
/// never a follow-up. `started_at` is the audio time at which the utterance began. The
/// keyword spotter is not consulted; see [`route_utterance_kws`].
pub fn route_utterance(
    text: &str,
    audio_s: f64,
    started_at: f64,
    window: &Window,
    open: Option<OpenSession>,
    limits: &RouteLimits,
) -> Route {
    route_utterance_kws(
        text,
        audio_s,
        started_at,
        window,
        open,
        limits,
        KwsGate::OFF,
    )
    .route
}

/// What the keyword spotter does to the wake decision (`KWS_MODE`).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum KwsMode {
    /// The spotter is not consulted: every wake match wakes.
    Off,
    /// Every wake match wakes as in `Off`; the listener logs whether the spotter agreed.
    Shadow,
    /// A [`WakeStrength::Weak`] wake without a keyword hit is not a wake.
    Enforce,
}

impl KwsMode {
    /// The mode named by `s` (`off`, `shadow` or `enforce`, any case); `None` for anything else.
    pub fn parse(s: &str) -> Option<KwsMode> {
        match s.trim().to_ascii_lowercase().as_str() {
            "off" => Some(KwsMode::Off),
            "shadow" => Some(KwsMode::Shadow),
            "enforce" => Some(KwsMode::Enforce),
            _ => None,
        }
    }

    /// The name `KWS_MODE` takes for this mode.
    pub fn as_str(self) -> &'static str {
        match self {
            KwsMode::Off => "off",
            KwsMode::Shadow => "shadow",
            KwsMode::Enforce => "enforce",
        }
    }
}

/// The mode and whether a keyword hit fell inside the utterance being routed.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct KwsGate {
    /// What the spotter may decide.
    pub mode: KwsMode,
    /// A hit fell inside the utterance's window ([`hit_in_window`]).
    pub hit: bool,
}

impl KwsGate {
    /// The spotter is not consulted.
    pub const OFF: KwsGate = KwsGate {
        mode: KwsMode::Off,
        hit: false,
    };

    /// Whether a wake of this strength stands: a name always does, a weak one unless the mode
    /// is `enforce` and the spotter heard nothing.
    pub fn lets_through(self, strength: WakeStrength) -> bool {
        strength == WakeStrength::Name || self.mode != KwsMode::Enforce || self.hit
    }
}

/// How an utterance was routed and what the keyword gate did to it.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Decision {
    /// What to do with the utterance.
    pub route: Route,
    /// The strength of the wake match in the transcript, `None` when it holds no wake phrase.
    pub strength: Option<WakeStrength>,
    /// The rule that matched the wake in the transcript, `None` when it holds no wake phrase.
    pub rule: Option<WakeRule>,
    /// Where her name stood in the wake ([`NamePos`]), `None` for "Friday", a sound-alike or no
    /// wake phrase.
    pub name_at: Option<NamePos>,
    /// A wake match was set aside by the gate (`enforce`, weak, no hit): `route` is then what
    /// the utterance would be without a wake phrase.
    pub dropped: bool,
    /// Her name stands in the middle of a sentence ([`NamePos::Mid`]): the transcript does not
    /// wake her, and `route` is what any speech without a wake phrase gets.
    pub name_mid: bool,
}

/// [`route_utterance`] with the keyword gate: a wake match that `gate` does not let through
/// is treated as if the transcript held no wake phrase (follow-up, heard or ignored).
pub fn route_utterance_kws(
    text: &str,
    audio_s: f64,
    started_at: f64,
    window: &Window,
    open: Option<OpenSession>,
    limits: &RouteLimits,
    gate: KwsGate,
) -> Decision {
    let found = match_wake(text);
    let strength = found.as_ref().map(|w| w.strength);
    let rule = found.as_ref().map(|w| w.rule);
    let name_at = found.as_ref().and_then(|w| w.name_at);
    let name_mid = found.is_none() && name_position(text) == Some(NamePos::Mid);
    let standing = found.filter(|w| gate.lets_through(w.strength));
    let dropped = strength.is_some() && standing.is_none();
    let route = match standing.map(|w| w.command) {
        Some(cmd) if !cmd.is_empty() => Route::WakeCommand(cmd),
        Some(_) => Route::BareWake,
        None => route_without_wake(text, audio_s, started_at, window, open, limits),
    };
    Decision {
        route,
        strength,
        rule,
        name_at,
        dropped,
        name_mid,
    }
}

/// Seconds before the start of an utterance's audio from which a keyword hit still counts.
/// The spotter can only fire after a word has been said, and the capture already starts half
/// a second before the sound that triggered it, so this is a small margin for the 100 ms
/// chunk grid, kept short so that a hit from the sound before does not count.
pub const KWS_LEAD_S: f64 = 0.3;

/// Seconds after the end of an utterance's audio up to which a keyword hit still counts, and
/// the seconds of silence the listener feeds the spotter at the end of a capture to collect
/// it. The spotter fired 0.4 to 0.8 s after the word on the recorded calls; an utterance ends
/// `END_SILENCE_S` (0.6 s with the VAD) after the last speech, so a hit for a word at the very
/// end can still arrive up to about 0.2 s after the capture closed. 0.8 s is the longest
/// observed delay, so it is also the longest tail.
pub const KWS_TAIL_S: f64 = 0.8;

/// Most keyword hits remembered; the oldest go first.
const MAX_HITS: usize = 32;

/// Whether any of `hits` (audio times at which the spotter fired) falls inside the window of an
/// utterance whose audio ran from `start` to `end`: from [`KWS_LEAD_S`] before `start` to
/// [`KWS_TAIL_S`] after `end`, both ends included.
pub fn hit_in_window(hits: &[f64], start: f64, end: f64) -> bool {
    hits.iter()
        .any(|&t| t >= start - KWS_LEAD_S && t <= end + KWS_TAIL_S)
}

/// The audio times at which the keyword spotter fired and no utterance has claimed yet.
#[derive(Debug, Default)]
pub struct KwsHits {
    times: Vec<f64>,
}

impl KwsHits {
    /// Remember a hit at audio time `t`.
    pub fn record(&mut self, t: f64) {
        if self.times.len() == MAX_HITS {
            self.times.remove(0);
        }
        self.times.push(t);
    }

    /// Whether a hit falls in the window of the utterance that ran from `start` to `end`
    /// ([`hit_in_window`]), without using any up.
    pub fn any(&self, start: f64, end: f64) -> bool {
        hit_in_window(&self.times, start, end)
    }

    /// Whether a hit falls in the window of the utterance that ran from `start` to `end`
    /// ([`hit_in_window`]). Every hit up to the end of that window is used up, whether it
    /// counted or lay before the window, so no hit is claimed by two utterances.
    pub fn take(&mut self, start: f64, end: f64) -> bool {
        let hit = hit_in_window(&self.times, start, end);
        let last = end + KWS_TAIL_S;
        self.times.retain(|&t| t > last);
        hit
    }
}

/// [`route_utterance`] for an utterance with no wake phrase.
fn route_without_wake(
    text: &str,
    audio_s: f64,
    started_at: f64,
    window: &Window,
    open: Option<OpenSession>,
    limits: &RouteLimits,
) -> Route {
    let said = !text.trim().is_empty();
    let in_window = said && window.covers(started_at);
    let own = said && joins_open_session(open, limits.session_max_s);
    if (in_window && !window.armed()) || own {
        return Route::FollowUp;
    }
    if heard_command(text, audio_s, limits.heard_max_words, limits.heard_max_s) {
        return Route::Heard;
    }
    if in_window {
        return Route::FollowUp;
    }
    Route::Ignored
}

/// With a VAD model, a capture in which it never heard speech (music without vocals) is not
/// worth a Parakeet decode. Without one the level cannot tell, so every capture is decoded.
pub fn skip_decode(has_vad: bool, heard_speech: bool) -> bool {
    has_vad && !heard_speech
}

/// Seconds of digital silence the retry puts on each side of a capture whose first decode came
/// back empty.
pub const RETRY_PAD_S: f64 = 0.5;

/// `audio` with `pad_s` seconds of digital silence before and after it (none for a negative or
/// zero `pad_s`).
pub fn padded(audio: &[f32], pad_s: f64) -> Vec<f32> {
    let pad = (pad_s.max(0.0) * f64::from(SR)).round() as usize;
    let mut out = vec![0.0; pad];
    out.extend_from_slice(audio);
    out.resize(out.len() + pad, 0.0);
    out
}

/// The final decode of a capture: `decode(audio)`, and when that is empty (blank after trimming)
/// and the VAD confirmed speech in the capture, one more decode of the audio with
/// [`RETRY_PAD_S`] of silence on each side. Returns the text and whether the retry ran. A model
/// that reads a short, tight capture as nothing often reads the same words once they are padded.
/// With `speech_confirmed` false (no VAD model, so the level cannot say whether it was speech)
/// there is no retry.
pub fn decode_retrying<F: Fn(&[f32]) -> String>(
    decode: F,
    audio: &[f32],
    speech_confirmed: bool,
) -> (String, bool) {
    let text = decode(audio);
    if !text.trim().is_empty() || !speech_confirmed {
        return (text, false);
    }
    (decode(&padded(audio, RETRY_PAD_S)), true)
}

/// Tracks whether the speaker has started and for how long they have been quiet since.
/// Fed one flag per chunk, from the VAD or from the energy threshold.
#[derive(Default)]
pub struct Endpoint {
    spoke: bool,
    heard: bool,
    quiet: usize,
}

impl Endpoint {
    /// A new capture; `spoke` is true when something already triggered it.
    pub fn new(spoke: bool) -> Self {
        Endpoint {
            spoke,
            heard: false,
            quiet: 0,
        }
    }

    /// Record one chunk: speech resets the quiet count, anything else extends it.
    pub fn push(&mut self, speech: bool) {
        if speech {
            self.spoke = true;
            self.heard = true;
            self.quiet = 0;
        } else {
            self.quiet += 1;
        }
    }

    /// Whether any speech has been seen in this capture.
    pub fn spoke(&self) -> bool {
        self.spoke
    }

    /// Whether a chunk was flagged as speech in this capture. Unlike [`Endpoint::spoke`] this
    /// is not set by whatever triggered the capture, only by the VAD or level feed.
    pub fn heard(&self) -> bool {
        self.heard
    }

    /// Quiet chunks in a row since the last speech chunk (0 while he is speaking).
    pub fn quiet(&self) -> usize {
        self.quiet
    }

    /// The utterance is over: speech was heard, then `quiet_needed` quiet chunks in a row.
    pub fn ended(&self, quiet_needed: usize) -> bool {
        self.spoke && self.quiet >= quiet_needed
    }
}

/// Seconds into a capture at which one that is not yet part of a wake or follow conversation
/// but already carries a keyword-spotter hit is decoded once, to see whether it holds a wake
/// phrase ([`EarlyState::poll_due`]). The same moment as the first barge-in check, whose
/// decode (when Iris is speaking) serves the early close too.
pub const WAKE_PROBE_S: f64 = 1.2;

/// The early-close settings (`EARLY`, `EARLY_POLL_S`, `EARLY_CONFIRM_S`, `EARLY_MAX_S`).
#[derive(Clone, Copy, Debug, PartialEq)]
pub struct EarlyCfg {
    /// `EARLY`: false never decodes a partial for it and never closes a capture early.
    pub on: bool,
    /// Seconds of audio between two partial decodes.
    pub poll_s: f64,
    /// Seconds without speech that confirm a complete command is finished.
    pub confirm_s: f64,
    /// A capture this long or longer is no longer decoded for it.
    pub max_s: f64,
}

impl EarlyCfg {
    /// `EARLY_POLL_S` when unset.
    pub const POLL_S: f64 = 0.3;
    /// `EARLY_CONFIRM_S` when unset.
    pub const CONFIRM_S: f64 = 0.4;
    /// `EARLY_MAX_S` when unset.
    pub const MAX_S: f64 = 8.0;

    /// The settings as given, made safe: a poll no shorter than one chunk, a confirmation no
    /// shorter than one chunk (see [`quiet_chunks`]), and a cap that is a number (an unset or
    /// unreadable one is [`EarlyCfg::MAX_S`]).
    pub fn new(on: bool, poll_s: f64, confirm_s: f64, max_s: f64) -> Self {
        EarlyCfg {
            on,
            poll_s: poll_s.max(CHUNK_S),
            confirm_s: confirm_s.max(CHUNK_S),
            max_s: if max_s.is_finite() {
                max_s
            } else {
                Self::MAX_S
            },
        }
    }

    /// Quiet chunks that confirm a finished command.
    pub fn confirm_chunks(&self) -> usize {
        quiet_chunks(self.confirm_s)
    }
}

/// The value of an on/off switch that is on when unset (`EARLY`, `DUCK`): `0`, `off`, `false`
/// or `no` turn it off, `1`, `on`, `true` or `yes` leave it on (any case). Anything else is an
/// error naming `name`, so a typo cannot leave the feature running when it was meant to be off.
pub fn switch_enabled(name: &str, raw: Option<&str>) -> Result<bool, String> {
    let Some(v) = raw else {
        return Ok(true);
    };
    match v.trim().to_ascii_lowercase().as_str() {
        "0" | "off" | "false" | "no" => Ok(false),
        "1" | "on" | "true" | "yes" => Ok(true),
        _ => Err(format!("{name} must be 0 or 1, got {v:?}")),
    }
}

/// A numeric setting that must satisfy `ok`: `default` when `raw` is unset, the parsed value when
/// it parses and `ok` accepts it, else an error naming `name` and what was `wanted` ("a number
/// above 0", "a whole number from 0 to 99"), so a typo or a value that would break the feature
/// stops the listener at start instead of changing its behaviour quietly.
pub fn checked_num<T: std::str::FromStr>(
    name: &str,
    raw: Option<&str>,
    default: T,
    ok: impl Fn(&T) -> bool,
    wanted: &str,
) -> Result<T, String> {
    let Some(v) = raw else {
        return Ok(default);
    };
    match v.trim().parse::<T>() {
        Ok(n) if ok(&n) => Ok(n),
        _ => Err(format!("{name} must be {wanted}, got {v:?}")),
    }
}

/// A finite number above zero (`DUCK_MAX_S`, `WAKE_BUSY_S`, `MISS_WINDOW_S`).
pub fn positive(raw: Option<&str>, name: &str, default: f64) -> Result<f64, String> {
    checked_num(
        name,
        raw,
        default,
        |v| v.is_finite() && *v > 0.0,
        "a number above 0",
    )
}

/// A finite number of zero or more (`DUCK_HOLD_S`).
pub fn non_negative(raw: Option<&str>, name: &str, default: f64) -> Result<f64, String> {
    checked_num(
        name,
        raw,
        default,
        |v| v.is_finite() && *v >= 0.0,
        "a number of 0 or more",
    )
}

/// The value of `EARLY` ([`switch_enabled`]).
pub fn early_enabled(raw: Option<&str>) -> Result<bool, String> {
    switch_enabled("EARLY", raw)
}

/// The value of `STOP_HOLD` ([`switch_enabled`]).
pub fn stop_hold_enabled(raw: Option<&str>) -> Result<bool, String> {
    switch_enabled("STOP_HOLD", raw)
}

/// What to do with a capture after a partial decode (or a quiet chunk).
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum EarlyAction {
    /// Nothing yet: keep capturing and keep decoding partials.
    Keep,
    /// Close the capture now: the command is complete and the silence is confirmed.
    Close(Intent),
    /// Stop decoding partials for this capture: it cannot become a command, it is too long, or
    /// the feature is off.
    Stop,
}

/// Decide from the command text of the latest partial `command` (the wake phrase already
/// taken off). `secs` is the capture length, `quiet` the chunks without speech at its end and
/// `fresh` says the partial was decoded after the last speech chunk, so it holds everything
/// he said. A finished command ([`Intent::closable`]: exact, no free-text slot) is closed on
/// once `EARLY_CONFIRM_S` of silence follows (a lone "play", "stop" or "cancel" is not:
/// [`bare_opener`]; nor is a command that one more word turns into a different one:
/// [`starts_another`]); text that could still grow into one ([`closable_prefix`]) is kept;
/// anything else stops the decoding for this capture: text that cannot become a command, one
/// that has entered a free-text slot ("play bohemian", "remind me to call"), one that is only
/// a slipped match (`fuzzy`) once its silence is confirmed, `EARLY_MAX_S` and `EARLY=0`.
pub fn early_decision(
    cfg: &EarlyCfg,
    secs: f64,
    quiet: usize,
    fresh: bool,
    command: &str,
) -> EarlyAction {
    if !cfg.on || secs >= cfg.max_s {
        return EarlyAction::Stop;
    }
    decide_text(command, fresh && quiet >= cfg.confirm_chunks())
}

/// Whether a capture holding `command`, matched as `intent`, may be closed on: a finished
/// command ([`Intent::closable`]) that is no lone opener ([`bare_opener`]) and not the start of
/// a different command ([`starts_another`]: "play the song" begins "play the song <name>").
fn closes(intent: &Intent, command: &str) -> bool {
    intent.closable() && !bare_opener(command) && !starts_another(command)
}

/// [`early_decision`] on the text alone; `settled`: the partial is fresh and the confirming
/// silence has come.
fn decide_text(command: &str, settled: bool) -> EarlyAction {
    match match_intent(command) {
        Some(i) if settled && closes(&i, command) => EarlyAction::Close(i),
        Some(i) if settled && i.fuzzy => EarlyAction::Stop,
        _ if closable_prefix(command) => EarlyAction::Keep,
        _ => EarlyAction::Stop,
    }
}

/// The early-close state of one capture: whether a wake phrase was seen, when the last
/// partial was decoded and what it said. Pure, so the schedule is unit tested; `main.rs` only
/// runs the decode when [`EarlyState::poll_due`] says so.
#[derive(Clone, Debug)]
pub struct EarlyState {
    /// A partial of this capture held a wake phrase.
    woke: bool,
    /// The one wake-phrase probe has run.
    probed: bool,
    /// Partials are still decoded for this capture.
    live: bool,
    /// Capture length of the last partial decode (or of the start).
    last_poll_s: f64,
    /// The command in the last partial, wake phrase taken off.
    command: String,
    /// Capture length that last partial covered; negative infinity before the first.
    decoded_s: f64,
}

impl EarlyState {
    /// A capture that starts `start_s` seconds long (its lead-in and first chunk).
    pub fn new(start_s: f64) -> Self {
        EarlyState {
            woke: false,
            probed: false,
            live: true,
            last_poll_s: start_s,
            command: String::new(),
            decoded_s: f64::NEG_INFINITY,
        }
    }

    /// Whether the last partial covers all the speech so far: it was decoded after the last
    /// chunk that held speech (`quiet` chunks ago).
    fn fresh(&self, secs: f64, quiet: usize) -> bool {
        self.decoded_s + 1e-6 >= secs - quiet as f64 * CHUNK_S
    }

    /// Whether a partial decode is due at capture length `secs`, with `quiet` chunks without
    /// speech at its end. `conversation`: the capture belongs to a wake or follow session (or
    /// a follow window is open); `speech`: speech was heard in it; `spotter_hit`: the keyword
    /// spotter already fired inside it. In a conversation (or once a wake phrase was seen) a
    /// decode is due every `EARLY_POLL_S`, and once more when the confirming silence has come
    /// and the last partial is older than the last speech. A capture that is not a
    /// conversation costs no decode of its own, as without the early close: only one that
    /// carries a spotter hit is decoded once, at [`WAKE_PROBE_S`], to look for a wake phrase
    /// (a partial the barge-in check decoded is taken by [`EarlyState::record`] as well).
    /// Never past `EARLY_MAX_S`, after the text stopped being a command that can be closed on
    /// (see [`early_decision`]), or with `EARLY=0`.
    pub fn poll_due(
        &self,
        cfg: &EarlyCfg,
        secs: f64,
        quiet: usize,
        conversation: bool,
        speech: bool,
        spotter_hit: bool,
    ) -> bool {
        if !self.polling(cfg, secs, speech) {
            return false;
        }
        if !(conversation || self.woke) {
            return self.probe_due(secs, spotter_hit);
        }
        let interval = secs - self.last_poll_s >= cfg.poll_s - 1e-6;
        let confirming = quiet >= cfg.confirm_chunks() && !self.fresh(secs, quiet);
        interval || confirming
    }

    /// Whether partials are decoded for this capture at all at length `secs`.
    fn polling(&self, cfg: &EarlyCfg, secs: f64, speech: bool) -> bool {
        cfg.on && self.live && speech && secs < cfg.max_s
    }

    /// Whether the one wake-phrase probe of a capture outside a conversation is due.
    fn probe_due(&self, secs: f64, spotter_hit: bool) -> bool {
        spotter_hit && !self.probed && secs >= WAKE_PROBE_S
    }

    /// Take a partial decoded at capture length `secs`. A wake phrase in it makes this a
    /// conversation and the command is what follows it; without one the whole partial is the
    /// command when the capture is a `conversation` already, else the probe failed and the
    /// decoding stops for this capture.
    pub fn record(&mut self, secs: f64, partial: &str, conversation: bool) {
        self.probed = true;
        self.decoded_s = secs;
        self.last_poll_s = secs;
        match wake_command(partial) {
            Some(cmd) => {
                self.woke = true;
                self.command = cmd;
            }
            None if conversation || self.woke => self.command = partial.to_string(),
            None => self.live = false,
        }
    }

    /// [`early_decision`] on the last partial; a [`EarlyAction::Stop`] is final for the capture.
    pub fn decide(&mut self, cfg: &EarlyCfg, secs: f64, quiet: usize) -> EarlyAction {
        if !self.live {
            return EarlyAction::Stop;
        }
        let action = early_decision(cfg, secs, quiet, self.fresh(secs, quiet), &self.command);
        self.live = action != EarlyAction::Stop;
        action
    }
}

/// Boost `HOTWORDS_SCORE` gives the hotword when the variable is unset. sherpa-onnx's Rust
/// binding defaults to 0.0, which silently turns the boost off; 2.5 won the evaluation (6.0
/// starts turning ordinary words into "Iris").
pub const HOTWORDS_SCORE: f32 = 2.5;

/// `max_active_paths` for the hotword decoding. sherpa-onnx's default of 4 drops words for
/// Parakeet TDT (216 of 342 recorded commands changed, many came back empty); 1 gives the
/// greedy words plus the boost.
pub const HOTWORDS_PATHS: i32 = 1;

/// The keyword spotter files `KWS_STEM` names when it is unset: the `epoch-13` chunk-8 fp32
/// files of `sherpa-onnx-kws-zipformer-zh-en-3M-2025-12-20`
/// (`encoder-<stem>.onnx`, `decoder-<stem>.onnx`, `joiner-<stem>.onnx`).
pub const KWS_STEM: &str = "epoch-13-avg-2-chunk-8-left-64";

/// The value of `HOTWORDS_SCORE`: [`HOTWORDS_SCORE`] when `raw` is `None`, else `raw` when it
/// is a finite number above zero. A zero or negative score would boost nothing, which is how
/// the binding's own default fails, so it is an error rather than a silent no-op.
pub fn hotwords_score(raw: Option<&str>) -> Result<f32, String> {
    let Some(v) = raw else {
        return Ok(HOTWORDS_SCORE);
    };
    match v.trim().parse::<f32>() {
        Ok(x) if x.is_finite() && x > 0.0 => Ok(x),
        _ => Err(format!(
            "HOTWORDS_SCORE must be a number above 0, got {v:?}"
        )),
    }
}

/// Whether the Parakeet recognizer decodes with hotword boosting.
#[derive(Clone, Debug, PartialEq)]
pub enum Hotwords {
    /// `modified_beam_search` with the hotwords in `file`, the BPE vocabulary `vocab` and the
    /// boost `score`.
    On {
        /// The hotwords file (one phrase per line).
        file: String,
        /// The `bpe.vocab` that matches the model's `tokens.txt`.
        vocab: String,
        /// The boost.
        score: f32,
    },
    /// Greedy decoding, with the reason boosting is off.
    Off(String),
}

impl Hotwords {
    /// The event line that tells the journal which decoding is in use.
    pub fn log_line(&self) -> String {
        match self {
            Hotwords::On { file, vocab, score } => format!(
                "HOTWORDS on file={file} vocab={vocab} score={score} max_active_paths={HOTWORDS_PATHS}"
            ),
            Hotwords::Off(why) => format!("HOTWORDS off ({why}), greedy decoding"),
        }
    }
}

/// Decide the decoding from the `HOTWORDS_FILE` and `BPE_VOCAB` settings: boosting is on only
/// when both are set and both files exist (`exists` says whether a path does), else greedy
/// decoding with the reason.
pub fn plan_hotwords(
    file: Option<&str>,
    vocab: Option<&str>,
    score: f32,
    exists: impl Fn(&str) -> bool,
) -> Hotwords {
    let (Some(file), Some(vocab)) = (file, vocab) else {
        return Hotwords::Off("HOTWORDS_FILE and BPE_VOCAB are not both set".into());
    };
    for (name, path) in [("HOTWORDS_FILE", file), ("BPE_VOCAB", vocab)] {
        if !exists(path) {
            return Hotwords::Off(format!("{name} {path} is missing"));
        }
    }
    Hotwords::On {
        file: file.to_string(),
        vocab: vocab.to_string(),
        score,
    }
}

#[cfg(test)]
mod endpoint_tests {
    use super::{quiet_chunks, session_due, Endpoint};

    fn run(flags: &[bool], spoke: bool, needed: usize) -> bool {
        let mut e = Endpoint::new(spoke);
        flags.iter().for_each(|f| e.push(*f));
        e.ended(needed)
    }

    #[test]
    fn quiet_seconds_become_chunks() {
        assert_eq!(quiet_chunks(0.6), 6);
        assert_eq!(quiet_chunks(0.8), 8);
        assert_eq!(quiet_chunks(0.0), 1);
    }

    #[test]
    fn ends_after_enough_quiet_following_speech() {
        let (t, f) = (true, false);
        assert!(run(&[t, t, f, f, f], false, 3));
        assert!(!run(&[t, t, f, f], false, 3));
    }

    #[test]
    fn speech_resets_the_quiet_count() {
        let (t, f) = (true, false);
        assert!(!run(&[t, f, f, t, f, f], false, 3));
        assert!(run(&[t, f, f, t, f, f, f], false, 3));
    }

    #[test]
    fn no_speech_never_ends_the_utterance() {
        assert!(!run(&[false; 50], false, 3));
        assert!(run(&[false; 3], true, 3));
    }

    #[test]
    fn reports_whether_speech_was_heard() {
        let mut e = Endpoint::new(false);
        assert!(!e.spoke());
        e.push(true);
        assert!(e.spoke());
    }

    #[test]
    fn sentence_end_is_told_by_the_last_punctuation() {
        use super::ends_sentence;
        for yes in [
            "Turn on the lamp.",
            "What time is it?",
            "Stop!",
            "He said \"go.\"",
            "Okay.  ",
        ] {
            assert!(ends_sentence(yes), "{yes}");
        }
        for no in [
            "",
            "turn on the lamp",
            "I'm not sure if I can do",
            "Wait, and",
            "and then...",
            "Hmm\u{2026}",
            "Yes,",
        ] {
            assert!(!ends_sentence(no), "{no}");
        }
    }

    #[test]
    fn dispatch_wait_is_shorter_only_for_a_finished_sentence() {
        use super::dispatch_wait;
        assert_eq!(dispatch_wait("Pause the music.", false, 0.6, 0.4), 0.4);
        assert_eq!(dispatch_wait("Pause the music", false, 0.6, 0.4), 0.6);
        // never longer than DISPATCH_S, and a negative setting cannot make it negative
        assert_eq!(dispatch_wait("Pause the music.", false, 0.3, 0.4), 0.3);
        assert_eq!(dispatch_wait("Pause the music.", false, 0.6, -1.0), 0.0);
    }

    #[test]
    fn yes_no_and_armed_sessions_keep_the_full_wait() {
        use super::{dispatch_wait, is_bare_answer};
        for t in ["Yes.", "No.", "Yeah, okay.", "No, no!", "Sure."] {
            assert!(is_bare_answer(t), "{t}");
            assert_eq!(dispatch_wait(t, false, 0.6, 0.4), 0.6, "{t}");
        }
        for t in ["", "Yes, restart it.", "No wait.", "Yes. No wait, don't."] {
            assert!(!is_bare_answer(t), "{t}");
        }
        // an armed (answer window) session waits in full, whatever it says
        assert_eq!(dispatch_wait("Restart the server.", true, 0.6, 0.4), 0.6);
        assert_eq!(dispatch_wait("Restart the server.", false, 0.6, 0.4), 0.4);
    }

    /// Whether an unarmed session whose speech ended at 10.0 s (follow window to 18.0 s) is due
    /// at `now`, with DISPATCH_S 0.6 and DISPATCH_FINAL_S 0.4 applied to `text`.
    fn due_after_speech_ended_at_10(text: &str, now: f64) -> bool {
        session_due(
            true,
            now,
            10.0,
            18.0,
            super::dispatch_wait(text, false, 0.6, 0.4),
            false,
        )
    }

    #[test]
    fn a_correction_right_after_yes_joins_it() {
        // "Yes." is still open 0.5 s after it ended, so the correction can still join it
        assert!(!due_after_speech_ended_at_10("Yes.", 10.5));
        assert!(due_after_speech_ended_at_10("Yes.", 10.6));
    }

    #[test]
    fn finished_sentence_dispatches_sooner_through_session_due() {
        assert!(due_after_speech_ended_at_10("Pause the music.", 10.4));
        assert!(!due_after_speech_ended_at_10("Pause the music", 10.4));
        assert!(due_after_speech_ended_at_10("Pause the music", 10.6));
    }

    #[test]
    fn session_with_command_goes_after_dispatch_delay() {
        assert!(!session_due(true, 11.4, 10.0, 18.0, 1.5, false));
        assert!(session_due(true, 11.5, 10.0, 18.0, 1.5, false));
    }

    #[test]
    fn heard_is_set_by_speech_chunks_only() {
        let mut e = Endpoint::new(true);
        assert!(e.spoke() && !e.heard());
        e.push(false);
        assert!(!e.heard());
        e.push(true);
        assert!(e.heard());
    }

    #[test]
    fn nothing_leaves_while_speech_is_being_captured() {
        // long after the dispatch delay, with or without a command in the session
        assert!(!session_due(true, 20.0, 10.0, 18.0, 1.5, true));
        assert!(!session_due(false, 30.0, 10.0, 18.0, 1.5, true));
    }

    #[test]
    fn short_pause_does_not_split_a_request() {
        // "Yes." ends at 10.0 (session last_end 10.6 after the 0.6 s of quiet); "but don't
        // restart it" starts 0.8 s later and is still being captured at 12.2.
        let (last_end, window_end, dispatch) = (10.6, 18.6, 1.5);
        // the old rule would have sent "Yes." alone at 12.1, while the capture runs
        assert!(!session_due(
            true, 12.1, last_end, window_end, dispatch, true
        ));
        assert!(!session_due(
            true, 12.2, last_end, window_end, dispatch, true
        ));
        // the capture ends at 13.4 and joins the session: last_end moves, the wait restarts
        let last_end = 13.4;
        assert!(!session_due(
            true, 14.8, last_end, window_end, dispatch, false
        ));
        assert!(session_due(
            true, 14.9, last_end, window_end, dispatch, false
        ));
    }

    #[test]
    fn session_without_command_waits_for_its_window() {
        assert!(!session_due(false, 18.0, 10.0, 18.0, 1.5, false));
        assert!(session_due(false, 18.1, 10.0, 18.0, 1.5, false));
        assert!(!session_due(false, 12.0, 10.0, 18.0, 1.5, false));
    }
}

#[cfg(test)]
mod session_meta_tests {
    use super::{
        bare_wake_counts, decode_retrying, heard_at_ms, padded, session_origin, skip_decode,
        spool_body, Origin, SpoolExtra, WakeInfo, WakeStrength, RETRY_PAD_S, SR,
    };
    use std::cell::RefCell;

    #[test]
    fn speech_ends_one_silence_before_a_silent_close_and_at_a_cut_one() {
        // silence closed it: he stopped END_SILENCE_S (0.6 s) before the close
        assert_eq!(heard_at_ms(10_000, true, 0.6), 9_400);
        assert_eq!(heard_at_ms(10_000, true, 0.8), 9_200);
        // MAX_UTTERANCE_S cut it while he was still talking: the close is the end
        assert_eq!(heard_at_ms(10_000, false, 0.6), 10_000);
        // never below zero
        assert_eq!(heard_at_ms(300, true, 0.6), 0);
    }

    #[test]
    fn only_an_acknowledged_name_wake_makes_a_session_bare() {
        assert!(bare_wake_counts(Some(WakeStrength::Name), true));
        // a sound-alike ("It is." from a TV), with or without the ack
        assert!(!bare_wake_counts(Some(WakeStrength::Weak), true));
        assert!(!bare_wake_counts(Some(WakeStrength::Weak), false));
        // the name, but the ack clip did not play (she was speaking, or no clip is set)
        assert!(!bare_wake_counts(Some(WakeStrength::Name), false));
        // no wake at all
        assert!(!bare_wake_counts(None, true));
    }

    #[test]
    fn a_wake_phrase_wins() {
        assert_eq!(session_origin(true, false), Origin::Wake);
        assert_eq!(session_origin(true, true), Origin::Wake);
    }

    #[test]
    fn follow_needs_a_follow_window_and_no_wake() {
        assert_eq!(session_origin(false, true), Origin::Follow);
    }

    #[test]
    fn only_the_answer_window_gives_armed() {
        assert_eq!(session_origin(false, false), Origin::Armed);
    }

    #[test]
    fn origin_words_are_the_protocol() {
        assert_eq!(Origin::Wake.as_str(), "wake");
        assert_eq!(Origin::Follow.as_str(), "follow");
        assert_eq!(Origin::Armed.as_str(), "armed");
        assert_eq!(Origin::Heard.as_str(), "heard");
    }

    #[test]
    fn spool_json_keeps_the_old_fields_and_adds_origin() {
        assert_eq!(
            spool_body("play \"it\"", "17.wav", Origin::Armed, false, 1000, 2500, &SpoolExtra::default()),
            "{\"text\":\"play \\\"it\\\"\",\"audio\":\"17.wav\",\"origin\":\"armed\",\"heard_ms\":1000,\"spooled_ms\":2500}\n"
        );
        assert_eq!(
            spool_body("stop the song", "18.wav", Origin::Heard, false, 1000, 2500, &SpoolExtra::default()),
            "{\"text\":\"stop the song\",\"audio\":\"18.wav\",\"origin\":\"heard\",\"heard_ms\":1000,\"spooled_ms\":2500}\n"
        );
    }

    #[test]
    fn the_bare_key_is_written_only_when_true_and_the_json_stays_one_line() {
        let bare = spool_body(
            "stop the songs",
            "19.wav",
            Origin::Wake,
            true,
            1000,
            2500,
            &SpoolExtra::default(),
        );
        assert_eq!(
            bare,
            "{\"text\":\"stop the songs\",\"audio\":\"19.wav\",\"origin\":\"wake\",\"bare\":true,\"heard_ms\":1000,\"spooled_ms\":2500}\n"
        );
        assert_eq!(bare.matches('\n').count(), 1);
        let plain = spool_body(
            "stop the songs",
            "19.wav",
            Origin::Wake,
            false,
            1000,
            2500,
            &SpoolExtra::default(),
        );
        assert!(!plain.contains("bare"), "{plain}");
        assert_eq!(plain.matches('\n').count(), 1);
    }

    /// The json of a wake session with `extra`, under `origin`.
    fn wake_json(origin: Origin, extra: &SpoolExtra) -> String {
        spool_body("stop", "7.wav", origin, false, 1000, 2500, extra)
    }

    #[test]
    fn a_wake_session_says_how_strong_the_wake_was_and_how_busy_the_room_was() {
        let weak = SpoolExtra {
            wake: Some(WakeInfo::of(Some(WakeStrength::Weak), 3)),
            ..SpoolExtra::default()
        };
        assert_eq!(
            wake_json(Origin::Wake, &weak),
            "{\"text\":\"stop\",\"audio\":\"7.wav\",\"origin\":\"wake\",\"wake\":\"weak\",\"busy\":3,\"heard_ms\":1000,\"spooled_ms\":2500}\n"
        );
        let name = SpoolExtra {
            wake: Some(WakeInfo::of(Some(WakeStrength::Name), 0)),
            ..SpoolExtra::default()
        };
        let json = spool_body("stop", "7.wav", Origin::Wake, true, 1000, 2500, &name);
        assert!(
            json.contains("\"bare\":true,\"wake\":\"name\",\"busy\":0,\"heard_ms\""),
            "{json}"
        );
        // the other origins never carry the keys, even when the extra holds them
        for origin in [Origin::Follow, Origin::Armed, Origin::Heard] {
            let json = wake_json(origin, &weak);
            assert!(
                !json.contains("\"wake\"") && !json.contains("busy"),
                "{json}"
            );
        }
        // a wake session without the info (a test fixture) is the old json
        assert!(!wake_json(Origin::Wake, &SpoolExtra::default()).contains("busy"));
    }

    #[test]
    fn a_later_wake_keeps_the_first_busy_count_and_a_name_outranks_a_weak_one() {
        let wake = |s, busy| WakeInfo::of(Some(s), busy);
        let first = WakeInfo::merged(None, wake(WakeStrength::Weak, 3));
        assert_eq!((first.strength, first.busy), (WakeStrength::Weak, 3));
        let second = WakeInfo::merged(Some(first), wake(WakeStrength::Name, 0));
        assert_eq!((second.strength, second.busy), (WakeStrength::Name, 3));
        // a name stays a name when a weak wake follows
        let third = WakeInfo::merged(Some(second), wake(WakeStrength::Weak, 5));
        assert_eq!((third.strength, third.busy), (WakeStrength::Name, 3));
        // a weak wake after a weak one stays weak
        let fourth = WakeInfo::merged(Some(first), wake(WakeStrength::Weak, 9));
        assert_eq!((fourth.strength, fourth.busy), (WakeStrength::Weak, 3));
        // a wake without a strength counts as weak
        assert_eq!(WakeInfo::of(None, 1).strength, WakeStrength::Weak);
        // the spoken count is the first wake's too
        let first = WakeInfo::merged(None, wake(WakeStrength::Weak, 3).with_spoken(2));
        let second = WakeInfo::merged(Some(first), wake(WakeStrength::Weak, 4).with_spoken(0));
        assert_eq!((second.busy, second.spoken), (3, 2));
    }

    #[test]
    fn only_a_weak_wake_over_other_talk_is_noise() {
        let wake = |s, busy, spoken| WakeInfo::of(Some(s), busy).with_spoken(spoken);
        let min = crate::room::NOISY_WAKE_MIN;
        assert!(wake(WakeStrength::Weak, 5, min).over_other_talk());
        assert!(wake(WakeStrength::Weak, 9, min + 3).over_other_talk());
        // one voice is not a call
        assert!(!wake(WakeStrength::Weak, 5, min - 1).over_other_talk());
        // a busy room of his own failed tries (empty captures) is not other talk
        assert!(!wake(WakeStrength::Weak, 9, 0).over_other_talk());
        // a name wake is his, however loud the room
        assert!(!wake(WakeStrength::Name, 9, 9).over_other_talk());
        // a weak wake in a session that a name wake joined is a name wake
        let merged = WakeInfo::merged(
            Some(wake(WakeStrength::Weak, 5, min)),
            wake(WakeStrength::Name, 0, 0),
        );
        assert_eq!(merged.strength, WakeStrength::Name);
        assert!(!merged.over_other_talk());
    }

    #[test]
    fn captures_without_speech_skip_the_decode_only_with_a_vad() {
        assert!(skip_decode(true, false));
        assert!(!skip_decode(true, true));
        assert!(!skip_decode(false, false));
        assert!(!skip_decode(false, true));
    }

    /// A decoder that answers from `replies` in order and keeps the audio lengths it was given.
    struct Fake {
        replies: RefCell<Vec<&'static str>>,
        lens: RefCell<Vec<usize>>,
    }

    impl Fake {
        fn new(replies: &[&'static str]) -> Fake {
            let mut r = replies.to_vec();
            r.reverse();
            Fake {
                replies: RefCell::new(r),
                lens: RefCell::new(Vec::new()),
            }
        }

        fn decode(&self, audio: &[f32]) -> String {
            self.lens.borrow_mut().push(audio.len());
            self.replies.borrow_mut().pop().unwrap_or("").to_string()
        }
    }

    #[test]
    fn padding_puts_silence_on_both_ends_and_keeps_the_audio() {
        let audio = [0.5_f32, -0.5, 0.25];
        let out = padded(&audio, 0.5);
        let pad = SR as usize / 2;
        assert_eq!(out.len(), audio.len() + 2 * pad);
        assert!(out[..pad].iter().all(|x| *x == 0.0));
        assert_eq!(&out[pad..pad + 3], &audio);
        assert!(out[pad + 3..].iter().all(|x| *x == 0.0));
        assert_eq!(padded(&audio, 0.0), audio);
        assert_eq!(padded(&audio, -1.0), audio, "a negative pad is none");
    }

    #[test]
    fn a_text_is_never_decoded_twice() {
        let fake = Fake::new(&["turn on the lamp"]);
        let (text, retried) = decode_retrying(|a| fake.decode(a), &[0.1; 1600], true);
        assert_eq!((text.as_str(), retried), ("turn on the lamp", false));
        assert_eq!(fake.lens.borrow().len(), 1);
    }

    #[test]
    fn an_empty_decode_of_a_capture_with_speech_is_retried_once_padded() {
        let fake = Fake::new(&["", "pause the music"]);
        let audio = [0.1_f32; 1600];
        let (text, retried) = decode_retrying(|a| fake.decode(a), &audio, true);
        assert_eq!((text.as_str(), retried), ("pause the music", true));
        let pad = (RETRY_PAD_S * f64::from(SR)).round() as usize;
        assert_eq!(*fake.lens.borrow(), vec![1600, 1600 + 2 * pad]);
    }

    #[test]
    fn a_blank_decode_counts_as_empty_and_the_retry_is_the_last_word() {
        let fake = Fake::new(&["  ", ""]);
        let (text, retried) = decode_retrying(|a| fake.decode(a), &[0.1; 1600], true);
        assert_eq!((text.as_str(), retried), ("", true));
        assert_eq!(fake.lens.borrow().len(), 2, "one retry and no more");
    }

    #[test]
    fn without_a_vad_confirmed_speech_an_empty_decode_is_left_alone() {
        let fake = Fake::new(&["", "never read"]);
        let (text, retried) = decode_retrying(|a| fake.decode(a), &[0.1; 1600], false);
        assert_eq!((text.as_str(), retried), ("", false));
        assert_eq!(fake.lens.borrow().len(), 1);
    }
}

#[cfg(test)]
mod helper_tests {
    use super::{db, lev, pick_ack, wav_bytes, SR};

    #[test]
    fn edit_distance() {
        assert_eq!(lev("iris", "iris"), 0);
        assert_eq!(lev("iris", "iriss"), 1);
        assert_eq!(lev("", "abc"), 3);
    }

    #[test]
    fn level_in_dbfs() {
        assert_eq!(db(1.0), 0.0);
        assert!((db(0.0) + 120.0).abs() < 0.01);
    }

    #[test]
    fn wav_header_and_clamping() {
        let w = wav_bytes(&[0.0, 2.0, -2.0]);
        assert_eq!(w.len(), 44 + 3 * 2);
        assert_eq!(&w[0..4], b"RIFF");
        assert_eq!(&w[8..12], b"WAVE");
        assert_eq!(u32::from_le_bytes(w[24..28].try_into().unwrap()), SR as u32);
        assert_eq!(i16::from_le_bytes([w[46], w[47]]), 32767);
        assert_eq!(i16::from_le_bytes([w[48], w[49]]), -32767);
    }

    #[test]
    fn ack_clip_length_from_header() {
        let dir = std::env::temp_dir().join(format!("iris-listen-ack-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        std::fs::write(dir.join("one.wav"), wav_bytes(&vec![0.0; SR as usize])).unwrap();
        std::fs::write(dir.join("ignored.txt"), b"x").unwrap();
        let (file, secs) = pick_ack(dir.to_str().unwrap()).unwrap();
        std::fs::remove_dir_all(&dir).unwrap();
        assert!(file.ends_with("one.wav"));
        assert!((secs - 1.0).abs() < 0.001);
        assert!(pick_ack("/nonexistent/iris-listen/none.wav").is_none());
    }
}

#[cfg(test)]
mod heard_tests {
    use super::{heard_command, MEDIA_WORDS};

    const WORDS: usize = 6;
    const SECS: f64 = 4.0;

    fn heard(text: &str, audio_s: f64) -> bool {
        heard_command(text, audio_s, WORDS, SECS)
    }

    #[test]
    fn short_media_commands_are_heard() {
        for t in [
            "Stop the song.",
            "Next song please",
            "volume down",
            "Pause the music.",
            "Turn the volume up a bit",
            "Louder.",
            "Play it on Spotify",
            "skip this track",
            "Pause the player.",
            "Resume playback",
            "stop the player",
        ] {
            assert!(heard(t, 1.8), "{t:?} should be heard");
        }
    }

    #[test]
    fn no_media_word_is_not_heard() {
        assert!(!heard("Stop.", 0.9));
        assert!(!heard("Turn off the lights", 1.5));
        // whole words only
        assert!(!heard("a musical about songbirds", 1.5));
        assert!(!heard("a playful playlists or two", 1.5));
        assert!(!heard("a play of a list", 1.5));
    }

    #[test]
    fn a_playlist_request_is_heard_with_room_for_the_name() {
        // the three transcripts of one request, as the speech model wrote them
        assert!(heard("Leave from the play list chr c.", 3.5));
        assert!(heard("Please songs from the playlist richer si war", 3.3));
        assert!(heard("They from the playlist Rachasi", 3.0));
        assert!(heard("play from the playlist ABC", 2.5));
        // the extra words are for a playlist only, and only so many
        assert!(!heard(
            "she said a lot about the song and the film again",
            3.0
        ));
        // ten words (six and the four more) is the most
        assert!(heard(
            "play from the playlist one two three four five six",
            3.0
        ));
        assert!(!heard(
            "play from the playlist one two three four five six seven",
            3.0
        ));
        assert!(!heard("Please songs from the playlist richer si war", 4.5));
    }

    #[test]
    fn play_list_counts_as_a_media_word_after_the_words_the_relay_joins_it_after() {
        // the relay joins "play list" into "playlist" after the, my, a, from, this and that
        for before in ["the", "my", "a", "from", "this", "that"] {
            let said = format!("{before} play list abc");
            assert!(heard(&said, 2.0), "{said:?} should be heard");
        }
        assert!(heard("from play list abc", 2.0));
        assert!(heard("Play from play list a b c d e f", 3.0));
        // after any other word, or alone, it is two ordinary words
        assert!(!heard("play list abc", 2.0));
        assert!(!heard("of play list abc", 2.0));
        assert!(!heard("they play list", 2.0));
    }

    #[test]
    fn long_sentences_are_not_heard() {
        let tv = "She was supposed to talk about the music festival we went to";
        assert!(!heard(tv, 3.0));
    }

    #[test]
    fn long_audio_is_not_heard() {
        assert!(!heard("Stop the song.", 5.0));
        assert!(!heard("Stop the song.", f64::NAN));
    }

    #[test]
    fn empty_is_not_heard() {
        assert!(!heard("", 1.0));
        assert!(!heard("  ... ", 1.0));
    }

    #[test]
    fn limits_are_inclusive_and_configurable() {
        // exactly six words and exactly 4.0 s
        assert!(heard("turn the music down a bit", 4.0));
        assert!(!heard("turn the music down a little bit", 4.0));
        assert!(!heard("turn the music down a bit", 4.1));
        assert!(!heard_command("stop the song", 1.0, 2, SECS));
        assert!(heard_command("stop the song", 1.0, 3, SECS));
        assert!(!heard_command("stop the song", 1.0, 0, SECS));
    }

    #[test]
    fn the_media_word_list_is_the_contract() {
        assert_eq!(
            MEDIA_WORDS,
            [
                "song", "songs", "music", "track", "spotify", "player", "playback", "volume",
                "louder", "quieter", "softer", "playlist"
            ]
        );
    }
}

#[cfg(test)]
mod window_tests {
    /// The session waits for exactly the captures that can still join it: whatever the window,
    /// the open session and the words are, speech without a wake phrase that is routed into the
    /// session is speech [`super::can_join_session`] allows, and it says no only when none is.
    #[test]
    fn can_join_session_agrees_with_the_router() {
        use super::{can_join_session, route_utterance, OpenSession, Route, RouteLimits, Window};
        let limits = RouteLimits {
            heard_max_words: 6,
            heard_max_s: 4.0,
            session_max_s: 30.0,
        };
        let (mut follow, mut armed) = (Window::closed(), Window::closed());
        follow.wake(10.0, 8.0);
        armed.arm(10.0, 8.0);
        let open = |woke, opened_in_follow, audio_s| {
            Some(OpenSession {
                woke,
                opened_in_follow,
                audio_s,
            })
        };
        let sessions = [
            None,
            open(true, false, 5.0),
            open(true, false, 30.0),
            open(false, true, 29.9),
            open(false, true, 41.0),
            open(false, false, 5.0),
        ];
        let (mut joined, mut refused) = (0, 0);
        for window in [Window::closed(), follow, armed] {
            for session in sessions {
                for began in [9.0, 18.0, 18.1, 60.0] {
                    let can = can_join_session(began, &window, session, limits.session_max_s);
                    let text = "and the ones in the kitchen as well please";
                    let route = route_utterance(text, 3.0, began, &window, session, &limits);
                    assert_eq!(
                        route == Route::FollowUp,
                        can,
                        "{began} {window:?} {session:?}"
                    );
                    for text in ["", "pause the music"] {
                        let route = route_utterance(text, 3.0, began, &window, session, &limits);
                        assert!(can || route != Route::FollowUp, "{text:?} {session:?}");
                    }
                    joined += usize::from(can);
                    refused += usize::from(!can);
                }
            }
        }
        assert!(joined > 10 && refused > 10, "{joined} {refused}");
    }

    use super::{joins_open_session, route_utterance, OpenSession, Route, RouteLimits, Window};

    const LIMITS: RouteLimits = RouteLimits {
        heard_max_words: 6,
        heard_max_s: 4.0,
        session_max_s: 30.0,
    };

    fn route(text: &str, started_at: f64, w: &Window) -> Route {
        route_in(text, started_at, w, None)
    }

    fn route_in(text: &str, started_at: f64, w: &Window, open: Option<OpenSession>) -> Route {
        route_utterance(text, 2.0, started_at, w, open, &LIMITS)
    }

    /// A session with a wake phrase in it that holds `audio_s` seconds so far.
    fn wake_session(audio_s: f64) -> Option<OpenSession> {
        Some(OpenSession {
            woke: true,
            opened_in_follow: false,
            audio_s,
        })
    }

    fn follow_window(now: f64) -> Window {
        let mut w = Window::closed();
        w.wake(now, 8.0);
        w
    }

    fn armed_window(now: f64) -> Window {
        let mut w = Window::closed();
        w.arm(now, 15.0);
        w
    }

    #[test]
    fn a_correction_after_yes_joins_the_open_session_even_after_the_window() {
        let w = follow_window(0.0);
        assert!(!w.covers(9.0));
        assert_eq!(
            route_in("No wait, don't restart it.", 9.0, &w, wake_session(1.0)),
            Route::FollowUp
        );
    }

    #[test]
    fn the_second_half_of_a_split_request_is_dropped_once_the_follow_window_ended() {
        // "Pause the music." went out after DISPATCH_FINAL_S, so no session is open when the
        // rest comes. Inside FOLLOW_S it is a follow-up; after it, the utterance is ignored.
        let w = follow_window(0.0);
        assert_eq!(
            route_in("and also the lamp", 5.0, &w, None),
            Route::FollowUp
        );
        assert!(!w.covers(9.0));
        assert_eq!(route_in("and also the lamp", 9.0, &w, None), Route::Ignored);
    }

    #[test]
    fn nothing_is_a_follow_up_before_a_wake_or_an_arm() {
        let w = Window::closed();
        // the old start value of 0.0 made the first seconds a follow window
        assert!(!w.covers(0.0));
        assert!(!w.covers(0.5));
        assert!(!w.covers(-1.0));
        assert_eq!(route("and then she left", 0.5, &w), Route::Ignored);
        assert_eq!(w.end(), f64::NEG_INFINITY);
    }

    #[test]
    fn a_wake_opens_a_follow_window() {
        let w = follow_window(10.0);
        assert_eq!(w.end(), 18.0);
        assert!(!w.armed());
        assert_eq!(route("and the fan too", 12.0, &w), Route::FollowUp);
        assert_eq!(route("and the fan too", 18.0, &w), Route::FollowUp);
        assert_eq!(route("and the fan too", 18.1, &w), Route::Ignored);
    }

    #[test]
    fn a_friday_wake_routes_like_an_iris_wake() {
        let w = Window::closed();
        assert_eq!(
            route("Friday, pause the music.", 12.0, &w),
            Route::WakeCommand("pause the music.".into())
        );
        assert_eq!(route("Hey Friday", 12.0, &w), Route::BareWake);
        // mid-sentence it is ordinary speech: ignored, or heard when it is a media command
        assert_eq!(
            route("See you Friday, the report is due then.", 12.0, &w),
            Route::Ignored
        );
        assert_eq!(route("Friday is the deadline.", 12.0, &w), Route::Ignored);
        assert_eq!(route("Pause the music on Friday", 12.0, &w), Route::Heard);
    }

    #[test]
    fn inside_a_wake_window_a_media_command_stays_a_follow_up() {
        let w = follow_window(10.0);
        assert_eq!(route("stop the song", 12.0, &w), Route::FollowUp);
    }

    #[test]
    fn outside_any_window_a_media_command_is_heard() {
        let w = Window::closed();
        assert_eq!(route("stop the song", 12.0, &w), Route::Heard);
        // a window that has run out is no window
        assert_eq!(
            route("stop the song", 19.0, &follow_window(10.0)),
            Route::Heard
        );
        assert_eq!(route("the weather is nice", 19.0, &w), Route::Ignored);
    }

    #[test]
    fn in_the_answer_window_a_media_command_is_heard_and_the_rest_is_a_follow_up() {
        let w = armed_window(10.0);
        assert!(w.armed());
        assert_eq!(route("stop the song", 12.0, &w), Route::Heard);
        assert_eq!(route("yes", 12.0, &w), Route::FollowUp);
        assert_eq!(
            route("she was supposed to talk about her own box", 12.0, &w),
            Route::FollowUp
        );
        assert_eq!(route("yes", 26.0, &w), Route::Ignored);
    }

    #[test]
    fn a_wake_wins_in_every_window() {
        for w in [Window::closed(), follow_window(10.0), armed_window(10.0)] {
            assert_eq!(
                route("Iris, stop the song", 12.0, &w),
                Route::WakeCommand("stop the song".into())
            );
            assert_eq!(route("Hey Iris", 12.0, &w), Route::BareWake);
        }
    }

    #[test]
    fn empty_text_is_never_a_follow_up() {
        assert_eq!(route("", 12.0, &follow_window(10.0)), Route::Ignored);
        assert_eq!(route("  ", 12.0, &armed_window(10.0)), Route::Ignored);
    }

    #[test]
    fn a_wake_after_an_arm_makes_it_a_follow_window() {
        let mut w = armed_window(10.0);
        w.after(&Route::BareWake, 12.0, 8.0);
        assert!(!w.armed());
        assert_eq!(w.end(), 20.0);
    }

    #[test]
    fn only_a_wake_opens_or_extends_the_window() {
        let base = follow_window(10.0);
        for r in [Route::FollowUp, Route::Heard, Route::Ignored] {
            let mut w = base;
            w.after(&r, 17.0, 8.0);
            assert_eq!(w, base, "{r:?} must leave the window alone");
        }
        for r in [Route::WakeCommand("x".into()), Route::BareWake] {
            let mut w = base;
            w.after(&r, 17.0, 8.0);
            assert_eq!(w.end(), 25.0, "{r:?} must extend the window");
        }
    }

    #[test]
    fn follow_ups_cannot_chain_the_window() {
        // wake ends at 3.0, window until 11.0; speech keeps coming every few seconds
        let mut w = follow_window(3.0);
        for started_at in [5.0, 8.0, 10.5] {
            let r = route("and then she said no", started_at, &w);
            assert_eq!(r, Route::FollowUp);
            w.after(&r, started_at + 2.0, 8.0);
        }
        // the old rule would have pushed the window to 20.5 by now
        assert_eq!(w.end(), 11.0);
        assert_eq!(route("and then she said no", 13.0, &w), Route::Ignored);
    }

    #[test]
    fn an_arm_with_no_window_open_makes_an_answer_window() {
        let mut w = Window::closed();
        w.arm(10.0, 15.0);
        assert!(w.armed());
        assert_eq!(w.end(), 25.0);
        // a follow window that has run out is no window either
        let mut w = follow_window(10.0);
        w.arm(19.0, 15.0);
        assert!(w.armed());
        assert_eq!(w.end(), 34.0);
        assert_eq!(route("yes", 20.0, &w), Route::FollowUp);
        // an answer window that is open is renewed
        let mut w = armed_window(10.0);
        w.arm(20.0, 15.0);
        assert!(w.armed());
        assert_eq!(w.end(), 35.0);
    }

    #[test]
    fn an_arm_never_turns_his_own_follow_window_into_an_answer_window() {
        // "Iris, what's on my calendar" ends at 10.0: follow window until 18.0. The relay
        // puts another run's question and touches .arm at 12.0; "and tomorrow?" follows.
        let mut w = follow_window(10.0);
        w.arm(12.0, 15.0);
        assert!(!w.armed(), "his follow window must stay a follow window");
        assert_eq!(w.end(), 27.0, "the window is lengthened to now + ARM_S");
        assert_eq!(route("and tomorrow", 13.0, &w), Route::FollowUp);
        // not armed: a lone media command in it is an ordinary follow-up, not heard
        assert_eq!(route("stop the song", 13.0, &w), Route::FollowUp);
    }

    #[test]
    fn an_arm_never_shortens_his_follow_window() {
        let mut w = follow_window(10.0);
        w.arm(11.0, 2.0);
        assert!(!w.armed());
        assert_eq!(w.end(), 18.0);
        // exactly at the end the window is still open
        let mut w = follow_window(10.0);
        w.arm(18.0, 15.0);
        assert!(!w.armed());
        assert_eq!(w.end(), 33.0);
    }

    #[test]
    fn a_spoken_reply_opens_a_follow_window() {
        // Iris finished answering at 10.0: "and tomorrow?" at 12.0 is a follow-up
        let mut w = Window::closed();
        w.follow(10.0, 8.0);
        assert!(!w.armed());
        assert_eq!(w.end(), 18.0);
        assert_eq!(route("and tomorrow", 12.0, &w), Route::FollowUp);
        // after it, nothing without a wake phrase
        assert_eq!(route("and tomorrow", 18.1, &w), Route::Ignored);
        // an answer window that has run out is no window: a follow window opens
        let mut w = armed_window(10.0);
        w.follow(30.0, 8.0);
        assert!(!w.armed());
        assert_eq!(w.end(), 38.0);
    }

    #[test]
    fn a_spoken_reply_only_lengthens_his_open_follow_window() {
        // "Iris, ..." ended at 10.0 (window until 18.0); a short local reply ends at 12.0
        let mut w = follow_window(10.0);
        w.follow(12.0, 8.0);
        assert!(!w.armed());
        assert_eq!(w.end(), 20.0);
        // never shortens it
        let mut w = follow_window(10.0);
        w.follow(11.0, 2.0);
        assert_eq!(w.end(), 18.0);
    }

    #[test]
    fn a_spoken_reply_never_touches_an_open_answer_window() {
        // the relay asked a yes/no question (.arm at 10.0, window until 25.0)
        let mut w = armed_window(10.0);
        w.follow(12.0, 8.0);
        assert!(w.armed(), "the answer window stays an answer window");
        assert_eq!(w.end(), 25.0, "and keeps its end");
    }

    #[test]
    fn a_wake_session_takes_the_next_phrase_after_the_window_ended() {
        // wake ended at 10.0, window until 18.0, a long request still open at 19.0
        let w = follow_window(10.0);
        assert_eq!(route("and that the budget sheet", 19.0, &w), Route::Ignored);
        assert_eq!(
            route_in("and that the budget sheet", 19.0, &w, wake_session(12.0)),
            Route::FollowUp
        );
        // no window at all (closed) is the same
        assert_eq!(
            route_in(
                "and that the budget sheet",
                19.0,
                &Window::closed(),
                wake_session(12.0)
            ),
            Route::FollowUp
        );
    }

    #[test]
    fn a_media_command_said_inside_a_wake_session_joins_it() {
        let w = follow_window(10.0);
        assert_eq!(route("stop the song", 19.0, &w), Route::Heard);
        assert_eq!(
            route_in("stop the song", 19.0, &w, wake_session(12.0)),
            Route::FollowUp
        );
        // also in an answer window: his own session still wins over `heard`
        let a = armed_window(10.0);
        assert_eq!(route("stop the song", 12.0, &a), Route::Heard);
        assert_eq!(
            route_in("stop the song", 12.0, &a, wake_session(12.0)),
            Route::FollowUp
        );
    }

    #[test]
    fn empty_text_does_not_join_a_session() {
        assert_eq!(
            route_in("", 19.0, &Window::closed(), wake_session(12.0)),
            Route::Ignored
        );
        assert_eq!(
            route_in("  ", 19.0, &Window::closed(), wake_session(12.0)),
            Route::Ignored
        );
    }

    #[test]
    fn a_session_opened_in_a_follow_window_joins_too() {
        let open = Some(OpenSession {
            woke: false,
            opened_in_follow: true,
            audio_s: 5.0,
        });
        assert!(joins_open_session(open, 30.0));
        assert_eq!(
            route_in("and the fan too", 30.0, &Window::closed(), open),
            Route::FollowUp
        );
    }

    #[test]
    fn an_answer_window_only_session_never_joins() {
        let armed_only = Some(OpenSession {
            woke: false,
            opened_in_follow: false,
            audio_s: 1.0,
        });
        assert!(!joins_open_session(armed_only, 30.0));
        // the window ended: background speech is ignored, a media command is heard
        let a = armed_window(10.0);
        assert_eq!(
            route_in("she left the box", 26.0, &a, armed_only),
            Route::Ignored
        );
        assert_eq!(
            route_in("stop the song", 26.0, &a, armed_only),
            Route::Heard
        );
        // inside the answer window it is the answer, as before
        assert_eq!(route_in("yes", 12.0, &a, armed_only), Route::FollowUp);
    }

    #[test]
    fn only_a_wake_or_follow_session_is_a_conversation() {
        let session = |woke, opened_in_follow| OpenSession {
            woke,
            opened_in_follow,
            audio_s: 1.0,
        };
        assert!(session(true, false).is_conversation());
        assert!(session(false, true).is_conversation());
        assert!(session(true, true).is_conversation());
        // opened by the answer window alone: it may be the TV, so it is never kept for training
        assert!(!session(false, false).is_conversation());
    }

    #[test]
    fn no_open_session_does_not_join() {
        assert!(!joins_open_session(None, 30.0));
    }

    #[test]
    fn a_session_past_the_audio_cap_does_not_join() {
        // below the cap it joins, at and past it the utterance is routed as if no session
        // were open: a TV with short gaps cannot hold the session open forever
        assert!(joins_open_session(wake_session(29.9), 30.0));
        assert!(!joins_open_session(wake_session(30.0), 30.0));
        assert!(!joins_open_session(wake_session(45.0), 30.0));
        let closed = Window::closed();
        assert_eq!(
            route_in("and then she said no", 60.0, &closed, wake_session(29.9)),
            Route::FollowUp
        );
        assert_eq!(
            route_in("and then she said no", 60.0, &closed, wake_session(30.0)),
            Route::Ignored
        );
        assert_eq!(
            route_in("stop the song", 60.0, &closed, wake_session(30.0)),
            Route::Heard
        );
        // a cap of 0 turns joining off
        assert!(!joins_open_session(wake_session(0.0), 0.0));
    }

    #[test]
    fn past_the_cap_the_window_still_decides() {
        // inside the follow window a follow-up is a follow-up whatever the session holds
        let w = follow_window(10.0);
        assert_eq!(
            route_in("and the fan too", 12.0, &w, wake_session(45.0)),
            Route::FollowUp
        );
        assert_eq!(
            route_in("and the fan too", 19.0, &w, wake_session(45.0)),
            Route::Ignored
        );
    }

    #[test]
    fn a_wake_wins_over_an_open_session() {
        assert_eq!(
            route_in(
                "Iris, stop the song",
                19.0,
                &Window::closed(),
                wake_session(5.0)
            ),
            Route::WakeCommand("stop the song".into())
        );
    }
}

#[cfg(test)]
mod kws_gate_tests {
    use super::{
        hit_in_window, route_utterance, route_utterance_kws, Decision, KwsGate, KwsHits, KwsMode,
        OpenSession, Route, RouteLimits, WakeRule, WakeStrength, Window, KWS_LEAD_S, KWS_TAIL_S,
    };

    const LIMITS: RouteLimits = RouteLimits {
        heard_max_words: 6,
        heard_max_s: 4.0,
        session_max_s: 30.0,
    };

    fn decide(
        text: &str,
        window: &Window,
        open: Option<OpenSession>,
        mode: KwsMode,
        hit: bool,
    ) -> Decision {
        let gate = KwsGate { mode, hit };
        route_utterance_kws(text, 2.0, 10.0, window, open, &LIMITS, gate)
    }

    fn plain(text: &str, mode: KwsMode, hit: bool) -> Decision {
        decide(text, &Window::closed(), None, mode, hit)
    }

    #[test]
    fn modes_parse_by_name() {
        assert_eq!(KwsMode::parse("off"), Some(KwsMode::Off));
        assert_eq!(KwsMode::parse("shadow"), Some(KwsMode::Shadow));
        assert_eq!(KwsMode::parse(" Enforce\n"), Some(KwsMode::Enforce));
        for bad in ["", "on", "enforced", "1", "true"] {
            assert_eq!(KwsMode::parse(bad), None, "{bad:?}");
        }
    }

    #[test]
    fn the_decision_names_the_rule_that_matched() {
        for (text, rule) in [
            ("It is, what time is it?", Some(WakeRule::SlowItIs)),
            ("Hey Iris", Some(WakeRule::LooseBare)),
            ("Iris, play some music.", Some(WakeRule::Phrase)),
            (
                "Alice, play some songs for a moment, will you?",
                Some(WakeRule::Phrase),
            ),
            ("Can you hear me, Iris?", Some(WakeRule::NameAnywhere)),
            ("Uh, Iris, play some music.", Some(WakeRule::NameAnywhere)),
            ("Friday, pause the music.", Some(WakeRule::Friday)),
            ("What time is it?", None),
            ("Okay, but Iris, what time is it?", None),
        ] {
            let d = plain(text, KwsMode::Shadow, false);
            assert_eq!(d.rule, rule, "{text:?}");
            assert_eq!(d.rule.is_some(), d.strength.is_some(), "{text:?}");
        }
    }

    #[test]
    fn every_mode_parses_back_from_its_name() {
        for m in [KwsMode::Off, KwsMode::Shadow, KwsMode::Enforce] {
            assert_eq!(KwsMode::parse(m.as_str()), Some(m));
        }
    }

    #[test]
    fn enforce_drops_a_weak_wake_without_a_hit() {
        let d = plain("Here it is.", KwsMode::Enforce, false);
        assert_eq!(d.route, Route::Ignored);
        assert_eq!(d.strength, Some(WakeStrength::Weak));
        assert!(d.dropped);
        let d = plain(
            "Alice, play some songs for a moment, will you?",
            KwsMode::Enforce,
            false,
        );
        assert_eq!((d.route, d.dropped), (Route::Ignored, true));
    }

    #[test]
    fn enforce_keeps_a_weak_wake_that_has_a_hit() {
        let d = plain("Here it is.", KwsMode::Enforce, true);
        assert_eq!(d.route, Route::BareWake);
        assert!(!d.dropped);
        let d = plain("Alice, what time is it?", KwsMode::Enforce, true);
        assert_eq!(d.route, Route::WakeCommand("what time is it?".into()));
    }

    #[test]
    fn enforce_never_drops_a_name_wake() {
        for t in [
            "Iris.",
            "Hey Iris",
            "Can you hear me, Iris?",
            "Friday, pause the music.",
        ] {
            let with = plain(t, KwsMode::Enforce, true);
            let without = plain(t, KwsMode::Enforce, false);
            assert_eq!(with, without, "{t:?}: a hit must not matter for a name");
            assert!(!without.dropped, "{t:?}");
            assert_eq!(without.strength, Some(WakeStrength::Name), "{t:?}");
            assert!(
                matches!(without.route, Route::BareWake | Route::WakeCommand(_)),
                "{t:?}"
            );
        }
    }

    /// `text` routed with the gate in `mode` is routed exactly as without a gate.
    fn assert_unchanged(text: &str, mode: KwsMode, hit: bool) {
        let old = route_utterance(text, 2.0, 10.0, &Window::closed(), None, &LIMITS);
        let d = plain(text, mode, hit);
        assert_eq!(d.route, old, "{text:?} {mode:?} hit={hit}");
        assert!(!d.dropped, "{text:?} {mode:?} hit={hit}");
    }

    #[test]
    fn off_and_shadow_change_nothing() {
        let settings = [
            (KwsMode::Off, false),
            (KwsMode::Off, true),
            (KwsMode::Shadow, false),
            (KwsMode::Shadow, true),
        ];
        for t in [
            "Here it is.",
            "Alice, what time is it?",
            "It is.",
            "Iris.",
            "What time is it?",
        ] {
            for (mode, hit) in settings {
                assert_unchanged(t, mode, hit);
            }
        }
    }

    #[test]
    fn a_dropped_weak_wake_is_routed_as_if_it_had_no_wake_phrase() {
        // a short media command is heard
        let d = plain("Alice, stop the music.", KwsMode::Enforce, false);
        assert_eq!((d.route, d.dropped), (Route::Heard, true));
        // inside a follow window it is a follow-up and does not extend the window
        let mut w = Window::closed();
        w.wake(5.0, 8.0);
        let d = decide("Here it is.", &w, None, KwsMode::Enforce, false);
        assert_eq!((d.route.clone(), d.dropped), (Route::FollowUp, true));
        let mut after = w;
        after.after(&d.route, 10.0, 8.0);
        assert_eq!(after, w);
        // the next phrase of his own open wake session joins it
        let open = Some(OpenSession {
            woke: true,
            opened_in_follow: false,
            audio_s: 3.0,
        });
        let d = decide("Eris", &Window::closed(), open, KwsMode::Enforce, false);
        assert_eq!((d.route, d.dropped), (Route::FollowUp, true));
    }

    #[test]
    fn speech_without_a_wake_phrase_is_untouched_by_the_gate() {
        for mode in [KwsMode::Off, KwsMode::Shadow, KwsMode::Enforce] {
            let d = plain("and then she left", mode, true);
            assert_eq!(
                (d.route, d.strength, d.dropped),
                (Route::Ignored, None, false)
            );
        }
    }

    #[test]
    fn only_enforce_without_a_hit_blocks_a_weak_wake() {
        for (mode, hit, passes) in [
            (KwsMode::Off, false, true),
            (KwsMode::Off, true, true),
            (KwsMode::Shadow, false, true),
            (KwsMode::Shadow, true, true),
            (KwsMode::Enforce, false, false),
            (KwsMode::Enforce, true, true),
        ] {
            let gate = KwsGate { mode, hit };
            assert_eq!(
                gate.lets_through(WakeStrength::Weak),
                passes,
                "{mode:?} hit={hit}"
            );
            assert!(gate.lets_through(WakeStrength::Name), "{mode:?} hit={hit}");
        }
    }

    #[test]
    fn the_window_runs_from_a_short_lead_before_the_audio_to_the_tail_after_it() {
        assert_eq!(
            KWS_TAIL_S, 0.8,
            "the longest hit delay measured on the recorded calls"
        );
        let (start, end) = (100.0, 103.0);
        let lo = start - KWS_LEAD_S;
        let hi = end + KWS_TAIL_S;
        assert!(hit_in_window(&[lo], start, end), "the lower bound counts");
        assert!(hit_in_window(&[hi], start, end), "the upper bound counts");
        assert!(hit_in_window(&[start], start, end));
        assert!(hit_in_window(&[end], start, end));
        assert!(!hit_in_window(&[lo - 0.01], start, end), "before the lead");
        assert!(!hit_in_window(&[hi + 0.01], start, end), "after the tail");
        assert!(!hit_in_window(&[], start, end));
        assert!(
            hit_in_window(&[1.0, 101.5, 500.0], start, end),
            "one hit among others"
        );
        assert!(!hit_in_window(&[1.0, 500.0], start, end));
    }

    #[test]
    fn a_late_hit_for_a_word_at_the_end_counts_for_that_utterance() {
        // the capture closed at 103.0 and the spotter fired 0.6 s after: 103.6
        assert!(hit_in_window(&[103.6], 100.0, 103.0));
    }

    #[test]
    fn a_hit_is_claimed_by_one_utterance_only() {
        let mut h = KwsHits::default();
        h.record(5.0);
        assert!(h.take(4.0, 6.0));
        assert!(!h.take(4.0, 6.0), "already used");
    }

    #[test]
    fn a_hit_before_the_window_is_discarded_and_one_after_it_is_kept() {
        let mut h = KwsHits::default();
        h.record(1.0);
        h.record(50.0);
        assert!(!h.take(10.0, 12.0));
        assert_eq!(h.times, vec![50.0]);
        assert!(h.take(49.0, 51.0));
        assert!(h.times.is_empty());
    }

    #[test]
    fn the_oldest_hits_go_first_when_too_many_pile_up() {
        let mut h = KwsHits::default();
        for i in 0..100 {
            h.record(f64::from(i));
        }
        assert_eq!(h.times.len(), 32);
        assert_eq!(h.times.first(), Some(&68.0));
        assert_eq!(h.times.last(), Some(&99.0));
    }
}

#[cfg(test)]
mod hotwords_tests {
    use super::{
        hotwords_score, plan_hotwords, Hotwords, HOTWORDS_PATHS, HOTWORDS_SCORE, KWS_STEM,
    };

    #[test]
    fn the_score_defaults_to_the_evaluated_one_and_is_never_zero() {
        assert_eq!(HOTWORDS_SCORE, 2.5);
        assert_eq!(HOTWORDS_PATHS, 1);
        assert_eq!(hotwords_score(None), Ok(2.5));
        assert_eq!(hotwords_score(Some("3")), Ok(3.0));
        assert_eq!(hotwords_score(Some(" 1.5 ")), Ok(1.5));
        for bad in ["", "0", "0.0", "-1", "abc", "nan", "inf"] {
            assert!(hotwords_score(Some(bad)).is_err(), "{bad:?}");
        }
    }

    #[test]
    fn hotwords_are_on_only_with_both_files_present() {
        let both = |_: &str| true;
        assert_eq!(
            plan_hotwords(Some("/d/hw.txt"), Some("/d/bpe.vocab"), 2.5, both),
            Hotwords::On {
                file: "/d/hw.txt".into(),
                vocab: "/d/bpe.vocab".into(),
                score: 2.5
            }
        );
        let only_vocab = |p: &str| p.ends_with(".vocab");
        let only_file = |p: &str| p.ends_with(".txt");
        for plan in [
            plan_hotwords(None, Some("/d/bpe.vocab"), 2.5, both),
            plan_hotwords(Some("/d/hw.txt"), None, 2.5, both),
            plan_hotwords(None, None, 2.5, both),
            plan_hotwords(Some("/d/hw.txt"), Some("/d/bpe.vocab"), 2.5, only_vocab),
            plan_hotwords(Some("/d/hw.txt"), Some("/d/bpe.vocab"), 2.5, only_file),
        ] {
            assert!(matches!(plan, Hotwords::Off(_)), "{plan:?}");
        }
    }

    #[test]
    fn the_log_line_says_which_decoding_runs_and_why() {
        let on = plan_hotwords(Some("/d/hw.txt"), Some("/d/bpe.vocab"), 2.5, |_| true).log_line();
        assert!(on.starts_with("HOTWORDS on "), "{on}");
        assert!(
            on.contains("score=2.5") && on.contains("max_active_paths=1"),
            "{on}"
        );
        let off = plan_hotwords(Some("/d/hw.txt"), Some("/d/bpe.vocab"), 2.5, |_| false).log_line();
        assert_eq!(
            off,
            "HOTWORDS off (HOTWORDS_FILE /d/hw.txt is missing), greedy decoding"
        );
        let unset = plan_hotwords(None, None, 2.5, |_| true).log_line();
        assert!(
            unset.starts_with("HOTWORDS off (") && unset.ends_with("greedy decoding"),
            "{unset}"
        );
    }

    #[test]
    fn the_default_spotter_files_are_the_chunk_8_fp32_set() {
        assert_eq!(KWS_STEM, "epoch-13-avg-2-chunk-8-left-64");
    }
}

#[cfg(test)]
mod floor_tests {
    use super::{
        NoiseFloor, CHUNK_S, FLOOR_MAX_DB, FLOOR_MIN_DB, FLOOR_RISE_DB_PER_S, FLOOR_START_DB,
        FLOOR_TRIGGER_DB,
    };

    /// `secs` of audio at a steady level, one update per 100 ms chunk.
    fn feed(f: &mut NoiseFloor, rdb: f32, secs: f64) {
        for _ in 0..(secs / CHUNK_S).round() as usize {
            f.update(rdb);
        }
    }

    #[test]
    fn it_starts_at_minus_60() {
        assert_eq!(NoiseFloor::new().db(), -60.0);
        assert_eq!(FLOOR_START_DB, -60.0);
        assert_eq!(NoiseFloor::default(), NoiseFloor::new());
    }

    #[test]
    fn digital_silence_never_takes_the_floor_below_the_minimum() {
        let mut f = NoiseFloor::new();
        for i in 0..600 {
            f.update(-120.0);
            assert!(f.db() >= FLOOR_MIN_DB, "chunk {i}: floor {}", f.db());
        }
        assert_eq!(f.db(), FLOOR_MIN_DB);
        // the trigger is then -60 dBFS: a faint sound is no capture, speech still is
        assert!(!f.triggers(-85.0));
        assert!(!f.triggers(-62.0));
        assert!(f.triggers(-30.0));
    }

    #[test]
    fn a_room_above_the_minimum_after_silence_does_not_start_a_capture_on_every_chunk() {
        let mut f = NoiseFloor::new();
        feed(&mut f, -120.0, 60.0);
        // the EMEET after the unmute: processed room noise at -85 dBFS
        let mut triggered = 0;
        for _ in 0..600 {
            if f.triggers(-85.0) {
                triggered += 1;
            }
            f.update(-85.0);
        }
        assert_eq!(triggered, 0, "floor {}", f.db());
        assert!(f.db() >= FLOOR_MIN_DB);
    }

    #[test]
    fn a_level_that_moved_up_for_good_becomes_the_floor_within_a_minute() {
        let mut f = NoiseFloor::new();
        feed(&mut f, -120.0, 60.0);
        // new gain: the room now reads -55 dBFS, which starts a capture at the minimum
        assert!(f.triggers(-55.0));
        for i in 0..600 {
            f.update(-55.0);
            assert!(
                f.db() <= -55.0 - 6.0 + 1e-3,
                "chunk {i}: floor {} is past the level - 6",
                f.db()
            );
        }
        assert!(f.db() >= -55.0 - 6.0 - 0.1, "floor {}", f.db());
        assert!(!f.triggers(-55.0), "floor {}", f.db());
        // speech 25 dB above the room still starts a capture
        assert!(f.triggers(-30.0));
    }

    #[test]
    fn a_two_second_burst_moves_the_floor_by_about_one_db() {
        let mut f = NoiseFloor::new();
        feed(&mut f, -85.0, 60.0);
        let before = f.db();
        feed(&mut f, -30.0, 2.0);
        let rise = f.db() - before;
        assert!(rise > 0.9, "rise {rise}");
        assert!(rise < 1.5, "rise {rise}");
        assert_eq!(FLOOR_RISE_DB_PER_S, 0.5);
    }

    #[test]
    fn a_quieter_room_lowers_the_floor_at_the_old_rate() {
        let mut f = NoiseFloor::new();
        feed(&mut f, -70.0, 20.0);
        let settled = f.db();
        assert!(settled < -69.9 && settled > -70.1, "floor {settled}");
        feed(&mut f, -74.0, 2.0);
        // 0.95 per chunk toward the new level: 20 chunks take 64 % of the 4 dB gap
        let want = -74.0 + (settled + 74.0) * 0.95f32.powi(20);
        assert!((f.db() - want).abs() < 0.01, "floor {} want {want}", f.db());
        assert!(f.db() < settled - 2.0, "floor {}", f.db());
        // and a room below the minimum rests on the minimum
        feed(&mut f, -95.0, 60.0);
        assert_eq!(f.db(), FLOOR_MIN_DB);
    }

    #[test]
    fn the_floor_never_rises_above_the_maximum_so_desk_speech_always_triggers() {
        assert_eq!(FLOOR_MAX_DB, -50.0);
        // loud background (music at -20 dBFS) for ten minutes: the drift stops at the maximum
        let mut f = NoiseFloor::new();
        for i in 0..6000 {
            f.update(-20.0);
            assert!(f.db() <= FLOOR_MAX_DB, "chunk {i}: floor {}", f.db());
        }
        assert_eq!(f.db(), FLOOR_MAX_DB);
        assert_eq!(f.db() + FLOOR_TRIGGER_DB, -35.0);
        // speech at the desk, -23 to -32 dBFS, still starts a capture
        for speech in [-23.0, -28.0, -32.0] {
            assert!(f.triggers(speech), "{speech}");
        }
        // a level just under floor + 6 follows the floor up as noise, but not past the maximum
        for _ in 0..200 {
            f.update(FLOOR_MAX_DB + 5.9);
            assert!(f.db() <= FLOOR_MAX_DB, "floor {}", f.db());
        }
    }

    #[test]
    fn only_chunks_without_speech_feed_the_floor_inside_a_capture() {
        let mut f = NoiseFloor::new();
        for _ in 0..200 {
            f.update_in_capture(true, -25.0);
            f.update_in_capture(true, -120.0);
        }
        assert_eq!(
            f.db(),
            FLOOR_START_DB,
            "speech chunks leave the floor alone"
        );
        f.update_in_capture(false, -70.0);
        assert!(f.db() < FLOOR_START_DB, "floor {}", f.db());
        let mut g = NoiseFloor::new();
        g.update(-70.0);
        assert_eq!(f, g, "a chunk without speech counts as in update()");
    }

    #[test]
    fn a_capture_storm_at_minus_50_stops_within_a_minute_of_audio() {
        // the muted-source failure: floor at the minimum, the room now at -50 dBFS, every
        // chunk starts a capture of 7 chunks that the VAD finds no speech in
        let mut f = NoiseFloor::new();
        feed(&mut f, -120.0, 60.0);
        let rdb = -50.0;
        let (mut left, mut starts, mut last_start) = (0, 0, 0);
        for chunk in 0..600 {
            if left > 0 {
                f.update_in_capture(false, rdb);
                left -= 1;
                continue;
            }
            f.update(rdb);
            if f.triggers(rdb) {
                starts += 1;
                last_start = chunk;
                left = 6;
            }
        }
        assert!(starts > 5, "the storm did start: {starts} captures");
        assert!(
            last_start < 300,
            "the last capture started at {:.0} s, floor {}",
            last_start as f64 * CHUNK_S,
            f.db()
        );
        assert!(!f.triggers(rdb), "floor {}", f.db());
        // 25 dB from the minimum to -50 takes 50 s: a level up to -35 dBFS stops within a minute
        let mut g = NoiseFloor::new();
        feed(&mut g, -120.0, 60.0);
        feed(&mut g, -35.0, 60.0);
        assert!(!g.triggers(-35.0), "floor {}", g.db());
    }
}

#[cfg(test)]
mod silence_tests {
    use super::{SilenceEvent, SilenceWatch, CHUNK_S};

    /// Feed `n` chunks of one kind from audio time `t0`; return the events that were not
    /// `None` and the time after the last chunk.
    fn run(w: &mut SilenceWatch, all_zero: bool, n: usize, t0: f64) -> (Vec<SilenceEvent>, f64) {
        let mut events = Vec::new();
        let mut t = t0;
        for _ in 0..n {
            let e = w.feed(all_zero, t);
            if e != SilenceEvent::None {
                events.push(e);
            }
            t += CHUNK_S;
        }
        (events, t)
    }

    #[test]
    fn it_fires_once_when_the_run_reaches_the_threshold() {
        let mut w = SilenceWatch::new(10.0);
        assert_eq!(w.feed(true, 0.0), SilenceEvent::None);
        assert_eq!(w.feed(true, 9.9), SilenceEvent::None);
        assert_eq!(w.feed(true, 10.0), SilenceEvent::Silent { secs: 10.0 });
        // later silent chunks, minutes of them, report nothing more
        assert_eq!(w.feed(true, 10.1), SilenceEvent::None);
        assert_eq!(w.feed(true, 600.0), SilenceEvent::None);
        assert_eq!(w.feed(true, 7200.0), SilenceEvent::None);
    }

    #[test]
    fn chunks_with_sound_keep_a_short_run_from_reporting() {
        let mut w = SilenceWatch::new(10.0);
        let (e, t) = run(&mut w, true, 50, 0.0);
        assert!(e.is_empty());
        let (e, t) = run(&mut w, false, 1, t);
        assert!(e.is_empty(), "a run that never reported has no recovery");
        // the count starts again: 5 s more of zeros is still short
        let (e, _) = run(&mut w, true, 50, t);
        assert!(e.is_empty());
    }

    #[test]
    fn it_reports_the_recovery_once() {
        let mut w = SilenceWatch::new(10.0);
        assert_eq!(w.feed(true, 100.0), SilenceEvent::None);
        assert_eq!(w.feed(true, 110.0), SilenceEvent::Silent { secs: 10.0 });
        assert_eq!(w.feed(true, 150.0), SilenceEvent::None);
        assert_eq!(w.feed(false, 160.0), SilenceEvent::Recovered { secs: 60.0 });
        assert_eq!(w.feed(false, 160.1), SilenceEvent::None);
        assert_eq!(w.feed(false, 170.0), SilenceEvent::None);
    }

    #[test]
    fn it_re_arms_so_a_second_episode_fires_again() {
        let mut w = SilenceWatch::new(5.0);
        let (e, t) = run(&mut w, true, 100, 0.0);
        assert_eq!(e.len(), 1);
        assert!(matches!(e[0], SilenceEvent::Silent { .. }));
        let (e, t) = run(&mut w, false, 20, t);
        assert_eq!(e.len(), 1);
        assert!(matches!(e[0], SilenceEvent::Recovered { .. }));
        let (e, t) = run(&mut w, true, 100, t);
        assert_eq!(e.len(), 1, "{e:?}");
        // the second run is timed from its own first chunk, not from the first episode
        let SilenceEvent::Silent { secs } = e[0] else {
            panic!("{e:?}");
        };
        assert!((5.0..5.2).contains(&secs), "{secs}");
        let (e, _) = run(&mut w, false, 20, t);
        assert_eq!(e.len(), 1);
        assert!(matches!(e[0], SilenceEvent::Recovered { .. }));
    }

    #[test]
    fn a_threshold_of_zero_turns_it_off() {
        for threshold in [0.0, -1.0, f64::NAN] {
            let mut w = SilenceWatch::new(threshold);
            let (e, t) = run(&mut w, true, 1000, 0.0);
            assert!(e.is_empty(), "{threshold}: {e:?}");
            let (e, _) = run(&mut w, false, 10, t);
            assert!(e.is_empty(), "{threshold}: {e:?}");
        }
    }
}

#[cfg(test)]
mod mic_state_tests {
    use super::{write_mic_state, MicStateTracker, MicStateWriter, SilenceEvent};
    use iris_core::scratch::Scratch;
    use iris_spool::{read_mic_state, MicLevel, MicState, Unmute};

    const NONE: SilenceEvent = SilenceEvent::None;
    const SILENT: SilenceEvent = SilenceEvent::Silent { secs: 10.0 };
    const BACK: SilenceEvent = SilenceEvent::Recovered { secs: 60.0 };

    fn st(level: MicLevel, since: u64, unmute: Option<Unmute>) -> Option<MicState> {
        Some(MicState {
            level,
            since,
            unmute,
        })
    }

    #[test]
    fn the_state_changes_only_on_a_transition() {
        let mut t = MicStateTracker::new();
        // zeros before the threshold say nothing
        assert_eq!(t.on_chunk(NONE, true, 100), None);
        // the first sound after start: ok
        assert_eq!(t.on_chunk(NONE, false, 101), st(MicLevel::Ok, 101, None));
        // more sound: nothing, however many chunks
        for s in 102..200 {
            assert_eq!(t.on_chunk(NONE, false, s), None);
        }
        // silence reported 10 s after it began
        assert_eq!(
            t.on_chunk(SILENT, true, 300),
            st(MicLevel::Silent, 290, Some(Unmute::None))
        );
        for s in 301..400 {
            assert_eq!(t.on_chunk(NONE, true, s), None);
        }
        // sound again: ok from now, once
        assert_eq!(t.on_chunk(BACK, false, 400), st(MicLevel::Ok, 400, None));
        assert_eq!(t.on_chunk(NONE, false, 401), None);
    }

    #[test]
    fn a_listener_that_starts_muted_writes_silent_then_ok() {
        let mut t = MicStateTracker::new();
        assert_eq!(t.on_chunk(NONE, true, 5), None);
        assert_eq!(
            t.on_chunk(SILENT, true, 15),
            st(MicLevel::Silent, 5, Some(Unmute::None))
        );
        // the recovery is the one ok: the sound chunk that carries it does not write twice
        assert_eq!(t.on_chunk(BACK, false, 50), st(MicLevel::Ok, 50, None));
        assert_eq!(t.on_chunk(NONE, false, 50), None);
    }

    #[test]
    fn a_restart_during_a_mute_keeps_the_original_since() {
        let prior = MicState {
            level: MicLevel::Silent,
            since: 50,
            unmute: Some(Unmute::None),
        };
        let mut t = MicStateTracker::resume(Some(prior));
        assert_eq!(t.on_chunk(NONE, true, 1000), None);
        assert_eq!(
            t.on_chunk(SILENT, true, 1010),
            st(MicLevel::Silent, 50, Some(Unmute::None))
        );
        // a second episode in the same run starts when it began
        assert_eq!(t.on_chunk(BACK, false, 1100), st(MicLevel::Ok, 1100, None));
        assert_eq!(
            t.on_chunk(SILENT, true, 1200),
            st(MicLevel::Silent, 1190, Some(Unmute::None))
        );
        // sound first after the restart: the old silence is not resumed
        let mut t = MicStateTracker::resume(Some(prior));
        assert_eq!(t.on_chunk(NONE, false, 2000), st(MicLevel::Ok, 2000, None));
        assert_eq!(
            t.on_chunk(SILENT, true, 2100),
            st(MicLevel::Silent, 2090, Some(Unmute::None))
        );
        // an ok file is not a silence to resume
        let ok = MicState {
            level: MicLevel::Ok,
            since: 1,
            unmute: None,
        };
        let mut t = MicStateTracker::resume(Some(ok));
        assert_eq!(
            t.on_chunk(SILENT, true, 3010),
            st(MicLevel::Silent, 3000, Some(Unmute::None))
        );
    }

    fn silent_at(since: u64) -> MicState {
        MicState {
            level: MicLevel::Silent,
            since,
            unmute: Some(Unmute::None),
        }
    }

    #[test]
    fn the_writer_records_the_unmute_outcome_only_while_silent() {
        let dir = Scratch::new("mic-unmute").unwrap();
        let path = dir.join(".mic-state").display().to_string();
        let p = std::path::Path::new(&path);
        let (w, handle) = MicStateWriter::start(path.clone()).unwrap();
        // the outcome of a command with no state sent yet creates nothing
        w.unmute(true);
        w.state(silent_at(90));
        w.unmute(true);
        w.unmute(false);
        // the microphone came back while the command ran: its ok is not overwritten, and the file
        // never goes back to silent
        let ok = MicState {
            level: MicLevel::Ok,
            since: 95,
            unmute: None,
        };
        w.state(ok);
        w.unmute(false);
        drop(w);
        handle.join().unwrap();
        assert_eq!(read_mic_state(p), Some(ok));
        assert_eq!(dir.names(), [".mic-state"], "no temp file is left");
        // the writer thread's own order of writes: silent, ran, failed
        let (w, handle) = MicStateWriter::start(path.clone()).unwrap();
        w.state(silent_at(7));
        w.unmute(true);
        drop(w);
        handle.join().unwrap();
        let got = read_mic_state(p).unwrap();
        assert_eq!((got.since, got.unmute), (7, Some(Unmute::Ran)));
    }

    #[test]
    fn the_audio_loop_does_not_wait_for_the_state_file() {
        // a destination that cannot be written is ignored, not a panic, and sending costs a
        // channel send however slow the disk is
        let dir = Scratch::new("mic-nowait").unwrap();
        let path = dir.join("no-such-dir/.mic-state").display().to_string();
        let (w, handle) = MicStateWriter::start(path).unwrap();
        let start = std::time::Instant::now();
        for i in 0..1000 {
            w.state(silent_at(i));
        }
        assert!(start.elapsed() < std::time::Duration::from_millis(50));
        drop(w);
        handle.join().unwrap();
        write_mic_state(&dir.join("x/y").display().to_string(), &silent_at(1));
        assert_eq!(dir.names(), Vec::<String>::new());
    }

    #[test]
    fn the_state_file_is_whole_and_leaves_no_temp_file() {
        let dir = Scratch::new("mic-state").unwrap();
        let path = dir.join(".mic-state").display().to_string();
        let p = std::path::Path::new(&path);
        assert_eq!(read_mic_state(p), None);
        write_mic_state(&path, &silent_at(1_700_000_000));
        assert_eq!(read_mic_state(p), Some(silent_at(1_700_000_000)));
        assert_eq!(dir.names(), [".mic-state"]);
    }
}

#[cfg(test)]
mod early_tests {
    use super::{
        early_decision, early_enabled, spool_body, EarlyAction, EarlyCfg, EarlyState, Origin,
        SpoolExtra, CHUNK_S,
    };
    use crate::{match_intent, relay_intent};

    fn cfg() -> EarlyCfg {
        EarlyCfg::new(true, EarlyCfg::POLL_S, EarlyCfg::CONFIRM_S, EarlyCfg::MAX_S)
    }

    fn decide(text: &str, quiet: usize, fresh: bool) -> EarlyAction {
        early_decision(&cfg(), 2.0, quiet, fresh, text)
    }

    fn closes_on(a: &EarlyAction) -> Option<&'static str> {
        match a {
            EarlyAction::Close(i) => Some(i.name),
            _ => None,
        }
    }

    #[test]
    fn a_complete_command_followed_by_the_confirming_silence_closes() {
        assert_eq!(closes_on(&decide("what time is it", 4, true)), Some("time"));
        assert_eq!(closes_on(&decide("what time is it", 5, true)), Some("time"));
        let timer = decide("set a timer for 5 minutes", 4, true);
        assert_eq!(closes_on(&timer), Some("timer_set"));
    }

    #[test]
    fn the_default_confirmation_is_four_tenths_of_a_second() {
        assert_eq!(EarlyCfg::CONFIRM_S, 0.4);
        assert_eq!(cfg().confirm_chunks(), 4);
    }

    #[test]
    fn a_complete_command_waits_for_the_silence() {
        for quiet in 0..4 {
            assert_eq!(decide("what time is it", quiet, true), EarlyAction::Keep);
        }
    }

    #[test]
    fn a_partial_older_than_the_last_speech_is_not_closed_on() {
        assert_eq!(decide("what time is it", 5, false), EarlyAction::Keep);
    }

    #[test]
    fn an_incomplete_command_keeps_going() {
        for text in [
            "pause the",
            "set a timer for 5",
            "set a timer for",
            "what is",
            "play",
            "remind me in 5 minutes to",
        ] {
            let kept = decide(text, 6, true);
            assert!(closes_on(&kept).is_none(), "{text:?}");
        }
        for text in ["set a timer for 5", "set a timer for", "what is", "play"] {
            assert_eq!(decide(text, 6, true), EarlyAction::Keep, "{text:?}");
        }
        assert_eq!(decide("", 6, true), EarlyAction::Keep);
    }

    #[test]
    fn a_command_with_a_loose_end_is_not_closed_on() {
        for text in [
            "set a timer for 5 minutes and",
            "pause the music and",
            "pause the music but",
        ] {
            assert!(closes_on(&decide(text, 6, true)).is_none(), "{text:?}");
        }
    }

    #[test]
    fn a_match_that_ends_in_a_free_slot_is_never_closed_on_and_stops_the_decoding() {
        for text in [
            "play bohemian",
            "play bohemian rhapsody",
            "play stand by me",
            "play some music by queen",
            "play yellow on spotify",
            "remind me in 10 minutes to call",
            "remind me in 10 minutes to call mom",
            "remind me to call mom in 10 minutes",
        ] {
            let a = decide(text, 9, true);
            assert!(closes_on(&a).is_none(), "{text:?}");
            let is_free = match_intent(text).is_some_and(|i| i.free);
            if is_free {
                assert_eq!(a, EarlyAction::Stop, "{text:?}");
            }
        }
    }

    #[test]
    fn a_command_that_starts_a_different_one_is_kept_open_not_closed_on() {
        // each is a finished command for the relay, and the start of the longer one beside it
        for (text, longer) in [
            ("play the song", "play the song alarm"),
            ("play music", "play music by queen"),
            ("play some music", "play some music by queen"),
            ("lamp music", "lamp music off"),
            ("rainbow mode", "rainbow mode off"),
            ("party mode", "party mode off"),
        ] {
            let short = match_intent(text).expect(text);
            let long = match_intent(longer).expect(longer);
            assert!(short.complete && long.complete, "{text:?}");
            assert_ne!(short.name, long.name, "{text:?} and {longer:?}");
            // the silence is confirmed, yet the capture stays open and the decoding goes on
            assert_eq!(decide(text, 9, true), EarlyAction::Keep, "{text:?}");
        }
        // a command that only grows into itself is closed on as before
        for text in [
            "pause the music",
            "set volume to 40",
            "lamp on",
            "lamp music off",
            "what time is it",
            "set a timer for 5 minutes",
        ] {
            assert!(closes_on(&decide(text, 9, true)).is_some(), "{text:?}");
        }
    }

    #[test]
    fn a_slipped_match_is_never_closed_on() {
        for text in [
            "pasue the music",
            "stop the time",
            "cause the music",
            "quit",
        ] {
            assert!(closes_on(&decide(text, 2, true)).is_none(), "{text:?}");
            assert!(closes_on(&decide(text, 9, true)).is_none(), "{text:?}");
        }
        // still alive while the silence is unconfirmed (a half-decoded word), final after it
        assert_eq!(decide("pasue the music", 1, true), EarlyAction::Keep);
        assert_eq!(decide("pasue the music", 9, true), EarlyAction::Stop);
    }

    #[test]
    fn a_lone_opener_is_never_closed_on_early() {
        for text in ["play", "stop", "cancel"] {
            assert!(match_intent(text).is_some_and(|i| i.complete), "{text:?}");
            assert_eq!(decide(text, 6, true), EarlyAction::Keep, "{text:?}");
        }
    }

    #[test]
    fn text_that_cannot_become_a_command_stops_the_decoding() {
        for text in [
            "what is the weather",
            "tell me a joke",
            "play my discover weekly",
        ] {
            assert_eq!(decide(text, 0, true), EarlyAction::Stop, "{text:?}");
            assert_eq!(decide(text, 4, true), EarlyAction::Stop, "{text:?}");
        }
    }

    #[test]
    fn early_off_never_closes_and_never_decodes() {
        let off = EarlyCfg::new(false, 0.3, 0.4, 8.0);
        for quiet in [0, 4, 9] {
            let a = early_decision(&off, 2.0, quiet, true, "what time is it");
            assert_eq!(a, EarlyAction::Stop);
        }
        let st = EarlyState::new(0.6);
        assert!(!st.poll_due(&off, 3.0, 0, true, true, true));
        assert!(!st.poll_due(&off, 3.0, 5, true, true, true));
    }

    #[test]
    fn the_cap_stops_the_polling() {
        let c = cfg();
        let at = |secs| early_decision(&c, secs, 4, true, "what time is it");
        assert_eq!(closes_on(&at(7.9)), Some("time"));
        assert_eq!(at(8.0), EarlyAction::Stop);
        assert_eq!(at(9.5), EarlyAction::Stop);
        let st = EarlyState::new(0.6);
        assert!(st.poll_due(&c, 7.9, 0, true, true, false));
        assert!(!st.poll_due(&c, 8.0, 0, true, true, false));
        assert!(
            !st.poll_due(&c, 8.0, 4, true, true, false),
            "no last decode at the cap either"
        );
    }

    #[test]
    fn the_settings_are_made_safe() {
        let c = EarlyCfg::new(true, 0.0, -1.0, f64::NAN);
        assert_eq!(
            (c.poll_s, c.confirm_s, c.max_s),
            (CHUNK_S, CHUNK_S, EarlyCfg::MAX_S)
        );
        assert_eq!(c.confirm_chunks(), 1);
        assert_eq!(cfg().confirm_chunks(), 4);
        let wide = EarlyCfg::new(true, 0.3, 0.55, 8.0);
        assert_eq!(wide.confirm_chunks(), 6);
    }

    #[test]
    fn early_is_on_unless_it_is_turned_off() {
        assert_eq!(early_enabled(None), Ok(true));
        for v in ["1", "on", "true", "YES", " 1 "] {
            assert_eq!(early_enabled(Some(v)), Ok(true), "{v:?}");
        }
        for v in ["0", "off", "false", "No", " 0\n"] {
            assert_eq!(early_enabled(Some(v)), Ok(false), "{v:?}");
        }
        assert!(early_enabled(Some("2")).is_err());
        assert!(early_enabled(Some("")).is_err());
    }

    #[test]
    fn a_switch_names_itself_in_its_error() {
        assert_eq!(super::switch_enabled("DUCK", None), Ok(true));
        assert_eq!(super::switch_enabled("DUCK", Some("Off")), Ok(false));
        let err = super::switch_enabled("DUCK", Some("maybe")).unwrap_err();
        assert!(err.starts_with("DUCK must be 0 or 1"), "{err}");
        assert!(early_enabled(Some("maybe"))
            .unwrap_err()
            .starts_with("EARLY must be 0 or 1"));
    }

    #[test]
    fn a_number_that_would_break_a_feature_stops_the_listener_naming_the_variable() {
        use super::{checked_num, non_negative, positive};
        // unset: the default; a good value: itself
        assert_eq!(positive(None, "DUCK_MAX_S", 90.0), Ok(90.0));
        assert_eq!(positive(Some(" 12.5 "), "DUCK_MAX_S", 90.0), Ok(12.5));
        assert_eq!(non_negative(Some("0"), "DUCK_HOLD_S", 1.0), Ok(0.0));
        for bad in ["0", "-1", "nan", "NaN", "inf", "-inf", "", "soon", "1e999"] {
            let err = positive(Some(bad), "DUCK_MAX_S", 90.0).unwrap_err();
            assert!(
                err.starts_with("DUCK_MAX_S must be a number above 0"),
                "{bad:?}: {err}"
            );
        }
        for bad in ["-0.5", "nan", "inf", "x"] {
            let err = non_negative(Some(bad), "DUCK_HOLD_S", 1.0).unwrap_err();
            assert!(
                err.starts_with("DUCK_HOLD_S must be a number of 0 or more"),
                "{bad:?}: {err}"
            );
        }
        // whole numbers: a float, a negative or a word is refused
        let level = |raw| {
            checked_num(
                "DUCK_LEVEL",
                raw,
                20u32,
                |v| *v <= 99,
                "a whole number from 0 to 99",
            )
        };
        assert_eq!(level(None), Ok(20));
        assert_eq!(level(Some("0")), Ok(0));
        assert_eq!(level(Some("99")), Ok(99));
        for bad in ["100", "-1", "20.5", "loud", ""] {
            let err = level(Some(bad)).unwrap_err();
            assert!(
                err.starts_with("DUCK_LEVEL must be a whole number from 0 to 99"),
                "{bad:?}: {err}"
            );
        }
        let keep = |raw| {
            checked_num(
                "MISS_KEEP",
                raw,
                200usize,
                |v| *v >= 1,
                "a whole number of 1 or more",
            )
        };
        assert_eq!(keep(Some("1")), Ok(1));
        assert!(keep(Some("0"))
            .unwrap_err()
            .starts_with("MISS_KEEP must be"));
    }

    /// A word of a scripted capture: said from `start` to `end` seconds.
    type Word = (&'static str, f64, f64);

    /// What a scripted run did: the capture length and command at the close, if it closed early,
    /// and the capture lengths at which a partial was decoded.
    struct Run {
        closed: Option<(f64, &'static str)>,
        decodes: Vec<f64>,
    }

    /// Run the early-close logic over a scripted capture, one 100 ms chunk at a time. A chunk
    /// holds speech when a word overlaps it; a partial decode returns the words finished by the
    /// time it covers. The capture ends on its own after the usual 0.6 s of silence, which
    /// ends the run with no early close. `kws_hit`: the spotter fired inside the capture.
    fn simulate(words: &[Word], cfg: &EarlyCfg, conversation: bool, kws_hit: bool) -> Run {
        let decode = |secs: f64| {
            let said: Vec<&str> = words
                .iter()
                .filter(|w| w.2 <= secs + 1e-9)
                .map(|w| w.0)
                .collect();
            said.join(" ")
        };
        let speech_at = |secs: f64| words.iter().any(|w| w.1 < secs - 1e-9 && w.2 > secs - 0.1);
        let mut state = EarlyState::new(0.6);
        let mut decodes = Vec::new();
        let mut quiet = 0;
        let mut spoke = false;
        for tenths in 7..=150_i64 {
            let secs = tenths as f64 * CHUNK_S;
            if speech_at(secs) {
                (quiet, spoke) = (0, true);
            } else {
                quiet += 1;
            }
            if spoke && quiet >= 6 {
                break;
            }
            if state.poll_due(cfg, secs, quiet, conversation, spoke, kws_hit) {
                state.record(secs, &decode(secs), conversation);
                decodes.push(secs);
            }
            if let EarlyAction::Close(i) = state.decide(cfg, secs, quiet) {
                return Run {
                    closed: Some((secs, i.name)),
                    decodes,
                };
            }
        }
        Run {
            closed: None,
            decodes,
        }
    }

    const TIME: [Word; 4] = [
        ("what", 0.8, 1.0),
        ("time", 1.1, 1.3),
        ("is", 1.4, 1.5),
        ("it", 1.6, 1.8),
    ];

    #[test]
    fn a_scripted_command_closes_confirm_seconds_after_the_last_word() {
        let run = simulate(&TIME, &cfg(), true, false);
        let (at, name) = run.closed.expect("the capture closes");
        assert_eq!(name, "time");
        assert!(
            (at - 2.2).abs() < 1e-6,
            "closed at {at}, speech ended at 1.8"
        );
        assert!(
            run.decodes.windows(2).all(|w| w[1] - w[0] >= 0.3 - 1e-6),
            "{:?}",
            run.decodes
        );
    }

    #[test]
    fn a_stale_partial_is_decoded_again_once_the_silence_has_come() {
        let slow = EarlyCfg::new(true, 1.0, 0.4, 8.0);
        let run = simulate(&TIME, &slow, true, false);
        let (at, _) = run.closed.expect("the capture closes");
        assert!((at - 2.2).abs() < 1e-6, "closed at {at}");
        assert_eq!(
            run.decodes.last().copied().map(|d| (d * 10.0).round()),
            Some(22.0),
            "{:?}",
            run.decodes
        );
    }

    #[test]
    fn a_longer_confirm_closes_later() {
        let wide = EarlyCfg::new(true, 0.3, 0.5, 8.0);
        let run = simulate(&TIME, &wide, true, false);
        let (at, _) = run.closed.expect("the capture closes");
        assert!((at - 2.3).abs() < 1e-6, "closed at {at}");
    }

    /// The pause (seconds) a speaker leaves, in a script, inside a request.
    const PAUSE: f64 = 0.3;

    #[test]
    fn speech_that_goes_on_after_a_pause_is_not_cut() {
        // "pause the music" is a whole command; this speaker goes on after a pause longer than
        // the old 0.2 s confirmation and shorter than the new one
        let words = [
            ("pause", 0.8, 1.0),
            ("the", 1.0, 1.1),
            ("music", 1.1, 1.4),
            ("and", 1.4 + PAUSE, 1.6 + PAUSE),
            ("check", 1.7 + PAUSE, 2.0 + PAUSE),
        ];
        let old = EarlyCfg::new(true, 0.3, 0.2, 8.0);
        let cut = simulate(&words, &old, true, false);
        assert_eq!(cut.closed.map(|c| c.1), Some("pause"), "0.2 s would cut");
        let run = simulate(&words, &cfg(), true, false);
        assert_eq!(run.closed, None);
    }

    /// `text` said at 0.3 s a word, with
    /// [`PAUSE`] before the word at index `pause_before`.
    fn paused(text: &'static str, pause_before: usize) -> Run {
        let words: Vec<Word> = text
            .split(' ')
            .enumerate()
            .map(|(i, w)| {
                let start = 0.8 + i as f64 * 0.3 + if i >= pause_before { PAUSE } else { 0.0 };
                (w, start, start + 0.3)
            })
            .collect();
        simulate(&words, &cfg(), true, false)
    }

    #[test]
    fn a_pause_inside_a_request_does_not_close_it_as_something_shorter() {
        let cases = [
            ("play the song yellow", 3),
            ("play bohemian rhapsody", 2),
            ("remind me in 10 minutes to call mom", 7),
            ("set a timer for an hour and a half", 6),
            ("set a timer for 5 minutes and then remind me", 6),
        ];
        for (text, before) in cases {
            let run = paused(text, before);
            assert_eq!(run.closed, None, "{text}: paused before word {before}");
        }
    }

    #[test]
    fn a_pause_as_long_as_the_confirmation_does_close_a_whole_command() {
        // the price of a short confirmation: the words so far are a command in their own right
        let words = [
            ("set", 0.8, 1.0),
            ("timer", 1.0, 1.2),
            ("for", 1.2, 1.3),
            ("an", 1.3, 1.4),
            ("hour", 1.4, 1.7),
        ];
        let run = simulate(&words, &cfg(), true, false);
        assert_eq!(run.closed.map(|c| c.1), Some("timer_set"));
    }

    #[test]
    fn a_free_slot_is_not_closed_on_whatever_the_pause() {
        // the pause here is longer than EARLY_CONFIRM_S (but the capture is still open)
        let long = 0.5;
        let named = [
            ("play", 0.8, 1.0),
            ("bohemian", 1.0, 1.5),
            ("rhapsody", 1.5 + long, 2.0 + long),
        ];
        let remind = [
            ("remind", 0.8, 1.0),
            ("me", 1.0, 1.1),
            ("to", 1.1, 1.2),
            ("call", 1.2, 1.5),
            ("mom", 1.5 + long, 1.8 + long),
        ];
        for words in [&named[..], &remind[..]] {
            let run = simulate(words, &cfg(), true, false);
            assert_eq!(run.closed, None, "{words:?}");
        }
    }

    #[test]
    fn decoding_stops_once_the_text_cannot_be_a_command() {
        let words = [
            ("what", 0.8, 1.0),
            ("is", 1.0, 1.2),
            ("the", 1.2, 1.4),
            ("weather", 1.4, 1.9),
            ("today", 2.0, 2.4),
            ("please", 2.5, 3.0),
        ];
        let run = simulate(&words, &cfg(), true, false);
        assert_eq!(run.closed, None);
        let last = run.decodes.last().copied().unwrap_or(0.0);
        assert!(
            last < 2.4,
            "kept decoding after the weather: {:?}",
            run.decodes
        );
    }

    #[test]
    fn a_long_free_slot_utterance_is_decoded_a_few_times_not_until_the_cap() {
        let said = [
            "play", "the", "very", "long", "ballad", "about", "a", "sailor", "who", "lost", "his",
            "ship", "at", "sea", "and", "found", "it",
        ];
        let words: Vec<Word> = said
            .iter()
            .enumerate()
            .map(|(i, w)| (*w, 0.8 + i as f64 * 0.3, 1.0 + i as f64 * 0.3))
            .collect();
        let run = simulate(&words, &cfg(), true, false);
        assert_eq!(run.closed, None);
        // a poll every 0.3 s up to 8 s would be about 25 decodes; this stops with the slot
        assert!(run.decodes.len() <= 6, "{:?}", run.decodes);
        assert!(run.decodes.iter().all(|d| *d < 2.5), "{:?}", run.decodes);
        let reminder: Vec<Word> = "remind me to water the plants every single evening of the week"
            .split(' ')
            .enumerate()
            .map(|(i, w)| (w, 0.8 + i as f64 * 0.3, 1.0 + i as f64 * 0.3))
            .collect();
        let run = simulate(&reminder, &cfg(), true, false);
        assert!(run.decodes.len() <= 6, "{:?}", run.decodes);
        assert!(run.decodes.iter().all(|d| *d < 2.5), "{:?}", run.decodes);
    }

    #[test]
    fn a_capture_at_the_cap_is_not_decoded() {
        let long: Vec<Word> = (0..30)
            .map(|i| ("what", 0.8 + i as f64 * 0.3, 1.0 + i as f64 * 0.3))
            .collect();
        let run = simulate(&long, &cfg(), true, false);
        assert!(!run.decodes.is_empty());
        assert!(run.decodes.iter().all(|d| *d < 8.0), "{:?}", run.decodes);
    }

    #[test]
    fn early_off_decodes_nothing() {
        let off = EarlyCfg::new(false, 0.3, 0.4, 8.0);
        let run = simulate(&TIME, &off, true, true);
        assert_eq!((run.closed, run.decodes.len()), (None, 0));
    }

    #[test]
    fn a_capture_outside_a_conversation_costs_no_decode_of_its_own() {
        // the TV: speech with no wake phrase and no spotter hit is not decoded at all
        let run = simulate(&TIME, &cfg(), false, false);
        assert_eq!(run.closed, None);
        assert!(run.decodes.is_empty(), "{:?}", run.decodes);
        let st = EarlyState::new(0.6);
        for secs in [1.2, 2.4, 5.0] {
            assert!(!st.poll_due(&cfg(), secs, 0, false, true, false));
        }
    }

    #[test]
    fn a_spotter_hit_outside_a_conversation_is_probed_once_for_a_wake_phrase() {
        let run = simulate(&TIME, &cfg(), false, true);
        assert_eq!(run.closed, None, "no wake phrase, no early close");
        assert_eq!(run.decodes.len(), 1, "{:?}", run.decodes);
        assert!(
            run.decodes[0] >= 1.2 && run.decodes[0] < 1.31,
            "{:?}",
            run.decodes
        );
    }

    #[test]
    fn a_wake_phrase_in_the_probe_makes_it_a_conversation() {
        let said = [
            ("iris", 0.7, 0.9),
            ("what", 1.0, 1.2),
            ("time", 1.3, 1.5),
            ("is", 1.5, 1.7),
            ("it", 1.8, 2.0),
        ];
        let run = simulate(&said, &cfg(), false, true);
        let (at, name) = run.closed.expect("the wake phrase opens the polling");
        assert_eq!(name, "time");
        assert!((at - 2.4).abs() < 1e-6, "closed at {at}");
        assert!(run.decodes.len() >= 2, "{:?}", run.decodes);
    }

    #[test]
    fn a_partial_decoded_for_barge_in_serves_the_early_close_too() {
        // no spotter hit, no conversation: the barge-in decode at 1.3 s is recorded all the same
        let mut st = EarlyState::new(0.6);
        st.record(1.3, "iris what time is it", false);
        assert!(st.poll_due(&cfg(), 1.7, 0, false, true, false));
        let mut tv = EarlyState::new(0.6);
        tv.record(1.3, "what time is it", false);
        assert!(!tv.poll_due(&cfg(), 1.7, 0, false, true, false));
    }

    #[test]
    fn a_partial_with_the_name_mid_sentence_is_not_a_wake() {
        let mut st = EarlyState::new(0.6);
        st.record(1.3, "did you ask iris about it", false);
        assert!(!st.poll_due(&cfg(), 1.7, 0, false, true, false));
        assert_eq!(st.decide(&cfg(), 1.7, 5), EarlyAction::Stop);
        let mut talk = EarlyState::new(0.6);
        talk.record(1.3, "tell iris to pause the music", false);
        assert_eq!(talk.decide(&cfg(), 1.7, 5), EarlyAction::Stop);
    }

    #[test]
    fn a_name_last_so_far_closes_on_the_words_before_it_after_the_silence() {
        let mut st = EarlyState::new(0.6);
        st.record(1.9, "pause the music iris", false);
        assert_eq!(st.decide(&cfg(), 1.9, 3), EarlyAction::Keep);
        let mut st = EarlyState::new(0.6);
        st.record(1.9, "pause the music iris", false);
        assert_eq!(closes_on(&st.decide(&cfg(), 2.3, 4)), Some("pause"));
    }

    #[test]
    fn a_name_last_so_far_that_becomes_mid_as_words_arrive_is_not_closed_on() {
        let mut st = EarlyState::new(0.6);
        st.record(1.9, "pause the music iris", false);
        assert_eq!(st.decide(&cfg(), 1.9, 3), EarlyAction::Keep);
        st.record(2.7, "pause the music iris and play jazz", false);
        for quiet in 0..8 {
            let action = st.decide(&cfg(), 2.7, quiet);
            assert_eq!(closes_on(&action), None, "quiet={quiet}: {action:?}");
        }
    }

    #[test]
    fn a_scripted_name_last_then_more_words_is_never_closed_early() {
        let said = [
            ("pause", 0.8, 1.0),
            ("the", 1.1, 1.2),
            ("music", 1.3, 1.6),
            ("iris", 1.7, 1.9),
            ("and", 2.2, 2.3),
            ("play", 2.4, 2.6),
            ("jazz", 2.7, 3.0),
        ];
        let run = simulate(&said, &cfg(), true, false);
        assert_eq!(run.closed, None, "{:?}", run.decodes);
        let stop = simulate(&said[..4], &cfg(), true, false);
        let (_, name) = stop
            .closed
            .expect("without the rest she closes on the first part");
        assert_eq!(name, "pause");
    }

    #[test]
    fn the_spool_json_carries_early_and_the_intent_after_the_timing() {
        let intent = relay_intent("set the volume to 40%", Origin::Wake).expect("an intent");
        let extra = SpoolExtra {
            early: true,
            intent: Some(&intent),
            ..SpoolExtra::default()
        };
        let body = spool_body(
            "volume 40",
            "1.wav",
            Origin::Wake,
            false,
            1000,
            2500,
            &extra,
        );
        let tail = r#","heard_ms":1000,"spooled_ms":2500,"early":true,"intent":{"name":"set_volume","args":{"n":"40"}}}"#;
        assert!(body.ends_with(&format!("{tail}\n")), "{body}");
        let extra = SpoolExtra {
            early: false,
            intent: Some(&intent),
            ..SpoolExtra::default()
        };
        let body = spool_body("volume 40", "1.wav", Origin::Wake, true, 1000, 2500, &extra);
        assert!(body.contains(r#""bare":true,"heard_ms":1000"#), "{body}");
        assert!(!body.contains("early"), "{body}");
        assert!(body.ends_with("}}}\n"), "{body}");
        let plain = spool_body(
            "hi",
            "1.wav",
            Origin::Wake,
            false,
            1,
            2,
            &SpoolExtra::default(),
        );
        assert!(
            !plain.contains("early") && !plain.contains("intent"),
            "{plain}"
        );
    }
}

#[cfg(test)]
mod call_mode_tests {
    use super::*;

    fn call_is_on(contents: Option<&str>, now_s: f64) -> bool {
        call_until(contents, now_s).is_some()
    }

    #[test]
    fn call_mode_is_on_only_for_a_finite_time_in_the_future() {
        assert!(call_is_on(Some("1000.5\n"), 999.0));
        assert!(call_is_on(Some(" 1000 "), 999.9));
        assert!(!call_is_on(Some("1000"), 1000.0), "the end itself is past");
        assert!(!call_is_on(Some("1000"), 1001.0), "past");
        for bad in [
            "",
            "\n",
            "soon",
            "12 13",
            "1000\n2000",
            "nan",
            "NaN",
            "inf",
            "-inf",
            "1e999",
        ] {
            assert!(!call_is_on(Some(bad), 10.0), "{bad:?}");
        }
        assert!(!call_is_on(None, 10.0), "no file");
        assert_eq!(call_until(Some("1500"), 10.0), Some(1500.0));
    }

    #[test]
    fn only_the_whole_call_end_command_passes_in_call_mode() {
        let wake = |c: &str| Route::WakeCommand(c.to_string());
        assert!(is_call_end("call's over") && is_call_end("Call mode off."));
        for t in [
            "call mom",
            "pause the music",
            "I'm on a call",
            "what time is it",
            "",
        ] {
            assert!(!is_call_end(t), "{t:?}");
        }
        assert!(call_passes(&wake("call's over"), ""));
        assert!(!call_passes(&wake("what time is it"), ""));
        assert!(!call_passes(&wake("I'm on a call"), ""));
        assert!(call_passes(&Route::FollowUp, "call's over"));
        assert!(!call_passes(&Route::FollowUp, "hello how are you"));
        assert!(call_passes(&Route::BareWake, "iris"));
        assert!(call_passes(&Route::Ignored, "whatever"));
        assert!(!call_passes(&Route::Heard, "stop the music"));
        assert!(!call_passes(&Route::Barge(crate::BargeKind::Stop), "stop"));
    }

    #[test]
    fn the_call_file_is_read_at_most_once_a_second_and_changes_are_reported() {
        let mut s = CallState::default();
        let reads = std::cell::Cell::new(0);
        let file = |c: &'static str| {
            let reads = &reads;
            move || {
                reads.set(reads.get() + 1);
                Some(c.to_string())
            }
        };
        assert_eq!(s.poll_file(0.0, 100.0, || None), (false, None));
        assert_eq!(
            s.poll_file(0.5, 100.5, file("200")),
            (false, None),
            "cached: not read"
        );
        assert_eq!(reads.get(), 0);
        assert_eq!(
            s.poll_file(1.0, 101.0, file("200")),
            (true, Some(CallChange::On(200.0)))
        );
        assert_eq!(s.poll_file(1.5, 101.5, file("999")), (true, None), "cached");
        assert_eq!(
            s.poll_file(2.1, 102.1, file("200")),
            (true, None),
            "still on"
        );
        assert_eq!(reads.get(), 2);
        // the end time passes inside the cache window: seen at once, without a stale "on"
        assert_eq!(
            s.poll_file(2.2, 200.0, || None),
            (false, Some(CallChange::Off)),
            "ran out"
        );
        assert!(!s.on());
    }

    #[test]
    fn a_deleted_call_file_ends_call_mode_at_the_next_read() {
        let mut s = CallState::default();
        assert!(s.poll_file(0.0, 10.0, || Some("50".into())).0);
        assert_eq!(
            s.poll_file(1.0, 11.0, || None),
            (false, Some(CallChange::Off))
        );
        assert_eq!(s.poll_file(2.0, 12.0, || None), (false, None));
    }

    #[test]
    fn a_heard_call_start_counts_as_call_mode_until_the_file_shows_up_or_ten_seconds_pass() {
        let mut s = CallState::default();
        assert!(s.assume(5.0), "turned on");
        assert!(s.on() && !s.assume(5.5), "already on");
        // the relay has not written .call yet
        assert_eq!(s.poll_file(6.0, 1006.0, || None), (true, None));
        assert!(s.on());
        // the file appears: it speaks for itself, no second "on"
        assert_eq!(
            s.poll_file(7.0, 1007.0, || Some("2000".into())),
            (true, None)
        );
        assert_eq!(
            s.poll_file(8.5, 1008.5, || None),
            (false, Some(CallChange::Off))
        );
        // the file never appears: the assumption lapses after CALL_ASSUME_S
        let mut s = CallState::default();
        s.assume(0.0);
        assert_eq!(s.poll_file(9.0, 9.0, || None), (true, None));
        assert_eq!(
            s.poll_file(10.0, 10.0, || None),
            (false, Some(CallChange::Off))
        );
        assert!(!s.on());
    }

    #[test]
    fn a_command_that_starts_with_call_start_is_call_start() {
        assert!(is_call_start("I'm on a call yeah so anyway"));
        assert!(is_call_start("on the phone for ten minutes"));
        for t in ["call mom", "call's over", "what time is it", ""] {
            assert!(!is_call_start(t), "{t:?}");
        }
    }
}

#[cfg(test)]
mod ack_tests {
    use super::{route_utterance, AckPlay, OpenSession, Route, RouteLimits, Window, ACK_PHRASES};

    /// Seconds the mic's player and the room add after the clip (`ACK_TAIL_S`).
    const TAIL: f64 = 0.4;
    /// Audio time of the bare wake: the clip starts then and the follow window opens.
    const WAKE: f64 = 100.0;
    const LIMITS: RouteLimits = RouteLimits {
        heard_max_words: 6,
        heard_max_s: 4.0,
        session_max_s: 30.0,
    };

    fn clip() -> AckPlay {
        AckPlay {
            start: WAKE,
            len: 0.6,
        }
    }

    /// What the listener does with an utterance whose first sound came `after` seconds after
    /// the bare wake and that Parakeet read as `text`: the clip is cut off, then the result
    /// is routed in the window and session the bare wake left open.
    fn after_bare_wake(text: &str, after: f64) -> Option<(Route, String)> {
        let mut window = Window::closed();
        window.wake(WAKE, 8.0);
        let open = Some(OpenSession {
            woke: true,
            opened_in_follow: false,
            audio_s: 1.9,
        });
        let said = clip().command_in(text, WAKE + after, TAIL)?;
        // the capture began 0.5 s before its first sound, as the listener's lead-in does
        let route = route_utterance(&said, 2.4, WAKE + after - 0.5, &window, open, &LIMITS);
        Some((route, said))
    }

    #[test]
    fn speech_that_starts_over_or_just_after_the_clip_is_the_command() {
        // the live case: "Iris", then "change the lamp to music mode" with no wait for the clip
        for after in [0.3, 0.8, 1.5] {
            let (route, said) = after_bare_wake("Change the lamp to music mode.", after)
                .unwrap_or_else(|| panic!("dropped at {after} s"));
            assert_eq!(route, Route::FollowUp, "at {after} s");
            assert_eq!(said, "Change the lamp to music mode.", "at {after} s");
        }
    }

    #[test]
    fn the_clip_before_the_command_is_cut_off() {
        for after in [0.3, 0.8] {
            let (route, said) = after_bare_wake("Yeah? Change the lamp to music mode.", after)
                .expect("the command is left");
            assert_eq!(route, Route::FollowUp);
            assert_eq!(said, "Change the lamp to music mode.", "at {after} s");
        }
        // the clip's longest phrase wins, and the rest keeps its own spelling
        assert_eq!(
            super::strip_leading_ack("I'm here. Play Love Story").as_deref(),
            Some("Play Love Story")
        );
        assert_eq!(
            super::strip_leading_ack("What's up? set a timer for 5 minutes").as_deref(),
            Some("set a timer for 5 minutes")
        );
    }

    #[test]
    fn the_clip_alone_is_never_a_command() {
        for line in ACK_PHRASES {
            assert_eq!(
                clip().command_in(line, WAKE + 0.1, TAIL),
                None,
                "{line} was taken as a command"
            );
        }
        // what the recogniser makes of the short clips
        for heard in [
            "Yeah",
            "yes",
            "Yup.",
            "Yea?",
            "Soup?",
            "Sup",
            "Hear.",
            "Here",
            "Yep",
            "Whats up",
            "What's up?",
            "Mm hmm",
            "Mhm.",
            "Hm",
            "Hmm",
            "Im here",
            "Go ahead",
            "Go ahead?",
            "",
            "  ",
        ] {
            assert_eq!(
                clip().command_in(heard, WAKE + 0.1, TAIL),
                None,
                "{heard:?} was taken as a command"
            );
        }
    }

    #[test]
    fn a_bare_wake_then_a_real_pause_then_the_command_is_unchanged() {
        // first sound 3 s after the wake: far past the clip and its tail
        for text in [
            "Change the lamp to music mode.",
            "Yeah, change the lamp to music mode.",
            "Here is the list",
        ] {
            let (route, said) = after_bare_wake(text, 3.0).expect("kept");
            assert_eq!(route, Route::FollowUp, "{text}");
            assert_eq!(said, text, "a late capture is never cut");
        }
    }

    #[test]
    fn the_clip_window_ends_at_the_clip_plus_its_tail() {
        let c = clip();
        assert!(c.overlaps(WAKE, TAIL));
        assert!(c.overlaps(WAKE + 0.99, TAIL));
        assert!(!c.overlaps(WAKE + 1.0, TAIL));
        assert!(!c.overlaps(WAKE + 5.0, TAIL));
        // a longer tail reaches further
        assert!(c.overlaps(WAKE + 1.2, 0.8));
    }

    #[test]
    fn only_a_leading_clip_is_cut() {
        for said in [
            "turn it up, yeah?",
            "set a timer. here it is",
            "play something else",
        ] {
            assert_eq!(super::strip_leading_ack(said), None, "{said}");
            assert_eq!(
                clip().command_in(said, WAKE + 0.2, TAIL).as_deref(),
                Some(said)
            );
        }
    }

    #[test]
    fn the_clip_list_is_the_relays_phrase_file() {
        let path = concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/../iris-voice-relay/phrases/ack.txt"
        );
        let file = std::fs::read_to_string(path).expect("the relay's ack phrases");
        let lines: Vec<&str> = file.lines().filter(|l| !l.trim().is_empty()).collect();
        assert_eq!(lines, ACK_PHRASES, "ACK_PHRASES drifted from {path}");
    }
}

/// The longest recording `iris-listen --transcribe` takes: a minute of s16le mono at
/// [`SR`], in bytes.
pub const TRANSCRIBE_MAX_BYTES: usize = 60 * SR as usize * 2;

/// The `--transcribe` protocol, one request after another until stdin ends. A request is a
/// line holding the byte count of the PCM that follows (s16le mono 16 kHz, an even count
/// from 2 to [`TRANSCRIBE_MAX_BYTES`]), then exactly that many bytes. The reply is one line,
/// `TEXT <transcript>` (newlines in the transcript become spaces), flushed at once. A header
/// that is not such a count, or a stream that ends inside the audio, is an error: the bytes
/// after it cannot be framed any more, so the caller starts a new process. `transcribe` turns the PCM bytes into text.
pub fn serve_transcripts<R, W, F>(
    input: &mut R,
    out: &mut W,
    mut transcribe: F,
) -> Result<(), String>
where
    R: std::io::BufRead,
    W: std::io::Write,
    F: FnMut(&[u8]) -> String,
{
    let mut header = String::new();
    loop {
        header.clear();
        let n = input
            .read_line(&mut header)
            .map_err(|e| format!("read: {e}"))?;
        if n == 0 {
            return Ok(());
        }
        let len = transcribe_length(header.trim_end_matches(['\n', '\r']))?;
        let mut pcm = vec![0u8; len];
        input
            .read_exact(&mut pcm)
            .map_err(|e| format!("audio cut short: {e}"))?;
        let text = transcribe(&pcm).replace(['\n', '\r'], " ");
        writeln!(out, "TEXT {}", text.trim()).map_err(|e| format!("write: {e}"))?;
        out.flush().map_err(|e| format!("write: {e}"))?;
    }
}

/// The byte count in a `--transcribe` header line, or why it is refused.
pub fn transcribe_length(line: &str) -> Result<usize, String> {
    let len: usize = line
        .parse()
        .map_err(|_| "header is not a byte count".to_string())?;
    if len == 0 || !len.is_multiple_of(2) || len > TRANSCRIBE_MAX_BYTES {
        return Err(format!(
            "byte count {len} is not an even number from 2 to {TRANSCRIBE_MAX_BYTES}"
        ));
    }
    Ok(len)
}

#[cfg(test)]
mod transcribe_tests {
    use super::*;
    use std::io::Cursor;

    fn run(input: &[u8]) -> (Result<(), String>, String, Vec<usize>) {
        let mut seen = Vec::new();
        let mut out = Vec::new();
        let r = serve_transcripts(&mut Cursor::new(input.to_vec()), &mut out, |pcm| {
            seen.push(pcm.len());
            format!("heard {} bytes\nover two lines", pcm.len())
        });
        (r, String::from_utf8(out).unwrap(), seen)
    }

    #[test]
    fn each_request_gets_one_text_line_in_order() {
        let mut input = b"4\n".to_vec();
        input.extend([0u8; 4]);
        input.extend(b"2\n");
        input.extend([1u8, 2]);
        let (r, out, seen) = run(&input);
        assert_eq!(r, Ok(()));
        assert_eq!(seen, vec![4, 2]);
        assert_eq!(
            out,
            "TEXT heard 4 bytes over two lines\nTEXT heard 2 bytes over two lines\n"
        );
    }

    #[test]
    fn audio_bytes_that_look_like_newlines_stay_audio() {
        let mut input = b"4\n".to_vec();
        input.extend(b"\n\n\n\n");
        let (r, _, seen) = run(&input);
        assert_eq!(r, Ok(()));
        assert_eq!(seen, vec![4]);
    }

    #[test]
    fn end_of_input_between_requests_is_a_clean_stop() {
        assert_eq!(run(b"").0, Ok(()));
    }

    #[test]
    fn a_bad_header_or_short_audio_is_an_error() {
        assert!(run(b"abc\n").0.is_err());
        assert!(run(b"3\n\0\0\0").0.is_err(), "odd byte count");
        assert!(run(b"0\n").0.is_err());
        assert!(run(b"8\n\0\0").0.is_err(), "the audio ends early");
        let too_long = format!("{}\n", TRANSCRIBE_MAX_BYTES + 2);
        assert!(run(too_long.as_bytes()).0.is_err());
        assert_eq!(
            transcribe_length(&TRANSCRIBE_MAX_BYTES.to_string()),
            Ok(TRANSCRIBE_MAX_BYTES)
        );
    }
}

#[cfg(test)]
mod name_position_tests {
    use super::{
        bare_wake_counts, match_line, name_at_field, plan_bare_wake, route_utterance_kws,
        spool_body, BareWakePlan, Decision, KwsGate, NamePos, Origin, Route, RouteLimits,
        SpoolExtra, WakeInfo, WakeStrength, Window,
    };

    const LIMITS: RouteLimits = RouteLimits {
        heard_max_words: 6,
        heard_max_s: 4.0,
        session_max_s: 30.0,
    };

    const NAME: Option<WakeStrength> = Some(WakeStrength::Name);
    const WEAK: Option<WakeStrength> = Some(WakeStrength::Weak);
    const SILENT: BareWakePlan = BareWakePlan {
        ack: false,
        duck: false,
    };
    const ALOUD: BareWakePlan = BareWakePlan {
        ack: true,
        duck: true,
    };

    fn decide(text: &str, window: &Window) -> Decision {
        route_utterance_kws(text, 2.0, 10.0, window, None, &LIMITS, KwsGate::OFF)
    }

    fn follow_window() -> Window {
        let mut w = Window::closed();
        w.wake(9.0, 8.0);
        w
    }

    #[test]
    fn a_name_mid_sentence_inside_a_follow_window_is_a_follow_up() {
        let d = decide("did you ask Iris about it", &follow_window());
        assert_eq!(d.route, Route::FollowUp);
        assert!(d.name_mid && !d.dropped);
        assert_eq!((d.strength, d.rule, d.name_at), (None, None, None));
    }

    #[test]
    fn a_name_mid_sentence_outside_a_window_is_ignored_or_heard() {
        let d = decide("did you ask Iris about it", &Window::closed());
        assert_eq!(d.route, Route::Ignored);
        assert!(d.name_mid);
        let d = decide("tell Iris to stop the song", &Window::closed());
        assert_eq!(
            d.route,
            Route::Heard,
            "a short media command is still heard"
        );
        assert!(d.name_mid);
        let d = decide("did you ask her about it", &Window::closed());
        assert_eq!(d.route, Route::Ignored);
        assert!(!d.name_mid, "no name, so nothing to say about it");
    }

    #[test]
    fn a_name_mid_sentence_opens_no_window() {
        let d = decide("did you ask Iris about it", &Window::closed());
        let mut w = Window::closed();
        w.after(&d.route, 10.0, 8.0);
        assert!(!w.covers(11.0));
    }

    #[test]
    fn a_name_first_or_last_still_routes_as_a_wake() {
        let d = decide("Iris, skip the song", &Window::closed());
        assert_eq!(d.route, Route::WakeCommand("skip the song".into()));
        assert_eq!(
            (d.strength, d.name_at, d.name_mid),
            (NAME, Some(NamePos::First), false)
        );
        let d = decide("skip the song, Iris", &Window::closed());
        assert_eq!(d.route, Route::WakeCommand("skip the song".into()));
        assert_eq!((d.strength, d.name_at), (NAME, Some(NamePos::Last)));
        let d = decide("Hey Iris", &Window::closed());
        assert_eq!(d.route, Route::BareWake);
        assert_eq!((d.strength, d.name_at), (NAME, Some(NamePos::Alone)));
    }

    #[test]
    fn a_weak_bare_wake_opens_the_window_plays_no_clip_and_ducks_nothing() {
        for text in ["Eris.", "It is.", "Hey Iri", "Alice."] {
            let d = decide(text, &Window::closed());
            assert_eq!(
                (d.route.clone(), d.strength),
                (Route::BareWake, WEAK),
                "{text:?}"
            );
            assert_eq!(d.name_at, None, "{text:?}");
            let mut w = Window::closed();
            w.after(&d.route, 10.0, 8.0);
            assert!(w.covers(12.0), "{text:?} opens the follow window");
            let wake = WakeInfo::of(d.strength, 0).with_name_at(d.name_at);
            let plan = plan_bare_wake(false, &wake);
            assert_eq!(plan, SILENT, "{text:?}");
            assert!(
                !bare_wake_counts(d.strength, plan.ack),
                "{text:?} is never bare"
            );
        }
    }

    #[test]
    fn a_weak_wake_is_silent_in_a_busy_room_as_well_as_a_quiet_one() {
        for (busy, spoken) in [(0, 0), (1, 1), (2, 2), (9, 9), (9, 0)] {
            let wake = WakeInfo::of(WEAK, busy).with_spoken(spoken);
            assert_eq!(
                plan_bare_wake(false, &wake),
                SILENT,
                "busy={busy} spoken={spoken}"
            );
        }
    }

    #[test]
    fn a_name_bare_wake_still_plays_the_clip_and_ducks() {
        for text in ["Iris.", "Hey Iris", "Okay, Iris?", "Friday.", "Hey Friday"] {
            let d = decide(text, &Window::closed());
            assert_eq!(
                (d.route.clone(), d.strength),
                (Route::BareWake, NAME),
                "{text:?}"
            );
            let wake = WakeInfo::of(d.strength, 0).with_name_at(d.name_at);
            let plan = plan_bare_wake(false, &wake);
            assert_eq!(plan, ALOUD, "{text:?}");
            assert!(
                bare_wake_counts(d.strength, plan.ack),
                "{text:?} is bare once acked"
            );
        }
        assert_eq!(
            decide("Iris.", &Window::closed()).name_at,
            Some(NamePos::Alone)
        );
    }

    #[test]
    fn call_mode_plays_no_clip_and_ducks_nothing_for_any_wake() {
        for strength in [NAME, WEAK] {
            assert_eq!(plan_bare_wake(true, &WakeInfo::of(strength, 0)), SILENT);
        }
    }

    fn json(wake: WakeInfo, origin: Origin) -> String {
        let extra = SpoolExtra {
            wake: Some(wake),
            ..SpoolExtra::default()
        };
        spool_body("stop", "7.wav", origin, false, 1000, 2500, &extra)
    }

    #[test]
    fn the_spool_json_carries_where_her_name_stood_next_to_wake_and_busy() {
        for (at, word) in [
            (NamePos::Alone, "alone"),
            (NamePos::First, "first"),
            (NamePos::Last, "last"),
        ] {
            let j = json(WakeInfo::of(NAME, 2).with_name_at(Some(at)), Origin::Wake);
            let want =
                format!(",\"wake\":\"name\",\"busy\":2,\"name_at\":\"{word}\",\"heard_ms\":1000");
            assert!(j.contains(&want), "{j}");
        }
    }

    #[test]
    fn the_spool_json_has_no_name_at_without_a_name_position_or_a_wake_origin() {
        let weak = json(WakeInfo::of(WEAK, 3), Origin::Wake);
        assert!(
            weak.contains(",\"wake\":\"weak\",\"busy\":3,\"heard_ms\":"),
            "{weak}"
        );
        let friday = json(WakeInfo::of(NAME, 0), Origin::Wake);
        assert!(
            friday.contains(",\"wake\":\"name\",\"busy\":0,\"heard_ms\":"),
            "{friday}"
        );
        for j in [&weak, &friday] {
            assert!(!j.contains("name_at"), "{j}");
        }
        let at = WakeInfo::of(NAME, 0).with_name_at(Some(NamePos::First));
        for origin in [Origin::Follow, Origin::Armed, Origin::Heard] {
            assert!(!json(at, origin).contains("name_at"), "{origin:?}");
        }
    }

    #[test]
    fn a_session_keeps_the_first_name_position_a_later_command_does_not_change_it() {
        let alone = WakeInfo::of(NAME, 0).with_name_at(Some(NamePos::Alone));
        let weak = WakeInfo::of(WEAK, 4);
        let first = WakeInfo::of(NAME, 0).with_name_at(Some(NamePos::First));
        assert_eq!(
            WakeInfo::merged(Some(alone), weak).name_at,
            Some(NamePos::Alone)
        );
        assert_eq!(
            WakeInfo::merged(Some(alone), first).name_at,
            Some(NamePos::Alone)
        );
        let merged = WakeInfo::merged(Some(weak), first);
        assert_eq!(
            (merged.strength, merged.name_at),
            (WakeStrength::Name, Some(NamePos::First))
        );
        assert_eq!(WakeInfo::merged(None, first).name_at, Some(NamePos::First));
        assert_eq!(WakeInfo::merged(Some(weak), weak).name_at, None);
    }

    #[test]
    fn the_log_field_names_the_position_and_is_empty_without_one() {
        assert_eq!(name_at_field(Some(NamePos::Alone)), " name_at=alone");
        assert_eq!(name_at_field(Some(NamePos::First)), " name_at=first");
        assert_eq!(name_at_field(Some(NamePos::Last)), " name_at=last");
        assert_eq!(name_at_field(None), "");
    }

    #[test]
    fn the_match_line_has_five_tab_separated_fields() {
        for (text, line) in [
            (
                "Iris, what time is it",
                "wake\tphrase\tname\tfirst\twhat time is it",
            ),
            ("Iris.", "wake\tloose_bare\tname\talone\t-"),
            (
                "Can you hear me, Iris?",
                "wake\tname_anywhere\tname\tlast\tCan you hear me",
            ),
            ("Did you ask Iris about it?", "none\t-\t-\tmid\t-"),
            ("Eris.", "wake\tloose_bare\tweak\t-\t-"),
            ("It is,\tplay", "wake\tslow_it_is\tweak\t-\tplay"),
            (
                "Friday, pause the music.",
                "wake\tfriday\tname\t-\tpause the music.",
            ),
            ("What time is it?", "none\t-\t-\t-\t-"),
            ("This.", "none\t-\t-\t-\t-"),
            ("", "none\t-\t-\t-\t-"),
        ] {
            assert_eq!(match_line(text), line, "{text:?}");
            assert_eq!(match_line(text).matches('\t').count(), 4, "{text:?}");
        }
    }
}

/// Properties of the acknowledgement cut. Each states the rule a fixed defect broke, over
/// generated input.
#[cfg(test)]
mod ack_property_tests {
    use super::{strip_leading_ack, AckPlay, ACK_PHRASES, ACK_VARIANTS};
    use proptest::prelude::*;

    /// Seconds the mic's player and the room add after the clip.
    const TAIL: f64 = 0.4;

    /// Words of a request that no clip phrase or recogniser spelling of one can be mistaken for.
    const REQUEST_WORDS: &[&str] = &[
        "play", "change", "set", "turn", "timer", "music", "lamp", "volume", "minutes", "five",
        "skip", "the", "to", "mode", "pause", "next",
    ];

    /// What the recogniser writes for the short clips, listed here and not taken from the
    /// constants under test: the spellings of the clips in use, those of two clips that are
    /// gone (`Mm-hm?`, `Hmm?`) and the ways it mishears the rest.
    const SPELLINGS: &[&str] = &[
        "Yeah?",
        "Sup?",
        "Here.",
        "Yep?",
        "What's up?",
        "I'm here.",
        "Go ahead.",
        "Mm-hm?",
        "Hmm?",
        "Mm hmm",
        "Mhm",
        "Hmm",
        "Hm",
        "Mm",
        "Um",
        "Yup.",
        "Yea?",
        "Soup?",
        "Hear.",
        "Whats up",
        "Im here",
    ];

    /// Every text a clip can come out as: [`SPELLINGS`] and every phrase the listener knows.
    fn clip_texts() -> Vec<&'static str> {
        SPELLINGS
            .iter()
            .chain(&ACK_PHRASES)
            .chain(&ACK_VARIANTS)
            .copied()
            .collect()
    }

    /// A clip text spelled the way the recogniser might: any letter case, then trailing marks.
    fn heard_clip() -> impl Strategy<Value = String> {
        let n = clip_texts().len();
        (
            0..n,
            prop::collection::vec(any::<bool>(), 12),
            "[?.! ]{0,3}",
        )
            .prop_map(|(i, upper, marks)| {
                let text = clip_texts()[i];
                let cased: String = text
                    .chars()
                    .zip(upper.iter().cycle())
                    .map(|(c, up)| if *up { c.to_ascii_uppercase() } else { c })
                    .collect();
                format!("{cased}{marks}")
            })
    }

    /// A request of one to six plain words, with an optional closing mark.
    fn request() -> impl Strategy<Value = String> {
        (
            prop::collection::vec(prop::sample::select(REQUEST_WORDS), 1..=6),
            prop::sample::select(&["", ".", "?"][..]),
        )
            .prop_map(|(words, mark)| format!("{}{mark}", words.join(" ")))
    }

    /// A clip that started at `start` seconds and lasts `len`.
    fn clip(start: f64, len: f64) -> AckPlay {
        AckPlay { start, len }
    }

    proptest! {
        #[test]
        fn a_clip_heard_back_alone_is_never_a_command(
            text in heard_clip(),
            start in 0.0f64..1000.0,
            len in 0.1f64..5.0,
            into in 0.0f64..1.0,
        ) {
            let first_sound = start + into * (len + TAIL) * 0.99;
            prop_assert_eq!(clip(start, len).command_in(&text, first_sound, TAIL), None);
        }

        #[test]
        fn a_request_said_over_the_clip_comes_out_whole_with_or_without_the_clip_in_front(
            heard in prop::option::of((heard_clip(), prop::sample::select(&[" ", ". ", ", "][..]))),
            req in request(),
            start in 0.0f64..1000.0,
            len in 0.1f64..5.0,
            into in 0.0f64..1.0,
        ) {
            let said = match &heard {
                Some((clip_text, sep)) => format!("{}{sep}{req}", clip_text.trim_end()),
                None => req.clone(),
            };
            let first_sound = start + into * (len + TAIL) * 0.99;
            prop_assert_eq!(
                clip(start, len).command_in(&said, first_sound, TAIL),
                Some(req)
            );
        }

        #[test]
        fn a_capture_that_began_after_the_clip_and_its_tail_is_never_cut(
            text in "\\PC{0,40}",
            start in 0.0f64..1000.0,
            len in 0.1f64..5.0,
            tail in 0.0f64..2.0,
            after in 0.0f64..50.0,
        ) {
            let first_sound = start + len + tail + after;
            prop_assert_eq!(
                clip(start, len).command_in(&text, first_sound, tail),
                Some(text)
            );
        }

        #[test]
        fn what_is_cut_from_the_front_of_a_transcript_leaves_the_end_of_it(text in "\\PC{0,40}") {
            if let Some(rest) = strip_leading_ack(&text) {
                prop_assert!(text.trim_end().ends_with(&rest), "{rest:?} is not the end of {text:?}");
            }
        }
    }
}

/// Properties of the hand-off of the open session to the spool.
#[cfg(test)]
mod hand_off_property_tests {
    use super::{session_due, take_if_due};
    use proptest::prelude::*;

    /// A last utterance and a window end, the seconds to dispatch, and a time that is a whole
    /// number of quarter seconds before or after the instant a session falls due.
    fn times() -> impl Strategy<Value = (f64, f64, f64, f64)> {
        (
            0.0f64..1e6,
            0.0f64..1e6,
            0.0f64..10.0,
            (-12i32..=12).prop_map(|k| f64::from(k) * 0.25),
        )
    }

    proptest! {
        #[test]
        fn a_session_is_never_due_while_speech_is_being_captured(
            has_text in any::<bool>(),
            now in 0.0f64..1e6,
            last_end in 0.0f64..1e6,
            window_end in 0.0f64..1e6,
            dispatch_s in 0.0f64..10.0,
        ) {
            prop_assert!(!session_due(has_text, now, last_end, window_end, dispatch_s, true));
        }

        #[test]
        fn a_session_that_is_due_stays_due_as_time_passes(
            has_text in any::<bool>(),
            first in 0.0f64..1e6,
            later in 0.0f64..1e4,
            last_end in 0.0f64..1e6,
            window_end in 0.0f64..1e6,
            dispatch_s in 0.0f64..10.0,
        ) {
            let due_at = |now| session_due(has_text, now, last_end, window_end, dispatch_s, false);
            if due_at(first) {
                prop_assert!(due_at(first + later));
            }
        }

        #[test]
        fn a_session_with_a_command_is_due_dispatch_seconds_after_its_last_utterance(
            (last_end, window_end, dispatch_s, around) in times(),
        ) {
            let now = last_end + dispatch_s + around;
            prop_assert_eq!(
                session_due(true, now, last_end, window_end, dispatch_s, false),
                around >= 0.0
            );
        }

        #[test]
        fn a_session_with_no_command_is_dropped_once_its_window_has_passed(
            (last_end, window_end, dispatch_s, around) in times(),
        ) {
            let now = window_end + around;
            prop_assert_eq!(
                session_due(false, now, last_end, window_end, dispatch_s, false),
                around > 0.0
            );
        }

        /// The session slot over a run of ticks: a session that is not due is still in the slot
        /// and unchanged, a due one is handed over exactly once, and none is ever lost.
        #[test]
        fn a_session_that_is_not_due_stays_in_its_slot_until_it_is_handed_over_once(
            has_text in any::<bool>(),
            last_end in 0.0f64..100.0,
            window_end in 0.0f64..100.0,
            dispatch_s in 0.0f64..10.0,
            ticks in prop::collection::vec((0.0f64..5.0, any::<bool>()), 1..40),
        ) {
            let mut slot = Some(7u32);
            let mut now = 0.0f64;
            let mut handed = 0;
            for (dt, talking) in ticks {
                now += dt;
                let due = session_due(has_text, now, last_end, window_end, dispatch_s, talking);
                let was_there = slot.is_some();
                let got = take_if_due(&mut slot, |_| due);
                match (was_there, due) {
                    (true, true) => {
                        prop_assert_eq!(got, Some(7));
                        prop_assert_eq!(slot, None);
                        handed += 1;
                    }
                    (true, false) => {
                        prop_assert_eq!(got, None);
                        prop_assert_eq!(slot, Some(7), "a session not yet due was dropped");
                    }
                    (false, _) => prop_assert_eq!(got, None),
                }
            }
            prop_assert!(handed <= 1);
            prop_assert_eq!(handed + usize::from(slot.is_some()), 1, "the session was lost");
        }
    }
}

/// Properties of the follow and answer window over any run of the events that touch it.
#[cfg(test)]
mod window_property_tests {
    use super::{Route, Window};
    use proptest::prelude::*;

    /// What can happen to the window at some moment.
    #[derive(Clone, Debug)]
    enum Event {
        /// A wake phrase.
        Wake,
        /// The relay's `.arm` file.
        Arm,
        /// The relay's `.follow` file.
        Follow,
        /// An utterance without a wake phrase was routed.
        Spoken(Route),
    }

    /// Events, each a number of seconds after the one before, with the lengths of the windows.
    fn runs() -> impl Strategy<Value = Vec<(Event, f64, f64)>> {
        let spoken = prop_oneof![
            Just(Route::FollowUp),
            Just(Route::Heard),
            Just(Route::Ignored)
        ];
        let event = prop_oneof![
            Just(Event::Wake),
            Just(Event::Arm),
            Just(Event::Follow),
            spoken.prop_map(Event::Spoken),
        ];
        prop::collection::vec((event, 0.0f64..20.0, 1.0f64..15.0), 1..40)
    }

    proptest! {
        #[test]
        fn nothing_is_a_follow_up_before_a_wake_or_the_relay_opens_a_window(started_at in -1e9f64..1e9) {
            let closed = Window::closed();
            prop_assert!(!closed.covers(started_at) && !closed.armed());
        }

        /// Over any run: speech without a wake phrase never touches the window, a wake opens a
        /// follow window, the relay's `.arm` never turns his own open follow window into an
        /// answer window nor shortens it, and `.follow` never touches an open answer window
        /// and never shortens any window.
        #[test]
        fn only_a_wake_or_the_relay_changes_the_window_and_never_the_wrong_way(run in runs()) {
            let mut window = Window::closed();
            let mut now = 0.0;
            for (event, dt, len) in run {
                now += dt;
                let before = window;
                match &event {
                    Event::Wake => {
                        window.wake(now, len);
                        prop_assert!(!window.armed() && window.end() == now + len);
                    }
                    Event::Arm => {
                        window.arm(now, len);
                        if before.covers(now) && !before.armed() {
                            prop_assert!(!window.armed(), "his follow window became an answer window");
                            prop_assert!(window.end() >= before.end());
                        } else {
                            prop_assert!(window.armed() && window.end() == now + len);
                        }
                    }
                    Event::Follow => {
                        window.follow(now, len);
                        if before.armed() && before.covers(now) {
                            prop_assert_eq!(window, before);
                        } else {
                            prop_assert!(!window.armed() && window.end() >= before.end());
                        }
                    }
                    Event::Spoken(route) => {
                        window.after(route, now, len);
                        prop_assert_eq!(window, before, "{:?} moved the window", route);
                    }
                }
            }
        }
    }
}

#[cfg(test)]
mod pause_decode_tests {
    use super::*;

    const CHUNK: usize = 1600;

    #[test]
    fn the_setting_is_off_unless_given_and_stays_under_the_closing_silence() {
        for raw in [None, Some(""), Some("  "), Some("0"), Some("0.0")] {
            assert_eq!(pause_decode_chunks(raw, 6), Ok(None), "{raw:?}");
        }
        assert_eq!(pause_decode_chunks(Some("0.2"), 6), Ok(Some(2)));
        assert_eq!(pause_decode_chunks(Some("0.5"), 6), Ok(Some(5)));
        for raw in ["0.6", "2", "-0.1", "on", "nan", "inf"] {
            assert!(pause_decode_chunks(Some(raw), 6).is_err(), "{raw}");
        }
    }

    /// Run at a capture of `chunks` chunks and give what the decoder was handed.
    fn run(
        p: &mut PauseDecode,
        chunks: usize,
        quiet: usize,
        heard: bool,
        ours: bool,
    ) -> Option<Vec<f32>> {
        let mut seen = None;
        let took = p.run(
            &vec![0.5; chunks * CHUNK],
            quiet,
            heard,
            ours,
            50_000,
            |a| {
                seen = Some(a.to_vec());
                "pause".into()
            },
        );
        assert_eq!(took.is_some(), seen.is_some());
        seen
    }

    #[test]
    fn it_decodes_at_the_one_chunk_after_speech_in_a_capture_of_ours() {
        let mut p = PauseDecode::new(2, 6);
        assert!(run(&mut p, 3, 2, false, true).is_none(), "no speech");
        assert!(run(&mut p, 3, 2, true, false).is_none(), "room talk");
        assert!(run(&mut p, 3, 1, true, true).is_none());
        assert!(run(&mut p, 3, 3, true, true).is_none());
        assert_eq!(p.take(7 * CHUNK, 6), None, "nothing was held");
        assert!(run(&mut p, 3, 2, true, true).is_some());
    }

    #[test]
    fn the_input_is_the_capture_padded_to_the_length_it_closes_at() {
        let mut p = PauseDecode::new(2, 6);
        let audio = run(&mut p, 3, 2, true, true).unwrap();
        assert_eq!(audio.len(), 7 * CHUNK);
        assert!(audio[..3 * CHUNK].iter().all(|&x| x == 0.5));
        assert!(audio[3 * CHUNK..].iter().all(|&x| x == 0.0));
    }

    #[test]
    fn the_text_stands_for_a_close_by_silence_with_only_quiet_since() {
        let mut p = PauseDecode::new(2, 6);
        run(&mut p, 10, 2, true, true);
        let held = p.take(14 * CHUNK, 6).expect("held");
        assert_eq!(held.text, "pause");
        // the decode started 0.2 s after his speech ended, however late the close is read
        assert_eq!(p.heard_at_ms(&held), 49_800);
        assert_eq!(p.take(14 * CHUNK, 6), None, "used once");
    }

    #[test]
    fn speech_after_the_decode_or_an_earlier_close_drops_the_text() {
        let mut p = PauseDecode::new(2, 6);
        // he spoke again: the next full silence comes later than the chunks it was padded for
        run(&mut p, 10, 2, true, true);
        assert_eq!(p.take(22 * CHUNK, 6), None);
        // closed by the early close or the end-of-turn model: not the full silence
        run(&mut p, 10, 2, true, true);
        assert_eq!(p.take(11 * CHUNK, 3), None);
        // closed by MAX_UTTERANCE_S while he was still talking
        run(&mut p, 10, 2, true, true);
        assert_eq!(p.take(14 * CHUNK, 0), None);
        assert_eq!(p.take(14 * CHUNK, 6), None, "a failed take clears it too");
    }

    #[test]
    fn the_held_text_is_the_final_one_and_the_padded_retry_is_decoded() {
        let mut p = PauseDecode::new(2, 6);
        run(&mut p, 10, 2, true, true);
        let held = p.take(14 * CHUNK, 6).expect("held");
        let decode = |_: &[f32]| "fresh".to_string();
        let len = 14 * CHUNK;
        let capture = vec![0.0; len];
        assert_eq!(held_or_decode(Some(&held), len, &capture, decode), "pause");
        let longer = vec![0.0; len + CHUNK];
        assert_eq!(held_or_decode(Some(&held), len, &longer, decode), "fresh");
        assert_eq!(held_or_decode(None, len, &capture, decode), "fresh");
    }
}
