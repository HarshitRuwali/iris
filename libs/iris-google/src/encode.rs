//! The three small encodings this crate needs, written out instead of pulled in as crates:
//! percent-encoding for query strings and form bodies, and base64 (URL-safe and standard
//! alphabets) for the PKCE challenge and for the `raw` field of a Gmail message.

const URL_ALPHABET: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_";

/// `text` with every byte outside the RFC 3986 unreserved set written as `%XX`. A space becomes
/// `%20`, which both query strings and `application/x-www-form-urlencoded` bodies accept.
pub fn pct_encode(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
    for byte in text.bytes() {
        if byte.is_ascii_alphanumeric() || matches!(byte, b'-' | b'.' | b'_' | b'~') {
            out.push(char::from(byte));
        } else {
            out.push_str(&format!("%{byte:02X}"));
        }
    }
    out
}

fn hex(byte: u8) -> Option<u8> {
    match byte {
        b'0'..=b'9' => Some(byte - b'0'),
        b'a'..=b'f' => Some(byte - b'a' + 10),
        b'A'..=b'F' => Some(byte - b'A' + 10),
        _ => None,
    }
}

/// `text` with `%XX` escapes resolved and `+` read as a space. `None` for a broken escape or
/// bytes that are not UTF-8.
pub fn pct_decode(text: &str) -> Option<String> {
    let bytes = text.as_bytes();
    let mut out = Vec::with_capacity(bytes.len());
    let mut at = 0;
    while let Some(&byte) = bytes.get(at) {
        match byte {
            b'%' => {
                let high = hex(*bytes.get(at + 1)?)?;
                let low = hex(*bytes.get(at + 2)?)?;
                out.push(high * 16 + low);
                at += 3;
            }
            b'+' => {
                out.push(b' ');
                at += 1;
            }
            other => {
                out.push(other);
                at += 1;
            }
        }
    }
    String::from_utf8(out).ok()
}

/// The `name=value` pairs of a query string (no leading `?`), decoded. A pair that does not
/// decode is left out.
pub fn parse_query(query: &str) -> Vec<(String, String)> {
    query
        .split('&')
        .filter(|pair| !pair.is_empty())
        .filter_map(|pair| {
            let (name, value) = pair.split_once('=').unwrap_or((pair, ""));
            Some((pct_decode(name)?, pct_decode(value)?))
        })
        .collect()
}

/// The value of the first pair named `name`.
pub fn query_get<'a>(pairs: &'a [(String, String)], name: &str) -> Option<&'a str> {
    pairs
        .iter()
        .find(|(key, _)| key == name)
        .map(|(_, value)| value.as_str())
}

/// URL-safe base64 without padding (RFC 4648 section 5).
pub fn base64url_encode(bytes: &[u8]) -> String {
    let mut out = String::with_capacity(bytes.len().div_ceil(3) * 4);
    for chunk in bytes.chunks(3) {
        let byte = |i: usize| u32::from(chunk.get(i).copied().unwrap_or(0));
        let n = (byte(0) << 16) | (byte(1) << 8) | byte(2);
        let sextets = [(n >> 18) & 63, (n >> 12) & 63, (n >> 6) & 63, n & 63];
        for sextet in sextets.iter().take(chunk.len() + 1) {
            out.extend(URL_ALPHABET.get(*sextet as usize).map(|c| char::from(*c)));
        }
    }
    out
}

/// Which alphabet a base64 character belongs to.
#[derive(Clone, Copy, PartialEq, Eq)]
enum Alphabet {
    /// Letters and digits: both alphabets.
    Both,
    /// `-` and `_`.
    Url,
    /// `+` and `/`.
    Standard,
}

/// The 6-bit value of a base64 character, and its alphabet.
fn sextet(byte: u8) -> Option<(u8, Alphabet)> {
    Some(match byte {
        b'A'..=b'Z' => (byte - b'A', Alphabet::Both),
        b'a'..=b'z' => (byte - b'a' + 26, Alphabet::Both),
        b'0'..=b'9' => (byte - b'0' + 52, Alphabet::Both),
        b'-' => (62, Alphabet::Url),
        b'_' => (63, Alphabet::Url),
        b'+' => (62, Alphabet::Standard),
        b'/' => (63, Alphabet::Standard),
        _ => return None,
    })
}

