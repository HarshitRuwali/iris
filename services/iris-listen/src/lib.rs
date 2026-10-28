//! Pure logic for `iris-listen`: wake phrase matching, the routing of a transcribed
//! utterance (wake, follow-up, lone media command, ignored), the follow and answer window,
//! barge-in words, WAV encoding, the acknowledgement clip picker, the end-of-utterance
//! and dispatch decisions, the running noise floor and the digital-silence watch. Nothing
//! here touches the audio stack, so it is unit tested; the audio pipeline lives in `main.rs`.

/// Sample rate of the PCM stream and of every WAV written, in Hz.
pub const SR: i32 = 16000;

/// Wake phrases as Parakeet writes them for Harshit's voice ("Hey Iris" often comes out
/// as "here it is" or "uh it is"). Leading fillers are skipped first. "Friday" is a second
/// name for the same assistant, but an everyday word, so it is not in this list: it wakes her
/// only at the start of an utterance, by [`friday_wake`].
pub const WAKE: &[&str] = &[
    "hey iris",
    "hi iris",
    "hey irish",
    "iris",
    "irish",
    "alice",
    "hey alice",
    "eyeris",
    "ayris",
    "aires",
    "ayres",
    "ires",
    "eris",
    "iras",
    "here it is",
    "hey it is",
    "uh it is",
    "a iris",
];

/// How Parakeet writes a slow "Iris" ("It is") and his "Hey Iris" ("Yeah it is"): wakes only
/// alone or before a comma (see [`wake_command`]), because both start everyday sentences.
pub const SLOW_WAKES: &[&str] = &["it is", "yeah it is"];

/// Her name as single words. Said anywhere in a sentence it wakes her, and in a partial
/// transcript while she speaks it interrupts her. "Friday" is not here: it only counts at the
/// start of an utterance ([`friday_wake`]).
pub const NAMES: &[&str] = &["iris", "iris's"];

/// Words that make a lone utterance with no wake phrase a media command worth acting on
/// (see [`heard_command`]). The same set as `MEDIA_WORDS` in the relay's `iris_intents.py`,
/// so a command the relay would accept is never dropped here first.
pub const MEDIA_WORDS: &[&str] = &[
    "song", "songs", "music", "track", "spotify", "player", "playback", "volume", "louder",
    "quieter", "softer",
];

/// Words that interrupt Iris while she speaks, even without her name (see [`barge_words`]).
pub const STOP_WORDS: &[&str] = &["stop", "wait", "quiet", "enough", "cancel", "pause"];

/// Words skipped in front of a wake phrase.
pub const FILLER: &[&str] = &["okay", "ok", "so", "um", "hmm", "and"];

/// Milliseconds since the Unix epoch (0 if the clock is before it).
pub fn now_ms() -> u128 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_millis())
        .unwrap_or(0)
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

/// Edit distance within which a short utterance still counts as "iris", "hey iris" or "hi iris"
/// (see [`loose_bare_wake`]).
const IRIS_EDITS: usize = 2;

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

/// Lowercase `text` with everything but letters, digits and apostrophes turned into a space,
/// so it splits into words on whitespace.
fn normalize(text: &str) -> String {
    text.to_lowercase()
        .chars()
        .map(|c| {
            if c.is_alphanumeric() || c == '\'' {
                c
            } else {
                ' '
            }
        })
        .collect()
}

/// A short utterance (the name said on its own, then a pause) that is spelled close to
/// "iris", "hey iris" or "hi iris" counts as a bare wake. Only for 1 to 3 words, so a
/// normal sentence never wakes by loose spelling; a false hit costs one "Yes?". Only Iris is
/// matched loosely; "Friday" is never matched by spelling ([`friday_wake`]).
pub fn loose_bare_wake(words: &[&str]) -> bool {
    if words.is_empty() || words.len() > 3 {
        return false;
    }
    let joined: String = words
        .concat()
        .chars()
        .filter(|c| c.is_ascii_alphabetic())
        .collect();
    if joined.len() < 3 {
        return false;
    }
    const TARGETS: [&str; 3] = ["iris", "heyiris", "hiiris"];
    TARGETS.iter().any(|t| lev(&joined, t) <= IRIS_EDITS)
}

