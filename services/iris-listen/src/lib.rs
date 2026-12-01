//! Pure logic for `iris-listen`: wake phrase matching, the routing of a transcribed
//! utterance (wake, follow-up, lone media command, ignored), the follow and answer window,
//! barge-in words, WAV encoding, the acknowledgement clip picker, the end-of-utterance
//! and dispatch decisions, the running noise floor and the digital-silence watch. Nothing
//! here touches the audio stack, so it is unit tested; the audio pipeline lives in `main.rs`.

pub mod duck;
pub mod intents;
pub mod room;
pub use intents::{bare_opener, closable_prefix, live_prefix, match_intent, relay_intent, Intent};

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

/// Whether call mode is on: [`call_until`] has an end time.
pub fn call_active(contents: Option<&str>, now_s: f64) -> bool {
    call_until(contents, now_s).is_some()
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
/// the words do not matter, see `intents.rs`).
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
        Route::Heard => false,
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

/// Other ways the recogniser writes what the short clips say.
const ACK_VARIANTS: [&str; 6] = ["Mm hmm", "Mhm", "Hmm", "Hm", "Mm", "Um"];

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
    "search", "put", "mute", "unmute", "volume", "please", "lamp", "brighten",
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

/// How a wake session was woken, for the relay: the strength of the wake match and how busy
/// the room was just before it ([`room::Busy`]).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct WakeInfo {
    /// `name` or `weak`.
    pub strength: WakeStrength,
    /// Utterances without a wake phrase that ended in the `WAKE_BUSY_S` before the wake.
    pub busy: u32,
    /// Of those, the ones with words in them. Not spooled: it decides whether the wake keeps
    /// missed captures and ducks the music ([`WakeInfo::over_other_talk`]).
    pub spoken: u32,
}

impl WakeInfo {
    /// The info of a wake with `busy` utterances before it, none of them known to have words.
    /// A match with no strength (it cannot happen for a wake route) counts as weak.
    pub fn of(strength: Option<WakeStrength>, busy: u32) -> WakeInfo {
        WakeInfo {
            strength: strength.unwrap_or(WakeStrength::Weak),
            busy,
            spoken: 0,
        }
    }

    /// The same, with `spoken` of the `busy` utterances holding words.
    pub fn with_spoken(self, spoken: u32) -> WakeInfo {
        WakeInfo { spoken, ..self }
    }

    /// The info of a session that has seen one more wake, `new`, after `prev`: the first
    /// wake's counts stay (they are what the room was like when the session opened), and a
    /// name wake outranks a weak one, so a "yeah it is" followed by "Iris, ..." is a name wake.
    pub fn merged(prev: Option<WakeInfo>, new: WakeInfo) -> WakeInfo {
        match prev {
            None => new,
            Some(p) => WakeInfo {
                strength: if p.strength == WakeStrength::Name {
                    WakeStrength::Name
                } else {
                    new.strength
                },
                ..p
            },
        }
    }

    /// Whether this is a weak wake with other people talking ([`room::NOISY_WAKE_MIN`] or more
    /// utterances with words in them just before it): most likely the TV or a call, which the
    /// relay drops. Such a wake keeps no missed captures and does not turn the music down. His
    /// own failed tries are empty captures and never count, and a name wake is never over other
    /// talk.
    pub fn over_other_talk(&self) -> bool {
        self.strength == WakeStrength::Weak && self.spoken >= room::NOISY_WAKE_MIN
    }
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
/// after `bare`, with `EARLY` on or off; the keys are left out for the other origins.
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
        .map(|w| format!(",\"wake\":\"{}\",\"busy\":{}", w.strength.as_str(), w.busy))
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
/// [`bare_opener`]); text that could still grow into one ([`closable_prefix`]) is kept;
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

/// [`early_decision`] on the text alone; `settled`: the partial is fresh and the confirming
/// silence has come.
fn decide_text(command: &str, settled: bool) -> EarlyAction {
    match match_intent(command) {
        Some(i) if settled && i.closable() && !bare_opener(command) => EarlyAction::Close(i),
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
            ("Friday lamp on", "lamp on"),
            ("Friday turn off the lights", "turn off the lights"),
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
    fn a_session_is_never_heard() {
        for (woke, follow) in [(true, true), (true, false), (false, true), (false, false)] {
            assert_ne!(session_origin(woke, follow), Origin::Heard);
        }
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
        // "play the song" is play_music for the relay; the free ones are the named ones
        assert_eq!(
            closes_on(&decide("play the song", 9, true)),
            Some("play_music")
        );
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

    #[test]
    fn call_mode_is_on_only_for_a_finite_time_in_the_future() {
        assert!(call_active(Some("1000.5\n"), 999.0));
        assert!(call_active(Some(" 1000 "), 999.9));
        assert!(!call_active(Some("1000"), 1000.0), "the end itself is past");
        assert!(!call_active(Some("1000"), 1001.0), "past");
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
            assert!(!call_active(Some(bad), 10.0), "{bad:?}");
        }
        assert!(!call_active(None, 10.0), "no file");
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