/// The sextets of `text` (white space ignored) and the number of `=` it ends with. `None` for a
/// character outside both alphabets, characters of both, or data after padding.
fn read_sextets(text: &str) -> Option<(Vec<u8>, usize)> {
    let (mut url, mut standard) = (false, false);
    let mut sextets = Vec::with_capacity(text.len());
    let mut padding = 0usize;
    for byte in text.bytes().filter(|b| !b.is_ascii_whitespace()) {
        if byte == b'=' {
            padding += 1;
            continue;
        }
        if padding > 0 {
            return None;
        }
        let (value, alphabet) = sextet(byte)?;
        url |= alphabet == Alphabet::Url;
        standard |= alphabet == Alphabet::Standard;
        sextets.push(value);
    }
    (!(url && standard)).then_some((sextets, padding))
}

/// The bytes that groups of up to four sextets stand for.
fn assemble(sextets: &[u8]) -> Vec<u8> {
    let mut out = Vec::with_capacity(sextets.len() / 4 * 3 + 2);
    for group in sextets.chunks(4) {
        let n = group
            .iter()
            .enumerate()
            .fold(0u32, |acc, (i, s)| acc | (u32::from(*s) << (18 - 6 * i)));
        for i in 0..group.len() - 1 {
            out.push((n >> (16 - 8 * i)) as u8);
        }
    }
    out
}

/// Decode base64 in either alphabet (`-_` or `+/`, not both in one text), with or without
/// trailing `=` padding, ignoring ASCII white space. `None` for anything else.
pub fn base64_decode(text: &str) -> Option<Vec<u8>> {
    let (sextets, padding) = read_sextets(text)?;
    if padding > 2 || sextets.len() % 4 == 1 {
        return None;
    }
    Some(assemble(&sextets))
}

#[cfg(test)]
mod tests {
    use super::{base64_decode, base64url_encode, parse_query, pct_decode, pct_encode, query_get};

    #[test]
    fn percent_encoding_keeps_unreserved_and_escapes_the_rest() {
        assert_eq!(pct_encode("aZ09-._~"), "aZ09-._~");
        assert_eq!(pct_encode("a b&c=d/é"), "a%20b%26c%3Dd%2F%C3%A9");
    }

    #[test]
    fn percent_decoding_reverses_it_and_rejects_broken_escapes() {
        assert_eq!(pct_decode("a%20b+c%C3%A9").as_deref(), Some("a b cé"));
        assert_eq!(pct_decode("%zz"), None);
        assert_eq!(pct_decode("%4"), None);
        assert_eq!(pct_decode("%FF"), None);
        for text in ["", "plain", "a b&c=d/é\u{1f600}", "100%"] {
            assert_eq!(pct_decode(&pct_encode(text)).as_deref(), Some(text));
        }
    }

    #[test]
    fn a_query_string_is_split_into_decoded_pairs() {
        let pairs = parse_query("code=4%2Fabc&state=x+y&flag&&empty=");
        assert_eq!(query_get(&pairs, "code"), Some("4/abc"));
        assert_eq!(query_get(&pairs, "state"), Some("x y"));
        assert_eq!(query_get(&pairs, "flag"), Some(""));
        assert_eq!(query_get(&pairs, "empty"), Some(""));
        assert_eq!(query_get(&pairs, "missing"), None);
    }

    #[test]
    fn base64url_matches_the_rfc_4648_vectors() {
        for (plain, coded) in [
            ("", ""),
            ("f", "Zg"),
            ("fo", "Zm8"),
            ("foo", "Zm9v"),
            ("foob", "Zm9vYg"),
            ("fooba", "Zm9vYmE"),
            ("foobar", "Zm9vYmFy"),
        ] {
            assert_eq!(base64url_encode(plain.as_bytes()), coded, "{plain}");
            assert_eq!(base64_decode(coded).as_deref(), Some(plain.as_bytes()));
        }
        assert_eq!(base64url_encode(&[0xfb, 0xff, 0xfe]), "-__-");
    }

    #[test]
    fn decoding_accepts_both_alphabets_padding_and_line_breaks() {
        assert_eq!(
            base64_decode("-__-").as_deref(),
            Some(&[0xfb, 0xff, 0xfe][..])
        );
        assert_eq!(
            base64_decode("+//+").as_deref(),
            Some(&[0xfb, 0xff, 0xfe][..])
        );
        assert_eq!(base64_decode("Zm9vYg==").as_deref(), Some(&b"foob"[..]));
        assert_eq!(base64_decode("Zm9v\r\nYg").as_deref(), Some(&b"foob"[..]));
    }

    #[test]
    fn decoding_rejects_mixed_alphabets_and_garbage() {
        for text in ["-+", "ab=c", "a", "Zm9v!", "====", "Zm9vYg==="] {
            assert_eq!(base64_decode(text), None, "{text}");
        }
    }

    #[test]
    fn every_byte_value_survives_a_round_trip() {
        let all: Vec<u8> = (0..=255).collect();
        assert_eq!(base64_decode(&base64url_encode(&all)), Some(all));
    }
}