/// Whether `c` belongs to a word for [`friday_wake`]: a letter, a digit or an apostrophe.
fn is_word_char(c: char) -> bool {
    c.is_alphanumeric() || c == '\'' || c == '\u{2019}'
}

/// The next word of `s` and the text after it, punctuation untouched; `None` when `s` holds
/// no more words.
fn next_word(s: &str) -> Option<(&str, &str)> {
    let s = s.trim_start_matches(|c: char| !is_word_char(c));
    if s.is_empty() {
        return None;
    }
    let end = s.find(|c: char| !is_word_char(c)).unwrap_or(s.len());
    Some(s.split_at(end))
}

/// Skip the address words ("hey", "hi", "ok", "okay") and hesitations ("um", "uh", "hmm", "so")
/// at the start of `text`. When the next word is "friday" (not "fridays"), returns whether an
/// address word was skipped and the text after "friday", punctuation untouched.
fn friday_lead(text: &str) -> Option<(bool, &str)> {
    let (mut addressed, mut rest) = (false, text);
    loop {
        let (word, after) = next_word(rest)?;
        rest = after;
        match word.to_lowercase().as_str() {
            "hey" | "hi" | "ok" | "okay" => addressed = true,
            "um" | "uh" | "hmm" | "so" => {}
            "friday" => return Some((addressed, rest)),
            _ => return None,
        }
    }
}

/// First words that open a request after a leading "Friday". Parakeet drops the comma after a
/// leading "Friday" ("Friday what time is it?", even for "Friday. What time is it?"), so
/// punctuation alone would miss him; a question word or a command verb is the other sign that
/// he is talking to her. Kept to words that rarely follow "Friday" in ordinary talk ("next",
/// "call", "show" or "start" do: "Friday next week", "Friday call is at three").
const REQUEST_STARTS: &[&str] = &[
    "what", "what's", "whats", "when", "where", "who", "how", "why", "which", "play", "pause",
    "stop", "resume", "skip", "turn", "set", "tell", "remind", "add", "send", "give", "find",
    "search", "put", "mute", "unmute", "volume", "please",
];

/// Whether `rest`, the text after a leading "Friday", opens a request: its first word is one of
/// [`REQUEST_STARTS`], or it is "can", "could", "would" or "will" followed by "you".
fn opens_request(rest: &str) -> bool {
    let Some((first, after)) = next_word(rest) else {
        return false;
    };
    let first = first.to_lowercase().replace('\u{2019}', "'");
    if REQUEST_STARTS.contains(&first.as_str()) {
        return true;
    }
    let modal = matches!(first.as_str(), "can" | "could" | "would" | "will");
    modal && next_word(after).is_some_and(|(w, _)| w.eq_ignore_ascii_case("you"))
}

/// "Friday" is her second name, but an everyday word ("see you Friday"), so it wakes her only
/// at the very start of an utterance. Address words (`hey`, `hi`, `ok`, `okay`) and hesitations
/// (`um`, `uh`, `hmm`, `so`) may come first; then "Friday" must be the next word, and it wakes
/// when it was addressed (an address word came before it), or is the last word, or is
/// immediately followed by `,` `.` `!` or `?` in the original text, or the words after it open
/// a request ([`opens_request`]: "Friday what time is it"). It is matched on the
/// original transcript (punctuation matters), never mid-sentence and never by loose spelling.
/// Returns the command after it, with leading punctuation removed and the original casing
/// (empty for a bare wake), or `None` when "Friday" does not wake her.
pub fn friday_wake(text: &str) -> Option<String> {
    let (addressed, rest) = friday_lead(text)?;
    let is_last = next_word(rest).is_none();
    let marked = rest.starts_with([',', '.', '!', '?']);
    if !(addressed || is_last || marked || opens_request(rest)) {
        return None;
    }
    let command = rest.trim_start_matches(|c: char| {
        c.is_whitespace() || matches!(c, ',' | '.' | '!' | '?' | ';' | ':' | '-' | '\u{2026}')
    });
    Some(command.trim_end().to_string())
}

