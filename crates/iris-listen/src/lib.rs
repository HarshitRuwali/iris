//! Pure logic for `iris-listen`: wake phrase matching, the routing of a transcribed
//! utterance (wake, follow-up, lone media command, ignored), the follow and answer window,
//! barge-in words, WAV encoding, the acknowledgement clip picker and the end-of-utterance
//! and dispatch decisions. Nothing here touches the audio stack, so it is unit tested; the
//! audio pipeline lives in `main.rs`.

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

/// Match a transcript against the wake phrases. `None` when it does not start with one (and
/// does not hold her name "Iris"); `Some("")` for a bare wake phrase; otherwise the command
/// after it, with the original casing and punctuation. "Friday" counts only at the start of
/// the utterance, under the rule in [`friday_wake`].
pub fn wake_command(text: &str) -> Option<String> {
    // his slow "Iris" transcribes as "It is"; accept it only alone or before a comma,
    // so ordinary sentences starting "It is ..." do not wake
    let t = text.trim();
    let tl = t.to_lowercase();
    let bare = tl.trim_end_matches(|c: char| !c.is_alphanumeric());
    if bare == "it is" {
        return Some(String::new());
    }
    if let Some(rest) = tl.strip_prefix("it is,") {
        return Some(t[t.len() - rest.len()..].trim().to_string());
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

/// The JSON body of a spooled session (one line, newline-terminated).
pub fn spool_body(text: &str, audio: &str, origin: Origin) -> String {
    format!(
        "{{\"text\":{text:?},\"audio\":{audio:?},\"origin\":\"{}\"}}\n",
        origin.as_str()
    )
}

/// The window in which speech needs no wake word: a follow window opened by a wake phrase,
/// or an answer window opened by the relay. Only those two open or extend it; a follow-up
/// does not, or background speech would keep it open forever. The relay's `.arm` never turns
/// a window that is already open into an answer window ([`Window::arm`]). It starts closed.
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
/// never a follow-up. `started_at` is the audio time at which the utterance began.
pub fn route_utterance(
    text: &str,
    audio_s: f64,
    started_at: f64,
    window: &Window,
    open: Option<OpenSession>,
    limits: &RouteLimits,
) -> Route {
    match wake_command(text) {
        Some(cmd) if !cmd.is_empty() => Route::WakeCommand(cmd),
        Some(_) => Route::BareWake,
        None => route_without_wake(text, audio_s, started_at, window, open, limits),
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

#[cfg(test)]
mod wake_tests {
    use super::{friday_wake, wake_command};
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
    use super::{session_origin, skip_decode, spool_body, Origin};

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
            spool_body("play \"it\"", "17.wav", Origin::Armed),
            "{\"text\":\"play \\\"it\\\"\",\"audio\":\"17.wav\",\"origin\":\"armed\"}\n"
        );
        assert_eq!(
            spool_body("stop the song", "18.wav", Origin::Heard),
            "{\"text\":\"stop the song\",\"audio\":\"18.wav\",\"origin\":\"heard\"}\n"
        );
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
