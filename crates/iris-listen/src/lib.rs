//! Pure logic for `iris-listen`: wake phrase matching, WAV encoding and the
//! acknowledgement clip picker. Nothing here touches the audio stack, so it is unit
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
