//! Refuse to store secrets and sensitive text (`guard.py`). No switch turns it off.

use crate::{Error, Result};
use fancy_regex::Regex;
use iris_core::text::is_space;
use std::borrow::Cow;
use std::sync::LazyLock;

const PRIVATE_ORIGINS: [&str; 3] = ["mail", "gmail", "calendar"];
const MAX_SCAN_CHARS: usize = 200_000;

fn compile(pattern: &str) -> Regex {
    Regex::new(pattern).expect("a constant pattern")
}

static TOKENS: LazyLock<Regex> = LazyLock::new(|| {
    compile(concat!(
        r"(?i)-----BEGIN [A-Z ]*PRIVATE KEY-----",
        r"|\b(?:sk-[A-Za-z0-9_-]{16,}|ghp_[A-Za-z0-9]{20,}|github_pat_\w{20,}|xox[abprs]-[\w-]{10,}",
        r"|AKIA[0-9A-Z]{16}|AIza[\w-]{30,}|eyJ[\w-]{10,}\.[\w-]{10,}\.[\w-]{5,})",
        r"|\bbearer\s+[A-Za-z0-9._~+/=-]{20,}"
    ))
});
static ASSIGNED: LazyLock<Regex> = LazyLock::new(|| {
    compile(concat!(
        r"(?i)\b(?:password|passwd|passphrase|secret|api[_ -]?key|access[_ -]?key|token|credentials?)s?\b",
        r"\s*(?:is|are|=|:)\s*\S{4,}"
    ))
});
static OPAQUE: LazyLock<Regex> =
    LazyLock::new(|| compile(r"(?<![\p{L}\p{N}_/.-])[A-Za-z0-9+/]{40,}={0,2}(?![\p{L}\p{N}_/.-])"));
static OTP: LazyLock<Regex> = LazyLock::new(|| {
    compile(concat!(
        r"(?i)\b(?:otp|one[- ]?time (?:password|code|pin)|(?:verification|security|login|sign[- ]?in) code",
        r"|passcode)\b\D{0,40}\b\d{4,8}\b",
        r"|\b\d{4,8}\b\D{0,20}\b(?:is|as) your\b\D{0,30}\b(?:code|otp|pin|passcode)\b",
        r"|(?<!zip )(?<!postal )(?<!area )(?<!pin )\bcode\b\s*(?:is|:|=|-)\s*\d{4,8}\b"
    ))
});
static CARD: LazyLock<Regex> =
    LazyLock::new(|| compile(r"(?<![\d-])(?:\d[ -]?){12,18}\d(?![\d-])"));
static IBAN: LazyLock<Regex> = LazyLock::new(|| compile(r"\b[A-Z]{2}\d{2}(?: ?[A-Z0-9]){11,30}\b"));
static PAN: LazyLock<Regex> = LazyLock::new(|| compile(r"\b[A-Z]{5}[0-9]{4}[A-Z]\b"));
static AADHAAR: LazyLock<Regex> =
    LazyLock::new(|| compile(r"(?<![\d-])[2-9]\d{3}[ -]\d{4}[ -]\d{4}(?![\d-])"));
static SSN: LazyLock<Regex> = LazyLock::new(|| {
    compile(r"(?<![\d-])(?!000|666|9\d\d)\d{3}-(?!00)\d{2}-(?!0000)\d{4}(?![\d-])")
});

static LETTER_OR_DIGIT: LazyLock<regex::Regex> =
    LazyLock::new(|| regex::Regex::new(r"[\p{L}\p{Nd}]").expect("a constant pattern"));
static NUMBER: LazyLock<regex::Regex> =
    LazyLock::new(|| regex::Regex::new(r"\p{N}").expect("a constant pattern"));
static DECIMAL: LazyLock<regex::Regex> =
    LazyLock::new(|| regex::Regex::new(r"\d").expect("a constant pattern"));

fn is(class: &regex::Regex, c: char) -> bool {
    class.is_match(c.encode_utf8(&mut [0; 4]))
}