/// A [`SLOW_WAKES`] phrase alone (`Some("")`) or before a comma (`Some(command)`), else
/// `None`. His slow "Iris" transcribes as "It is" and his "Hey Iris" as "Yeah it is"; only
/// those two shapes count, so ordinary sentences starting "It is ..." or "Yeah it is ..."
/// do not wake.
fn slow_wake(text: &str) -> Option<String> {
    let t = text.trim();
    let mut tl = t.to_lowercase();
    if tl.starts_with("yeah, it is") {
        tl = tl.replacen("yeah, it is", "yeah it is", 1);
    }
    let bare = tl.trim_end_matches(|c: char| !c.is_alphanumeric());
    for phrase in SLOW_WAKES {
        if bare == *phrase {
            return Some(String::new());
        }
        if let Some(rest) = tl.strip_prefix(&format!("{phrase},")) {
            return Some(t[t.len() - rest.len()..].trim().to_string());
        }
    }
    None
}

/// Match a transcript against the wake phrases. `None` when it does not start with one (and
/// does not hold her name "Iris"); `Some("")` for a bare wake phrase; otherwise the command
/// after it, with the original casing and punctuation. "Friday" counts only at the start of
/// the utterance, under the rule in [`friday_wake`].
pub fn wake_command(text: &str) -> Option<String> {
    if let Some(command) = slow_wake(text) {
        return Some(command);
    }
    let norm = normalize(text);
    let mut words: Vec<&str> = norm.split_whitespace().collect();
    while words.first().is_some_and(|w| FILLER.contains(w)) {
        words.remove(0);
    }
    let joined = words.join(" ");
    if loose_bare_wake(&words) && !WAKE.iter().any(|w| joined.starts_with(&format!("{w} "))) {
        return Some(String::new());
    }
    for w in WAKE {
        if joined == *w || joined.starts_with(&format!("{w} ")) {
            let n = w.split(' ').count();
            // keep the original casing and punctuation of the command part
            let orig: Vec<&str> = text.split_whitespace().collect();
            let skip = orig.len().saturating_sub(words.len()) + n;
            return Some(orig.get(skip..).map(|r| r.join(" ")).unwrap_or_default());
        }
    }
    // Her name anywhere in the sentence ("Okay, but Iris, what time is it?"): as the
    // first word his "Iris" is often heard as a common phrase, mid-sentence it comes
    // through. The whole sentence is the command; the relay's Hermes instructions answer
    // [IGNORE] when he was talking about her rather than to her.
    if words.iter().any(|w| NAMES.contains(w)) {
        return Some(text.trim().to_string());
    }
    // "Friday" last and only at the start: it never changes how an Iris phrase matches
    friday_wake(text)
}

/// How firm a wake match is. The name is a wake on its own; a sound-alike is only a hint
/// that the keyword spotter can confirm (see [`KwsMode`]).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum WakeStrength {
    /// Her name "iris" or "iris's" as a word anywhere in the transcript, or a leading
    /// "Friday" ([`friday_wake`]).
    Name,
    /// Every other wake: a sound-alike from [`WAKE`] ("here it is", "alice", "eris", "irish"),
    /// a loose spelling of a short utterance ([`loose_bare_wake`]) or the special "It is".
    Weak,
}

impl WakeStrength {
    /// The word used in the `SHADOW` and `ENFORCE` event lines.
    pub fn as_str(self) -> &'static str {
        match self {
            WakeStrength::Name => "name",
            WakeStrength::Weak => "weak",
        }
    }
}

/// The strength of the wake in `text`: [`WakeStrength::Name`] when the transcript holds her
/// name as a word or [`friday_wake`] matches, else [`WakeStrength::Weak`]. Only meaningful
/// when [`wake_command`] returns `Some` for `text`.
pub fn wake_strength(text: &str) -> WakeStrength {
    let norm = normalize(text);
    let named = norm.split_whitespace().any(|w| NAMES.contains(&w));
    if named || friday_wake(text).is_some() {
        WakeStrength::Name
    } else {
        WakeStrength::Weak
    }
}

/// A wake match: the command after the wake phrase ([`wake_command`]) and how firm the match is.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct WakeMatch {
    /// The command after the wake phrase; empty for a bare wake.
    pub command: String,
    /// How firm the match is.
    pub strength: WakeStrength,
}

