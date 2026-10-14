//! Pure logic for `iris-listen`: wake phrase matching, WAV encoding, the
//! acknowledgement clip picker and the end-of-utterance and dispatch decisions. Nothing here touches the audio stack, so it is unit
//! tested; the audio pipeline lives in `main.rs`.

/// Sample rate of the PCM stream and of every WAV written, in Hz.
pub const SR: i32 = 16000;

/// Wake phrases as Parakeet writes them for Harshit's voice ("Hey Iris" often comes out
/// as "here it is" or "uh it is"). Leading fillers are skipped first.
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

/// Words skipped in front of a wake phrase, and never counted as real words when
/// deciding whether Harshit is talking over Iris.
pub const FILLER: &[&str] = &["okay", "ok", "so", "um", "hmm", "and"];

/// Extra sounds that are not words worth interrupting Iris for (barge-in check).
pub const BARGE_FILLER: &[&str] = &["uh", "mm", "yeah", "ah", "oh", "right"];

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

/// A short utterance (the name said on its own, then a pause) that is spelled close to
/// "iris", "hey iris" or "hi iris" counts as a bare wake. Only for 1 to 3 words, so a
/// normal sentence never wakes by loose spelling; a false hit costs one "Yes?".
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
    [("iris", 2), ("heyiris", 2), ("hiiris", 2)]
        .iter()
        .any(|(t, max)| lev(&joined, t) <= *max)
}

/// Match a transcript against the wake phrases. `None` when it does not start with one;
/// `Some("")` for a bare wake phrase; otherwise the command after it, with the original
/// casing and punctuation.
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
    let norm: String = text
        .to_lowercase()
        .chars()
        .map(|c| {
            if c.is_alphanumeric() || c == '\'' {
                c
            } else {
                ' '
            }
        })
        .collect();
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
    if words.iter().any(|w| *w == "iris" || *w == "iris's") {
        return Some(text.trim().to_string());
    }
    None
}

/// True when a partial transcript holds at least one word that is not filler, i.e. he is
/// really talking and not just coughing or saying "uh".
pub fn has_real_words(partial: &str) -> bool {
    partial
        .split(|ch: char| !ch.is_alphanumeric())
        .filter(|w| !w.is_empty())
        .any(|w| !FILLER.contains(&w) && !BARGE_FILLER.contains(&w))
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

/// How a session came to be open; the relay refuses side-effecting local commands on
/// `Armed` sessions, which can be nothing but background audio.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Origin {
    /// An utterance in the session held a wake phrase.
    Wake,
    /// Opened by speech in the follow window that came after a wake or follow session.
    Follow,
    /// Opened only because the relay's answer window was open.
    Armed,
}

impl Origin {
    /// The word written to the spool JSON and the SESSION event line.
    pub fn as_str(self) -> &'static str {
        match self {
            Origin::Wake => "wake",
            Origin::Follow => "follow",
            Origin::Armed => "armed",
        }
    }
}

/// The origin of a session: `woke` when any utterance had a wake phrase, else `follow`
/// when it was opened by speech inside a follow window, else `armed`.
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
    use super::wake_command;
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
    }

    #[test]
    fn spool_json_keeps_the_old_fields_and_adds_origin() {
        assert_eq!(
            spool_body("play \"it\"", "17.wav", Origin::Armed),
            "{\"text\":\"play \\\"it\\\"\",\"audio\":\"17.wav\",\"origin\":\"armed\"}\n"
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
    use super::{db, has_real_words, lev, loose_bare_wake, pick_ack, wav_bytes, SR};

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
    fn filler_is_not_real_speech() {
        assert!(!has_real_words("uh yeah"));
        assert!(!has_real_words("okay so"));
        assert!(!has_real_words(""));
        assert!(has_real_words("stop the music"));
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