/// Python's `[^\W_]`: a letter or a number. A vowel sign or a joiner is not one.
pub(crate) fn py_alnum(c: char) -> bool {
    if c.is_ascii() {
        c.is_ascii_alphanumeric()
    } else {
        is(&LETTER_OR_DIGIT, c) || is(&NUMBER, c)
    }
}

/// The text with every character outside ASCII put in the class Python's `re` has it in. This
/// engine counts combining marks and joiners as part of a word, so `\b` would miss a keyword
/// or a secret that one touches. The patterns name ASCII characters only.
fn as_python_reads(text: &str) -> Cow<'_, str> {
    if text.is_ascii() {
        return Cow::Borrowed(text);
    }
    Cow::Owned(
        text.chars()
            .map(|c| match c {
                c if c.is_ascii() => c,
                c if is(&LETTER_OR_DIGIT, c) => c,
                // A number that is no digit, such as a superscript: part of a word.
                c if is(&NUMBER, c) => 'é',
                _ => '\u{fffd}',
            })
            .collect(),
    )
}

/// Python's IGNORECASE also reads the dotted and the dotless I of Turkish as `i`; the rules
/// that ignore case are given the text with them replaced.
fn fold(text: &str) -> Cow<'_, str> {
    if text.contains(['\u{130}', '\u{131}']) {
        Cow::Owned(text.replace(['\u{130}', '\u{131}'], "i"))
    } else {
        Cow::Borrowed(text)
    }
}

/// The value of a letter or digit in base 36, a digit of any script included, as `int(c, 36)`.
fn value(c: char) -> Option<u32> {
    c.to_digit(36).or_else(|| {
        // The digits of a script are ten in a row from its zero.
        is(&DECIMAL, c).then(|| {
            let before = (0..c as u32)
                .rev()
                .take_while(|p| char::from_u32(*p).is_some_and(|p| is(&DECIMAL, p)));
            before.count() as u32 % 10
        })
    })
}

/// A search that gives up (the backtracking limit) is an error, never a clean text.
fn found(pattern: &Regex, text: &str) -> std::result::Result<bool, ()> {
    pattern.is_match(text).map_err(drop)
}

/// The text of every match of `pattern`.
fn matches<'a>(pattern: &Regex, text: &'a str) -> std::result::Result<Vec<&'a str>, ()> {
    pattern
        .find_iter(text)
        .map(|m| m.map(|m| m.as_str()).map_err(drop))
        .collect()
}

fn luhn(digits: &[u32]) -> bool {
    let total: u32 = digits
        .iter()
        .rev()
        .enumerate()
        .map(|(i, &d)| match i % 2 {
            1 if d > 4 => d * 2 - 9,
            1 => d * 2,
            _ => d,
        })
        .sum();
    total.is_multiple_of(10)
}

fn card(text: &str) -> std::result::Result<bool, ()> {
    Ok(matches(&CARD, text)?.iter().any(|m| {
        let digits: Vec<u32> = m.chars().filter_map(value).collect();
        (13..=19).contains(&digits.len()) && luhn(&digits)
    }))
}

fn iban(text: &str) -> std::result::Result<bool, ()> {
    Ok(matches(&IBAN, text)?.iter().any(|m| {
        let raw: Vec<char> = m.chars().filter(|c| *c != ' ').collect();
        if !(15..=34).contains(&raw.len()) {
            return false;
        }
        // The number is taken mod 97 digit by digit: it is far too long for an integer.
        let rest = raw[4..]
            .iter()
            .chain(&raw[..4])
            .filter_map(|&c| value(c))
            .fold(0u32, |r, v| (r * if v > 9 { 100 } else { 10 } + v) % 97);
        rest == 1
    }))
}

/// A long run of letters and digits with no words in it: a key, a hash or a token.
fn opaque(text: &str) -> std::result::Result<bool, ()> {
    Ok(matches(&OPAQUE, text)?.iter().any(|run| {
        run.chars().any(|c| c.is_ascii_digit()) && run.chars().any(|c| c.is_ascii_alphabetic())
    }))
}

type Rule = fn(&str) -> std::result::Result<bool, ()>;