/// [`wake_command`] together with the strength of the match; `None` exactly when
/// [`wake_command`] is.
pub fn wake_match(text: &str) -> Option<WakeMatch> {
    let command = wake_command(text)?;
    Some(WakeMatch {
        command,
        strength: wake_strength(text),
    })
}

/// Whether a partial transcript, heard while Iris is speaking, is worth cutting her off for:
/// it holds one of her [`NAMES`] or a [`STOP_WORDS`] word, as whole words, or it starts with
/// a "Friday" wake ([`friday_wake`]: "Friday, stop" interrupts, a TV line "see you Friday"
/// does not). Other speech, such as a TV in the room, does not interrupt her.
pub fn barge_words(partial: &str) -> bool {
    let norm = normalize(partial);
    let words: Vec<&str> = norm.split_whitespace().collect();
    // Only her real names: the WAKE sound-alikes ("here it is", "irish") are everyday TV
    // speech, and a barge-in cuts her off mid-reply.
    words
        .iter()
        .any(|w| NAMES.contains(w) || STOP_WORDS.contains(w))
        || friday_wake(partial).is_some()
}

/// A lone utterance with no wake phrase that is nevertheless a media command: not empty, at
/// most `max_words` words, at most `max_s` seconds of audio, and at least one of
/// [`MEDIA_WORDS`] ("stop the song", "volume down"). Long sentences that merely mention music
/// are TV or talk, not a command.
pub fn heard_command(text: &str, audio_s: f64, max_words: usize, max_s: f64) -> bool {
    let norm = normalize(text);
    let words: Vec<&str> = norm.split_whitespace().collect();
    !words.is_empty()
        && words.len() <= max_words
        && audio_s <= max_s
        && words.iter().any(|w| MEDIA_WORDS.contains(w))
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

/// Whether the open session is ready to leave the listener. While a capture that has heard
/// speech is open (`capturing_speech`) nothing leaves, so a short pause inside one request
/// ("Yes. ... but don't restart it") never splits it; that wait is bounded by the longest
/// utterance. Otherwise a session with a command is dispatched `dispatch_s` after its last
/// utterance ended, and one without (a bare wake or an opened answer window) is dropped once
/// the window that waits for the command has passed.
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

/// How a spooled session came about. `Armed` and `Heard` sessions can be nothing but
/// background audio (a TV), so the relay trusts them less than `Wake` and `Follow`.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Origin {
    /// An utterance in the session held a wake phrase.
    Wake,
    /// Opened by speech in the follow window that came after a wake or follow session.
    Follow,
    /// Opened only because the relay's answer window was open.
    Armed,
    /// One lone utterance with no wake phrase, outside any wake or follow window, that is a
    /// short media command (see [`heard_command`]). Spooled at once as its own session; it
    /// never joins another session and never opens, extends or closes a window.
    Heard,
}

