//! Which of his playlists a name means. The recogniser writes a short or odd name by its sound,
//! so a playlist is found by a score and not by equality (`match_playlist` of `iris_intents.py`).

use iris_core::seqmatch::ratio;
use unicode_normalization::char::is_combining_mark;
use unicode_normalization::UnicodeNormalization;

/// One of his playlists.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Playlist {
    pub name: String,
    pub uri: String,
}

/// The score a name needs, the lead it needs over the next, the lead among names that hold the
/// query as whole words, and what such a name scores at least.
const ACCEPT: f64 = 0.70;
const MARGIN: f64 = 0.05;
const TIGHT_MARGIN: f64 = 0.02;
const WHOLE_WORDS: f64 = 0.9;

const NUMBERS: [&str; 21] = [
    "zero",
    "one",
    "two",
    "three",
    "four",
    "five",
    "six",
    "seven",
    "eight",
    "nine",
    "ten",
    "eleven",
    "twelve",
    "thirteen",
    "fourteen",
    "fifteen",
    "sixteen",
    "seventeen",
    "eighteen",
    "nineteen",
    "twenty",
];
/// How the letters a to z are said.
const LETTERS: [&str; 26] = [
    "ay",
    "bee",
    "see",
    "dee",
    "ee",
    "ef",
    "jee",
    "aitch",
    "eye",
    "jay",
    "kay",
    "el",
    "em",
    "en",
    "oh",
    "pee",
    "cue",
    "ar",
    "es",
    "tee",
    "you",
    "vee",
    "doubleyou",
    "ex",
    "why",
    "zed",
];
/// Words that name nothing alone.
const NO_NAMES: [&str; 10] = [
    "a", "an", "the", "my", "some", "any", "one", "it", "this", "that",
];

/// `text` for comparing: lower-case letters and digits, no accents, number words as digits.
fn plain_name(text: &str) -> String {
    let plain: String = text
        .nfkd()
        .flat_map(char::to_lowercase)
        .filter(|c| !matches!(c, '\'' | '’') && !is_combining_mark(*c))
        .map(|c| match c {
            'a'..='z' | '0'..='9' => c,
            _ => ' ',
        })
        .collect();
    let words = plain.split_whitespace().map(|w| {
        let number = NUMBERS.iter().position(|n| *n == w);
        number.map_or_else(|| w.to_string(), |n| n.to_string())
    });
    words.collect::<Vec<_>>().join(" ")
}

/// A crude sound of `text`: one vowel for all, doubled letters once, like letters alike.
fn sound_key(text: &str) -> String {
    let letters: String = text.chars().filter(char::is_ascii_lowercase).collect();
    let mut out = String::new();
    for c in letters.replace("ph", "f").chars() {
        let c = if "aeiouy".contains(c) { 'a' } else { c };
        if !out.ends_with(c) {
            out.push(c);
        }
    }
    out.replace("ch", "c")
        .replace("ck", "k")
        .replace('c', "k")
        .replace('z', "s")
        .replace('w', "")
}

/// What a playlist may be said as: its name, and for an acronym its letters.
fn name_forms(name: &str) -> Vec<String> {
    let letters: String = name.nfkd().filter(char::is_ascii_alphabetic).collect();
    let lower = letters.to_ascii_lowercase();
    let mut forms = vec![plain_name(name)];
    let acronym = !lower.contains(['a', 'e', 'i', 'o', 'u'])
        || letters.chars().all(|c| c.is_ascii_uppercase());
    if (2..=5).contains(&letters.len()) && acronym {
        let said = lower.bytes().map(|b| LETTERS[usize::from(b - b'a')]);
        forms.push(said.collect::<Vec<_>>().join(" "));
        let spelled: Vec<String> = lower.chars().map(String::from).collect();
        forms.push(spelled.join(" "));
    }
    forms.retain(|f| !f.is_empty());
    forms
}

/// The runs of digits in `text`.
fn digits(text: &str) -> Vec<&str> {
    text.split(|c: char| !c.is_ascii_digit())
        .filter(|d| !d.is_empty())
        .collect()
}

/// How well the plain `query` says the playlist `name`, 0 to 1.
fn score(query: &str, name: &str) -> f64 {
    let flat = query.replace(' ', "");
    let plain = plain_name(name);
    if plain.replace(' ', "").len() < 2 {
        return f64::from(u8::from(query == plain));
    }
    if digits(query) != digits(&plain) {
        return 0.0; // "daily mix three" is not "Daily Mix 1"
    }
    let mut best: f64 = 0.0;
    for form in name_forms(name) {
        if query == form {
            return 1.0;
        }
        let bare = form.replace(' ', "");
        best = best.max(ratio(&flat, &bare));
        let (heard, said) = (sound_key(query), sound_key(&form));
        if !heard.is_empty() && !said.is_empty() {
            best = best.max(ratio(&heard, &said));
        }
        if format!(" {form} ").contains(&format!(" {query} ")) {
            let share = flat.len() as f64 / bare.len() as f64;
            best = best.max(WHOLE_WORDS + (1.0 - WHOLE_WORDS) * share);
        }
    }
    best
}

/// The playlist `query`, as heard, names, or `None` when none does for certain.
pub fn find<'a>(query: &str, playlists: &'a [Playlist]) -> Option<&'a Playlist> {
    let query = plain_name(query);
    if query.is_empty() || NO_NAMES.contains(&query.as_str()) {
        return None;
    }
    let mut scored: Vec<(f64, &Playlist)> = playlists
        .iter()
        .filter(|p| !p.name.is_empty())
        .map(|p| (score(&query, &p.name), p))
        .collect();
    scored.sort_by(|a, b| b.0.total_cmp(&a.0));
    let (best, first) = *scored.first()?;
    if query.replace(' ', "").len() < 2 {
        return (best >= 1.0).then_some(first);
    }
    if let Some(exact) = playlists.iter().find(|p| plain_name(&p.name) == query) {
        return Some(exact); // said exactly: no lead needed
    }
    let other = |p: &Playlist| plain_name(&p.name) != plain_name(&first.name);
    let next = scored.iter().skip(1).find(|(_, p)| other(p));
    let leads = next.is_none_or(|(next, _)| {
        let tight = best >= WHOLE_WORDS && *next >= WHOLE_WORDS && best < 1.0;
        best - next >= if tight { TIGHT_MARGIN } else { MARGIN }
    });
    (best >= ACCEPT && leads).then_some(first)
}