/// The rules in the order they are tried.
const RULES: [(&str, Rule); 5] = [
    ("secret", |t| {
        let folded = fold(t);
        Ok(found(&TOKENS, &folded)? || found(&ASSIGNED, &folded)? || opaque(t)?)
    }),
    ("otp", |t| found(&OTP, &fold(t))),
    ("card", card),
    ("bank", iban),
    ("government_id", |t| {
        Ok(found(&PAN, t)? || found(&AADHAAR, t)? || found(&SSN, t)?)
    }),
];

fn category(flat: &str) -> std::result::Result<Option<&'static str>, ()> {
    for (name, rule) in RULES {
        if rule(flat)? {
            return Ok(Some(name));
        }
    }
    Ok(None)
}

/// The category of the first rule that fires, or `None` for ordinary text.
pub fn check(text: &str) -> Option<&'static str> {
    if text.chars().count() > MAX_SCAN_CHARS {
        return Some("unscannable");
    }
    let flat: Vec<&str> = text.split(is_space).filter(|w| !w.is_empty()).collect();
    category(&as_python_reads(&flat.join(" "))).unwrap_or(Some("unscannable"))
}

pub fn assert_clean(texts: &[&str]) -> Result<()> {
    texts
        .iter()
        .find_map(|t| check(t))
        .map_or(Ok(()), |c| Err(Error::Sensitive(c)))
}

/// The text itself, or a marker naming the category when it is sensitive.
pub fn redact(text: &str) -> String {
    check(text).map_or_else(|| text.to_owned(), |c| format!("[withheld: {c}]"))
}

/// True for an episode from a mail or calendar skill: it stays on this machine.
pub fn private_origin(names: &[String]) -> bool {
    names.iter().filter(|n| !n.is_empty()).any(|name| {
        let low = name.to_lowercase();
        let low = low.strip_prefix("skill:").unwrap_or(&low);
        PRIVATE_ORIGINS.iter().any(|p| low.starts_with(p))
    })
}

#[cfg(test)]
mod tests {
    use super::{check, private_origin, redact};

    #[test]
    fn each_category_is_found_and_ordinary_text_is_not() {
        for (text, want) in [
            ("the token is abcd1234", Some("secret")),
            (concat!("AKIA", "ABCDEFGHIJKLMNOP"), Some("secret")),
            (&"a1".repeat(25), Some("secret")),
            (&"ab".repeat(25), None),
            ("your OTP is 482913", Some("otp")),
            ("code: 4821", Some("otp")),
            ("zip code: 4821", None),
            ("4111 1111 1111 1111", Some("card")),
            // Not a card, but the first twelve digits are shaped like an Aadhaar number.
            ("4111 1111 1111 1112", Some("government_id")),
            ("1111 1111 1111 1112", None),
            ("GB82 WEST 1234 5698 7654 32", Some("bank")),
            ("ABCDE1234F", Some("government_id")),
            ("123-45-6789", Some("government_id")),
            ("666-45-6789", None),
            ("the lamp is warm at 9", None),
            (&"x ".repeat(100_001), Some("unscannable")),
        ] {
            assert_eq!(check(text), want, "{text:.60}");
        }
        // Vowel signs and joiners end a word, and digits of any script are digits.
        for (text, want) in [
            ("कीtoken is abcd1234", "secret"),
            ("मेरीpassword: hunter22", "secret"),
            ("a\u{200d}token is abcd1234", "secret"),
            ("one-t\u{131}me code 4821", "otp"),
            ("T\u{130}ME ONE-T\u{130}ME PIN 4821", "otp"),
            ("code: 4821ी", "otp"),
            ("ABCDE1234Fी", "government_id"),
            ("४१११ ११११ ११११ ११११", "card"),
            ("GB८२ WEST 1234 5698 7654 32", "bank"),
        ] {
            assert_eq!(check(text), Some(want), "{text}");
        }
        assert_eq!(redact("otp 1234"), "[withheld: otp]");
        assert!(private_origin(&["skill:Gmail".into()]));
        assert!(!private_origin(&["voice".into(), String::new()]));
    }
}