impl Origin {
    /// The word written to the spool JSON and the SESSION event line.
    pub fn as_str(self) -> &'static str {
        match self {
            Origin::Wake => "wake",
            Origin::Follow => "follow",
            Origin::Armed => "armed",
            Origin::Heard => "heard",
        }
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

/// The JSON body of a spooled session (one line, newline-terminated). `bare` says the session
/// was opened by a bare name wake that was acknowledged ("Iris", then the ack clip, then the
/// command, see [`bare_wake_counts`]): it adds `"bare":true` after `origin`, so the relay can say it did not catch the
/// command when nothing answers. False leaves the key out, and a reader takes a missing key
/// as false. `heard_ms` and `spooled_ms` (unix milliseconds when his speech ended and when the
/// file was written) follow, always, so the relay can log how long the listener took.
pub fn spool_body(
    text: &str,
    audio: &str,
    origin: Origin,
    bare: bool,
    heard_ms: u64,
    spooled_ms: u64,
) -> String {
    let bare = if bare { ",\"bare\":true" } else { "" };
    format!(
        "{{\"text\":{text:?},\"audio\":{audio:?},\"origin\":\"{}\"{bare},\"heard_ms\":{heard_ms},\"spooled_ms\":{spooled_ms}}}\n",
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
    /// A wake match was set aside by the gate (`enforce`, weak, no hit): `route` is then what
    /// the utterance would be without a wake phrase.
    pub dropped: bool,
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
    let found = wake_match(text);
    let strength = found.as_ref().map(|w| w.strength);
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
        dropped,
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

    /// The utterance is over: speech was heard, then `quiet_needed` quiet chunks in a row.
    pub fn ended(&self, quiet_needed: usize) -> bool {
        self.spoke && self.quiet >= quiet_needed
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
mod wake_tests {
    use super::{friday_wake, wake_command};
    #[test]
    fn yeah_it_is_wakes_alone_or_before_a_comma() {
        assert_eq!(wake_command("Yeah it is."), Some(String::new()));
        assert_eq!(wake_command("Yeah, it is"), Some(String::new()));
        assert_eq!(
            wake_command("Yeah it is, play some music."),
            Some("play some music.".to_string())
        );
        assert_eq!(
            wake_command("Yeah, it is, what time is it?"),
            Some("what time is it?".to_string())
        );
        assert_eq!(wake_command("Yeah it is the same."), None);
    }

    #[test]
    fn bare_variants_wake() {
        for t in [
            "Iris.",
            "Iris?",
            "It is.",
            "Aires",
            "Alice.",
            "Ires.",
            "Eris.",
            "Iras",
            "Hey Iris.",
            "Hi Iris",
            "Here it is.",
            "Uh it is.",
            "Yeah it is.",
            "Yeah, it is?",
            "Irish.",
            "I ris",
            "Eyeris",
            "Hey, Iris?",
            "Okay, Iris.",
            "Irus.",
            "Airis?",
            "Hey Irus.",
            "Iriss",
        ] {
            assert_eq!(
                wake_command(t),
                Some(String::new()),
                "{t:?} should be a bare wake"
            );
        }
    }
    #[test]
    fn wake_with_command() {
        assert_eq!(
            wake_command("Iris, play some music.").as_deref(),
            Some("play some music.")
        );
        assert_eq!(
            wake_command("Alice, play some songs for a moment, will you?").as_deref(),
            Some("play some songs for a moment, will you?")
        );
        assert_eq!(
            wake_command("Okay Iris, set a timer for 10 minutes.").as_deref(),
            Some("set a timer for 10 minutes.")
        );
    }
    #[test]
    fn name_mid_sentence_wakes_with_whole_sentence() {
        for t in [
            "Okay, but Iris, what time is it?",
            "Well, Iris is kind of difficult for you to catch on.",
            "Can you hear me, Iris?",
        ] {
            assert_eq!(wake_command(t).as_deref(), Some(t), "{t:?} should wake");
        }
    }
    #[test]
    fn friday_at_the_start_wakes_with_the_command_after_it() {
        for (t, command) in [
            ("Friday, pause the music.", "pause the music."),
            ("Hey Friday pause the music", "pause the music"),
            ("Okay Friday what time is it?", "what time is it?"),
            ("OK, Friday, next song.", "next song."),
            ("Um, Friday, what's the weather?", "what's the weather?"),
            ("friday, STOP the song", "STOP the song"),
            ("Hi Friday: set a timer.", "set a timer."),
            ("Uh hey Friday play some jazz", "play some jazz"),
            ("Hey, hey Friday, volume down.", "volume down."),
            ("Friday!pause the music", "pause the music"),
            // how Parakeet writes him: the comma after a leading "Friday" is dropped
            ("Friday what time is it?", "what time is it?"),
            ("Friday What time is it?", "What time is it?"),
            ("Friday play some music", "play some music"),
            ("Friday can you pause the music", "can you pause the music"),
            ("Friday what's the weather", "what's the weather"),
            ("Friday what’s on today", "what’s on today"),
            ("Friday volume down", "volume down"),
        ] {
            assert_eq!(wake_command(t).as_deref(), Some(command), "{t:?}");
            assert_eq!(friday_wake(t).as_deref(), Some(command), "{t:?}");
        }
    }
    #[test]
    fn friday_on_its_own_is_a_bare_wake() {
        for t in [
            "Friday.",
            "Friday",
            "Hey Friday",
            "friday?",
            "Friday!",
            "Okay, Friday.",
            "Um, Friday",
            "  Friday  ",
        ] {
            assert_eq!(wake_command(t), Some(String::new()), "{t:?}");
            assert_eq!(friday_wake(t), Some(String::new()), "{t:?}");
        }
    }
    #[test]
    fn friday_anywhere_else_does_not_wake() {
        for t in [
            "Friday is the deadline for the report.",
            "See you Friday.",
            "So Friday night we went out.",
            "And Friday we'll go.",
            "Fridays are busy.",
            "The meeting moved to Friday, I think.",
            "TGIF, Friday at last",
            "Is Friday, Saturday or Sunday the day off?",
            "Friday's meeting was cancelled.",
            "Friday’s meeting was cancelled.",
            "Um Friday is fine.",
            "Um, so Friday we leave.",
            "Hey, what about Friday?",
            "Thank you Friday.",
            "Friday night, Friday night",
            "See you Friday, the report is due then.",
            "Okay see you Friday.",
            "Fry day.",
            "Friday will be busy.",
            "Friday next week we fly.",
            "Friday call is at three.",
            "Friday can't come soon enough.",
            "Friday can be a holiday.",
            "Friday works for me.",
        ] {
            assert_eq!(wake_command(t), None, "{t:?} must not wake");
            assert_eq!(friday_wake(t), None, "{t:?} must not wake");
        }
    }
    #[test]
    fn friday_is_never_matched_by_spelling() {
        // "Iris" has a loose bare wake; "Friday" is an everyday word and has none
        for t in [
            "Fryday.",
            "Fri day",
            "Freyday",
            "Hey Fryday",
            "Frida.",
            "Friday-ish",
            "Hey Fridays",
        ] {
            assert_eq!(wake_command(t), None, "{t:?} must not wake");
        }
    }
    #[test]
    fn iris_wakes_as_before_next_to_friday() {
        for t in [
            "See you Friday, Iris.",
            "Is Friday okay, Iris?",
            "Iris, what is on for Friday?",
        ] {
            assert!(wake_command(t).is_some(), "{t:?} should wake");
        }
        assert_eq!(
            wake_command("Iris, what is on for Friday?").as_deref(),
            Some("what is on for Friday?")
        );
        // her name anywhere sends the whole sentence, with the Friday wording untouched
        assert_eq!(
            wake_command("See you Friday, Iris.").as_deref(),
            Some("See you Friday, Iris.")
        );
    }
    #[test]
    fn names_that_sound_like_iris_do_not_wake() {
        // the loose wake allows two edits from "iris": "travis" is three, "davis" and
        // "marvin" are further, so ordinary names on TV stay asleep
        for t in [
            "Travis",
            "Travis.",
            "Hey Travis",
            "Davis",
            "Marvin?",
            "Harvest",
            "Travis Scott is on tour",
            "Marvin said it was fine",
        ] {
            assert_eq!(wake_command(t), None, "{t:?} must not wake");
        }
    }
    #[test]
    fn sentences_do_not_wake() {
        for t in [
            "It is raining outside today.",
            "Is it done?",
            "What time is it?",
            "That's fine.",
            "This is fun.",
            "I was talking about lunch.",
            "Okay, so",
            "Yes.",
            "No.",
            "Play some music.",
            "Why the hell then you're not able to listen to me?",
        ] {
            assert_eq!(wake_command(t), None, "{t:?} must not wake");
        }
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
    fn dispatch_ignores_the_follow_window() {
        assert!(session_due(true, 12.0, 10.0, 18.0, 1.5, false));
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
        bare_wake_counts, heard_at_ms, session_origin, skip_decode, spool_body, Origin,
        WakeStrength,
    };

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
    fn a_session_is_never_heard() {
        for (woke, follow) in [(true, true), (true, false), (false, true), (false, false)] {
            assert_ne!(session_origin(woke, follow), Origin::Heard);
        }
    }

    #[test]
    fn spool_json_keeps_the_old_fields_and_adds_origin() {
        assert_eq!(
            spool_body("play \"it\"", "17.wav", Origin::Armed, false, 1000, 2500),
            "{\"text\":\"play \\\"it\\\"\",\"audio\":\"17.wav\",\"origin\":\"armed\",\"heard_ms\":1000,\"spooled_ms\":2500}\n"
        );
        assert_eq!(
            spool_body("stop the song", "18.wav", Origin::Heard, false, 1000, 2500),
            "{\"text\":\"stop the song\",\"audio\":\"18.wav\",\"origin\":\"heard\",\"heard_ms\":1000,\"spooled_ms\":2500}\n"
        );
    }

    #[test]
    fn the_bare_key_is_written_only_when_true_and_the_json_stays_one_line() {
        let bare = spool_body("stop the songs", "19.wav", Origin::Wake, true, 1000, 2500);
        assert_eq!(
            bare,
            "{\"text\":\"stop the songs\",\"audio\":\"19.wav\",\"origin\":\"wake\",\"bare\":true,\"heard_ms\":1000,\"spooled_ms\":2500}\n"
        );
        assert_eq!(bare.matches('\n').count(), 1);
        let plain = spool_body("stop the songs", "19.wav", Origin::Wake, false, 1000, 2500);
        assert!(!plain.contains("bare"), "{plain}");
        assert_eq!(plain.matches('\n').count(), 1);
    }

    #[test]
    fn captures_without_speech_skip_the_decode_only_with_a_vad() {
        assert!(skip_decode(true, false));
        assert!(!skip_decode(true, true));
        assert!(!skip_decode(false, false));
        assert!(!skip_decode(false, true));
    }
}

#[cfg(test)]
mod helper_tests {
    use super::{db, lev, loose_bare_wake, pick_ack, wav_bytes, SR};

    #[test]
    fn edit_distance() {
        assert_eq!(lev("iris", "iris"), 0);
        assert_eq!(lev("iris", "iriss"), 1);
        assert_eq!(lev("", "abc"), 3);
    }

    #[test]
    fn loose_wake_only_for_short_utterances() {
        assert!(loose_bare_wake(&["iriss"]));
        assert!(!loose_bare_wake(&["iris", "is", "a", "name"]));
        assert!(!loose_bare_wake(&[]));
    }

    #[test]
    fn loose_wake_is_for_iris_only() {
        assert!(loose_bare_wake(&["iris"]));
        assert!(loose_bare_wake(&["hey", "irus"]));
        assert!(!loose_bare_wake(&["friday"]));
        assert!(!loose_bare_wake(&["hey", "friday"]));
        assert!(!loose_bare_wake(&["fryday"]));
        assert!(!loose_bare_wake(&["travis"]));
        assert!(!loose_bare_wake(&["davis"]));
        assert!(!loose_bare_wake(&["marvin"]));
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
        assert!(!heard("a playful playlist or two", 1.5));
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
                "louder", "quieter", "softer"
            ]
        );
    }
}

#[cfg(test)]
mod window_tests {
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
mod barge_tests {
    use super::barge_words;

    #[test]
    fn her_name_or_a_stop_word_interrupts() {
        for t in [
            "iris stop",
            "Iris",
            "wait wait",
            "Friday, stop",
            "Friday, tell me more about it",
            "Hey Friday",
            "friday",
            "Okay Friday what time is it",
            "stop",
            "hold on, cancel that",
            "that is enough",
            "pause",
            "quiet please",
            "Iris's turn",
        ] {
            assert!(barge_words(t), "{t:?} should interrupt");
        }
    }

    #[test]
    fn other_speech_does_not() {
        for t in [
            "and then she said the box was",
            "uh yeah",
            "okay so",
            "",
            "the quietest room in the stopwatch",
            "waiting for the bus",
            "here it is", // a WAKE sound-alike, but everyday TV speech
            "the irish pub on the corner",
            "see you friday",
            "Friday is the deadline for the report",
            "so friday night we went out",
            "the meeting moved to friday, i think",
            "fridays are busy",
        ] {
            assert!(!barge_words(t), "{t:?} must not interrupt");
        }
    }
}

#[cfg(test)]
mod strength_tests {
    use super::{wake_command, wake_match, wake_strength, WakeStrength};

    /// Every transcript the wake tests above expect to wake, with the strength it should have.
    const NAME: &[&str] = &[
        "Iris.",
        "Iris?",
        "Hey Iris.",
        "Hi Iris",
        "Hey, Iris?",
        "Okay, Iris.",
        "Iris, play some music.",
        "Okay Iris, set a timer for 10 minutes.",
        "Okay, but Iris, what time is it?",
        "Well, Iris is kind of difficult for you to catch on.",
        "Can you hear me, Iris?",
        "Iris's turn",
        "See you Friday, Iris.",
        "Iris, what is on for Friday?",
        "Alice, ask Iris to play some music.",
        "Here it is, Iris.",
        "Friday, pause the music.",
        "Hey Friday pause the music",
        "Okay Friday what time is it?",
        "Friday what time is it?",
        "Friday.",
        "Hey Friday",
    ];

    const WEAK: &[&str] = &[
        "It is.",
        "It is, what time is it?",
        "Yeah it is.",
        "Yeah, it is.",
        "Yeah it is",
        "Yeah it is, play some music.",
        "Aires",
        "Alice.",
        "Alice, play some songs for a moment, will you?",
        "Hey Alice, stop the music.",
        "Ires.",
        "Eris.",
        "Iras",
        "Here it is.",
        "Hey it is.",
        "Uh it is.",
        "Irish.",
        "Hey Irish, what time is it?",
        "I ris",
        "Eyeris",
        "Irus.",
        "Airis?",
        "Hey Irus.",
        "Iriss",
        "Ayris",
    ];

    #[test]
    fn her_name_and_the_friday_start_are_name_wakes() {
        for t in NAME {
            let m = wake_match(t).unwrap_or_else(|| panic!("{t:?} should wake"));
            assert_eq!(m.strength, WakeStrength::Name, "{t:?}");
            assert_eq!(wake_strength(t), WakeStrength::Name, "{t:?}");
        }
    }

    #[test]
    fn the_sound_alikes_the_loose_match_and_it_is_are_weak_wakes() {
        for t in WEAK {
            let m = wake_match(t).unwrap_or_else(|| panic!("{t:?} should wake"));
            assert_eq!(m.strength, WakeStrength::Weak, "{t:?}");
            assert_eq!(wake_strength(t), WakeStrength::Weak, "{t:?}");
        }
    }

    #[test]
    fn the_command_is_what_wake_command_returns() {
        for t in NAME.iter().chain(WEAK) {
            assert_eq!(wake_match(t).map(|m| m.command), wake_command(t), "{t:?}");
        }
    }

    #[test]
    fn what_does_not_wake_has_no_match() {
        for t in [
            "What time is it?",
            "Yeah it is the same.",
            "I mean, yeah, it is saying that.",
            "Yeah it is what it is.",
            "It is raining outside today.",
            "See you Friday.",
            "Friday is the deadline for the report.",
            "Travis",
            "Play some music.",
            "",
        ] {
            assert_eq!(wake_match(t), None, "{t:?}");
            assert_eq!(wake_command(t), None, "{t:?}");
        }
    }

    #[test]
    fn a_name_anywhere_outranks_a_sound_alike_at_the_start() {
        // "Alice" would be weak on its own; the word "Iris" makes the utterance a name wake
        let t = "Alice, tell Iris to stop the song.";
        assert_eq!(wake_strength(t), WakeStrength::Name);
        assert_eq!(
            wake_strength("Alice, tell her to stop the song."),
            WakeStrength::Weak
        );
    }

    #[test]
    fn the_words_are_labelled_for_the_event_lines() {
        assert_eq!(WakeStrength::Name.as_str(), "name");
        assert_eq!(WakeStrength::Weak.as_str(), "weak");
    }
}

#[cfg(test)]
mod kws_gate_tests {
    use super::{
        hit_in_window, route_utterance, route_utterance_kws, Decision, KwsGate, KwsHits, KwsMode,
        OpenSession, Route, RouteLimits, WakeStrength, Window, KWS_LEAD_S, KWS_TAIL_S,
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
            "Okay, but Iris, what time is it?",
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
