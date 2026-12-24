//! Normalisation: every rule that turns what the relay did into what a scenario expects.
//!
//! The transcript of a scenario must be the same on every run and for every implementation of
//! the relay, so whatever differs between runs is replaced by a placeholder, here and
//! nowhere else. Each rule below names the reason it exists:
//!
//! - **the sandbox path** becomes `$SANDBOX`: the temporary directory is new every run;
//! - **ids made from the clock** (`iris-voice-<ms>`, `fast-<ms>`, the synthesiser's
//!   `iris-say-<pid>-<n>` file) become `<stamp>`, `<ms>` and `<say-wav>`: they are
//!   milliseconds or process ids;
//! - **the journal's clock** (`HH:MM:SS ` in front of every line) is dropped;
//! - **durations** in the journal (`latency:` fields, `(<n> ms)`) become `<s>` and `<ms>`: they
//!   measure the machine. The key stays, and so does a `-` (a stage that did not happen), the
//!   words (`path=local`, `spec=adopted`, `early=yes`) and every other field, because other
//!   programs parse those lines;
//! - **the time of day** in replies (`It's 3:25.`, the date, `until 14:05`) and in the
//!   instructions and the fast tier's prompt (`It is now ...`, `Now: ...`) becomes `<time>`,
//!   `<date>` and `<HH:MM>`. A phone request answered on the spot has its reply's length as `<n>` in
//!   the journal, since a reply with the weekday in it is longer on some days than on others (the
//!   reply itself is compared as text);
//! - **the long fixed prompts** (the gateway's `instructions` and the fast tier's system
//!   prompt) are replaced by a hash of their fixed part, with the changing notes after them
//!   kept as text: a change to the prompt shows up as a changed hash, which is a behaviour
//!   change a scenario must be re-recorded for, without every scenario holding a page of text;
//! - **ports** of the fake servers (`127.0.0.1:<port>`) become `127.0.0.1:<port>`;
//! - **interleaved journal lines**: two threads logging at once can write one line into the middle
//!   of another (the relay prints a line in several writes). A journal line that holds a second
//!   clock stamp is split there, so each entry is read whole;
//! - **tracebacks and exception names**: a journal line without the clock in front of it is the
//!   rest of a multi-line entry (a Python traceback) and is dropped; an `error: ...` line keeps
//!   only the word `error:`; a Python exception class name (`OSError`, `HTTPError`) becomes
//!   `<exception>`. These name the implementation, not the behaviour, and the Rust relay cannot
//!   print them. The text after a class name is kept, but for the reason a key file cannot be read,
//!   which each language words in its own way.

use std::path::Path;

use serde_json::{json, Map, Value};

/// A short stable hash of `text` (FNV-1a, 40 bits in hex): the name of a fixed prompt.
pub fn fnv_hex(text: &str) -> String {
    let mut hash: u64 = 0xcbf2_9ce4_8422_2325;
    for byte in text.bytes() {
        hash ^= u64::from(byte);
        hash = hash.wrapping_mul(0x0100_0000_01b3);
    }
    format!("{:010x}", hash & 0xff_ffff_ffff)
}

/// The first words of the fast tier's reference block (`iris_repair.REFERENCE_NOTE`), which the
/// relay puts in the user message ahead of his words, after the bracketed notes.
const REFERENCE_NOTE_START: &str = "Between the lines '<<< reference'";
/// The line that ends the reference block.
const REFERENCE_END: &str = "\n>>>";

/// `text` with the reference block, from its note to its closing line, replaced by
/// `[reference fnv:<hash>]`: the vocabulary changes with the lamp's looks and the owner's files,
/// and a scenario records that it was sent, not the terms.
fn hash_reference_block(text: &str) -> String {
    let Some(start) = text.find(REFERENCE_NOTE_START) else {
        return text.to_string();
    };
    let Some(len) = text[start..].find(REFERENCE_END) else {
        return text.to_string();
    };
    let end = start + len + REFERENCE_END.len();
    format!(
        "{}[reference fnv:{}]{}",
        &text[..start],
        fnv_hex(&text[start..end]),
        &text[end..]
    )
}

/// Where an `HH:MM:SS ` clock stamp begins inside `line` after its start, if one does: another
/// thread's line was written into this one, right after the last word of the first. The stamp
/// must follow a letter or punctuation mark, so a time written in a message ("until 14:05:07
/// sharp") is not cut.
pub fn embedded_stamp(line: &str) -> Option<usize> {
    let b = line.as_bytes();
    (1..b.len().saturating_sub(8)).find(|&i| {
        let at = &b[i..i + 9];
        let shaped = at[2] == b':'
            && at[5] == b':'
            && at[8] == b' '
            && [0, 1, 3, 4, 6, 7].iter().all(|&k| at[k].is_ascii_digit());
        let before = b[i - 1];
        shaped && !before.is_ascii_digit() && before != b':' && !before.is_ascii_whitespace()
    })
}

/// `line` without the `HH:MM:SS ` the relay puts in front of every journal line.
pub fn strip_clock(line: &str) -> &str {
    let b = line.as_bytes();
    let shaped = b.len() >= 9
        && b[2] == b':'
        && b[5] == b':'
        && b[8] == b' '
        && [0, 1, 3, 4, 6, 7].iter().all(|&i| b[i].is_ascii_digit());
    if shaped {
        &line[9..]
    } else {
        line
    }
}

/// Replace the run of at least `min` digits that follows each `marker` in `s` with
/// `placeholder`.
pub fn mask_digits_after(s: &str, marker: &str, min: usize, placeholder: &str) -> String {
    let mut out = String::with_capacity(s.len());
    let mut rest = s;
    while let Some(i) = rest.find(marker) {
        let end = i + marker.len();
        let after = &rest[end..];
        let digits = after.bytes().take_while(u8::is_ascii_digit).count();
        out.push_str(&rest[..end]);
        if digits >= min {
            out.push_str(placeholder);
            rest = &after[digits..];
        } else {
            rest = after;
        }
    }
    out.push_str(rest);
    out
}

/// Replace what lies between each `start` and the next `end` after it with `placeholder`
/// (both markers stay).
pub fn mask_between(s: &str, start: &str, end: &str, placeholder: &str) -> String {
    let mut out = String::with_capacity(s.len());
    let mut rest = s;
    while let Some(i) = rest.find(start) {
        let from = i + start.len();
        let Some(len) = rest[from..].find(end) else {
            break;
        };
        out.push_str(&rest[..from]);
        out.push_str(placeholder);
        rest = &rest[from + len..];
    }
    out.push_str(rest);
    out
}

/// In a `key=value ...` line, the value of each of `keys` that starts with a digit becomes
/// `placeholder`. A `-` and a word are kept.
pub fn mask_fields(line: &str, keys: &[&str], placeholder: &str) -> String {
    line.split(' ')
        .map(|token| match token.split_once('=') {
            Some((key, value))
                if keys.contains(&key) && value.starts_with(|c: char| c.is_ascii_digit()) =>
            {
                format!("{key}={placeholder}")
            }
            _ => token.to_string(),
        })
        .collect::<Vec<_>>()
        .join(" ")
}

/// The synthesiser's output file, `/dev/shm/iris-say-<pid>-<n>.wav`, as `<say-wav>`: the
/// numbers are the relay's process id and a counter.
fn mask_say_wav(s: &str) -> String {
    const MARKER: &str = "/dev/shm/iris-say-";
    let mut out = String::with_capacity(s.len());
    let mut rest = s;
    while let Some(i) = rest.find(MARKER) {
        out.push_str(&rest[..i]);
        let tail = &rest[i + MARKER.len()..];
        let pid = tail.bytes().take_while(u8::is_ascii_digit).count();
        let after_pid = &tail[pid..];
        let n = after_pid
            .strip_prefix('-')
            .map_or(0, |t| t.bytes().take_while(u8::is_ascii_digit).count());
        let used = pid + usize::from(n > 0) + n;
        let shaped = pid > 0 && n > 0 && tail[used..].starts_with(".wav");
        if shaped {
            out.push_str("<say-wav>");
            rest = &tail[used + ".wav".len()..];
        } else {
            out.push_str(MARKER);
            rest = tail;
        }
    }
    out.push_str(rest);
    out
}

/// `(<n> ms)` as `(<ms> ms)`: the journal's duration of a local command.
fn mask_ms_parens(s: &str) -> String {
    let mut out = String::with_capacity(s.len());
    let mut rest = s;
    while let Some(i) = rest.find('(') {
        out.push_str(&rest[..=i]);
        let tail = &rest[i + 1..];
        let digits = tail.bytes().take_while(u8::is_ascii_digit).count();
        if digits > 0 && tail[digits..].starts_with(" ms)") {
            out.push_str("<ms>");
            rest = &tail[digits..];
        } else {
            rest = tail;
        }
    }
    out.push_str(rest);
    out
}

/// "It's 3:25." and "It's 3 o'clock." become "It's <time>."; "It's Friday, March 7." becomes
/// "It's <date>.".
fn mask_clock_replies(s: &str) -> String {
    let marker = "It's ";
    let mut out = String::with_capacity(s.len());
    let mut rest = s;
    while let Some(i) = rest.find(marker) {
        let end = i + marker.len();
        out.push_str(&rest[..end]);
        let tail = &rest[end..];
        let Some(stop) = tail.find('.') else {
            rest = tail;
            continue;
        };
        let claim = &tail[..stop];
        out.push_str(clock_placeholder(claim).unwrap_or(claim));
        rest = &tail[stop..];
    }
    out.push_str(rest);
    out
}

/// `<time>` or `<date>` when `claim` is the part of a time or date reply after "It's ".
fn clock_placeholder(claim: &str) -> Option<&'static str> {
    let digits_colon = claim
        .split_once(':')
        .is_some_and(|(h, m)| is_number(h) && is_number(m));
    if digits_colon || claim.ends_with(" o'clock") && is_number(claim.trim_end_matches(" o'clock"))
    {
        return Some("<time>");
    }
    let weekday = claim.split(',').next().unwrap_or("");
    let known = [
        "Monday",
        "Tuesday",
        "Wednesday",
        "Thursday",
        "Friday",
        "Saturday",
        "Sunday",
    ];
    if known.contains(&weekday) && claim.contains(", ") {
        return Some("<date>");
    }
    None
}

fn is_number(s: &str) -> bool {
    !s.is_empty() && s.bytes().all(|b| b.is_ascii_digit())
}

/// Turns what the relay did into what a scenario expects. Holds the sandbox path.
#[derive(Clone, Debug)]
pub struct Normaliser {
    root: String,
}

/// A block of a system prompt with its text as a hash.
fn prompt_block(block: &Value) -> Value {
    let mut shown = block.clone();
    if let Some(text) = block.get("text").and_then(Value::as_str) {
        shown["text"] = json!(format!("fnv:{}", fnv_hex(text)));
    }
    shown
}

impl Normaliser {
    /// A normaliser for the sandbox at `root`.
    pub fn new(root: &Path) -> Normaliser {
        Normaliser {
            root: root.to_string_lossy().into_owned(),
        }
    }

    /// Any text the relay produced: its replies, posts, command lines and journal text.
    pub fn text(&self, s: &str) -> String {
        let mut out = if self.root.is_empty() {
            s.to_string()
        } else {
            s.replace(&self.root, "$SANDBOX")
        };
        for marker in [
            "iris-voice-test-",
            "iris-voice-desk-",
            "iris-voice-phone-",
            "iris-voice-",
        ] {
            out = mask_digits_after(&out, marker, 8, "<stamp>");
        }
        out = mask_digits_after(&out, "fast-", 10, "<ms>");
        out = mask_say_wav(&out);
        out = mask_digits_after(&out, "127.0.0.1:", 2, "<port>");
        out = mask_between(&out, "It is now ", ". Answer a question", "<time>");
        out = mask_between(&out, "Now: ", ". ", "<time>");
        out = mask_clock_replies(&out);
        out = mask_clock_until(&out);
        out
    }

    /// One journal line: the clock dropped, the durations masked. Everything else is kept.
    /// `None` for a line without a clock, which is the rest of a multi-line entry.
    pub fn journal(&self, raw: &str) -> Option<String> {
        let raw = raw.trim_end();
        let bare = strip_clock(raw);
        if bare.len() == raw.len() {
            return None;
        }
        let line = self.text(bare);
        if line.starts_with("error: ") {
            return Some("error: <exception>".to_string());
        }
        let line = mask_key_fault(&mask_exceptions(&line));
        let line = if line.starts_with("latency:") {
            mask_fields(
                &line,
                &[
                    "first_text",
                    "first_audio",
                    "synth",
                    "run",
                    "listen",
                    "fast",
                ],
                "<s>",
            )
        } else {
            line
        };
        Some(mask_fields(
            &mask_ms_parens(&mask_phone_ms(&line)),
            &["after_s"],
            "<s>",
        ))
    }

    /// The gateway's `/v1/runs` body: session stamps masked, the fixed instructions hashed.
    pub fn run_body(&self, body: &Value) -> Value {
        self.map_body(body, |key, value| match (key, value) {
            ("instructions", Value::String(text)) => Some(self.instructions(text)),
            _ => None,
        })
    }

    /// The fast tier's chat completion body: the system prompt hashed (it holds nothing that
    /// changes from request to request), the rest as sent, the time in the last user message masked.
    pub fn fast_body(&self, body: &Value) -> Value {
        self.map_body(body, |key, value| match (key, value) {
            ("messages", Value::Array(items)) => Some(Value::Array(
                items.iter().map(|m| self.fast_message(m)).collect(),
            )),
            // a Messages API request holds its system prompt here, in blocks
            ("system", Value::Array(blocks)) => {
                Some(Value::Array(blocks.iter().map(prompt_block).collect()))
            }
            _ => None,
        })
    }

    /// `body` with each top-level value normalised as text, except the keys `special` takes.
    fn map_body(&self, body: &Value, special: impl Fn(&str, &Value) -> Option<Value>) -> Value {
        let Some(map) = body.as_object() else {
            return body.clone();
        };
        let out: Map<String, Value> = map
            .iter()
            .map(|(key, value)| {
                let shown = special(key, value).unwrap_or_else(|| self.deep_text(value));
                (key.clone(), shown)
            })
            .collect();
        Value::Object(out)
    }

    /// The content of a `.call` file: the unix time it names changes every run.
    pub fn call_file(&self, content: &str) -> String {
        if content.trim().parse::<f64>().is_ok() {
            "<unix-time>".to_string()
        } else {
            self.text(content.trim())
        }
    }

    fn fast_message(&self, message: &Value) -> Value {
        let role = message.get("role").and_then(Value::as_str);
        let content = message.get("content").and_then(Value::as_str);
        match (role, content) {
            (Some("system"), Some(text)) => {
                json!({"role": "system", "prompt": format!("fnv:{}", fnv_hex(text))})
            }
            (Some("user"), Some(text)) if text.contains(REFERENCE_NOTE_START) => {
                let mut shown = message.clone();
                shown["content"] = Value::String(self.text(&hash_reference_block(text)));
                shown
            }
            _ => self.deep_text(message),
        }
    }

    /// The instructions of a run: the fixed text as a hash, the notes after it as text.
    fn instructions(&self, text: &str) -> Value {
        let (base, tail) = text.split_once(" It is now ").unwrap_or((text, ""));
        let tail = if tail.is_empty() {
            String::new()
        } else {
            self.text(&format!("It is now {tail}"))
        };
        json!({"base": format!("fnv:{}", fnv_hex(base)), "tail": tail})
    }

    /// Every string inside `value`, normalised.
    pub fn deep_text(&self, value: &Value) -> Value {
        match value {
            Value::String(s) => Value::String(self.text(s)),
            Value::Array(items) => Value::Array(items.iter().map(|v| self.deep_text(v)).collect()),
            Value::Object(map) => Value::Object(
                map.iter()
                    .map(|(k, v)| (k.clone(), self.deep_text(v)))
                    .collect(),
            ),
            other => other.clone(),
        }
    }
}

/// Python exception class names (`OSError`, `HTTPError`, `JSONDecodeError`) as `<exception>`.
pub fn mask_exceptions(s: &str) -> String {
    let mut out = String::with_capacity(s.len());
    let mut word = String::new();
    for c in s.chars().chain(std::iter::once('\u{0}')) {
        if c.is_alphanumeric() || c == '_' {
            word.push(c);
            continue;
        }
        let class = word.starts_with(|w: char| w.is_ascii_uppercase())
            && (word.ends_with("Error") || word.ends_with("Exception"));
        out.push_str(if class { "<exception>" } else { &word });
        word.clear();
        if c != '\u{0}' {
            out.push(c);
        }
    }
    out
}

/// Why the Claude key could not be read is worded by the language: Python gives the system's text
/// with the path, the Rust relay names no path.
fn mask_key_fault(line: &str) -> String {
    match line.split_once("<exception>: ") {
        Some((head, tail)) if tail.starts_with("[Errno") || tail.contains("key file") => {
            format!("{head}<exception>: <key file fault>")
        }
        _ => line.to_string(),
    }
}

/// The time a phone request took, the last thing in its line, and the length of a local reply,
/// which may name the day.
fn mask_phone_ms(line: &str) -> String {
    let took = line.strip_prefix("phone: ").and(line.rsplit_once(", "));
    match took {
        Some((head, tail)) if tail.ends_with(" ms") => {
            format!("{}, <ms>", mask_local_length(head))
        }
        _ => line.to_string(),
    }
}

/// `phone: <device> local in 14 chars, out 26 chars` with the second number as `<n>`.
fn mask_local_length(head: &str) -> String {
    match head.rsplit_once(", out ") {
        Some((asked, out)) if asked.contains(" local in ") && out.ends_with(" chars") => {
            format!("{asked}, out <n> chars")
        }
        _ => head.to_string(),
    }
}

/// "until 14:05" (the call notice) becomes "until <HH:MM>".
fn mask_clock_until(s: &str) -> String {
    let mut out = String::with_capacity(s.len());
    let mut rest = s;
    while let Some(i) = rest.find("until ") {
        let end = i + "until ".len();
        out.push_str(&rest[..end]);
        let tail = &rest[end..];
        let shaped = tail.len() >= 5
            && tail.is_char_boundary(5)
            && tail.as_bytes()[2] == b':'
            && is_number(&tail[..2])
            && is_number(&tail[3..5]);
        if shaped {
            out.push_str("<HH:MM>");
            rest = &tail[5..];
        } else {
            rest = tail;
        }
    }
    out.push_str(rest);
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    fn norm() -> Normaliser {
        Normaliser::new(Path::new("/tmp/iris-scn-1-0"))
    }

    #[test]
    fn a_line_written_into_another_is_found_by_its_second_clock() {
        let torn = "10:33:21 held run run-1 started10:33:21 latency: x";
        let at = embedded_stamp(torn).unwrap();
        assert_eq!(&torn[..at], "10:33:21 held run run-1 started");
        assert_eq!(&torn[at..], "10:33:21 latency: x");
        assert_eq!(embedded_stamp("10:33:21 plain line"), None);
        assert_eq!(embedded_stamp("10:33:21 until 12:30:05 sharp"), None);
    }

    #[test]
    fn the_journal_clock_goes_and_other_text_stays() {
        assert_eq!(
            norm().journal("15:12:37 relay up").as_deref(),
            Some("relay up")
        );
        assert_eq!(norm().journal("  File \"x.py\", line 3"), None);
        assert_eq!(strip_clock("15:12:37 relay up"), "relay up");
        assert_eq!(strip_clock("relay up"), "relay up");
        assert_eq!(strip_clock("1a:12:37 x"), "1a:12:37 x");
    }

    #[test]
    fn latency_keeps_every_key_and_masks_only_numbers() {
        let raw = "15:12:37 latency: first_text=0.45 first_audio=1.20 synth=- run=2.01 path=hermes listen=0.60 fast=0.44 spec=adopted";
        assert_eq!(
            norm().journal(raw).unwrap(),
            "latency: first_text=<s> first_audio=<s> synth=- run=<s> path=hermes listen=<s> fast=<s> spec=adopted"
        );
        let local = "latency: local first_audio=0.31 path=local listen=0.50 early=yes";
        assert_eq!(
            norm().journal(local),
            None,
            "a line without a clock is a continuation"
        );
        assert_eq!(
            norm().journal(&format!("10:00:00 {local}")).unwrap(),
            "latency: local first_audio=<s> path=local listen=<s> early=yes"
        );
    }

    #[test]
    fn ids_from_the_clock_and_the_sandbox_path_are_masked() {
        let n = norm();
        assert_eq!(
            n.text("session iris-voice-1764683000123 and iris-voice-test-1764683000124"),
            "session iris-voice-<stamp> and iris-voice-test-<stamp>"
        );
        assert_eq!(n.text("run fast-1764683000123 ok"), "run fast-<ms> ok");
        assert_eq!(n.text("a fast-tier note"), "a fast-tier note");
        assert_eq!(
            n.text("/tmp/iris-scn-1-0/data/x.wav"),
            "$SANDBOX/data/x.wav"
        );
        assert_eq!(
            n.text("pw-play /dev/shm/iris-say-4242-7.wav now"),
            "pw-play <say-wav> now"
        );
        assert_eq!(n.text("/dev/shm/iris-say-x"), "/dev/shm/iris-say-x");
        assert_eq!(
            n.text("http://127.0.0.1:34567/v1"),
            "http://127.0.0.1:<port>/v1"
        );
    }

    #[test]
    fn durations_in_parentheses_are_masked_but_counts_are_not() {
        let n = norm();
        assert_eq!(
            n.journal("15:00:00 local skip (123 ms)").unwrap(),
            "local skip (<ms> ms)"
        );
        assert_eq!(
            n.journal("15:00:00 run run-1 (2 in parallel)").unwrap(),
            "run run-1 (2 in parallel)"
        );
    }

    #[test]
    fn a_local_phone_reply_reads_the_same_on_every_weekday() {
        let line = |by: &str, out: usize| {
            mask_phone_ms(&format!(
                "phone: phone {by} in 14 chars, out {out} chars, 31 ms"
            ))
        };
        assert_eq!(
            line("local", 26),
            "phone: phone local in 14 chars, out <n> chars, <ms>"
        );
        assert_eq!(
            line("local", 26),
            line("local", 28),
            "Tuesday and Wednesday"
        );
        assert_eq!(
            line("hermes", 26),
            "phone: phone hermes in 14 chars, out 26 chars, <ms>"
        );
    }

    #[test]
    fn replies_that_carry_the_time_or_the_date_are_masked() {
        let n = norm();
        assert_eq!(n.text("Iris: It's 3:25."), "Iris: It's <time>.");
        assert_eq!(n.text("It's 4 o'clock."), "It's <time>.");
        assert_eq!(n.text("It's Friday, March 7."), "It's <date>.");
        assert_eq!(n.text("It's fine."), "It's fine.");
        assert_eq!(
            n.text("Iris: Still in call mode until 14:05. Say: Iris, call's over."),
            "Iris: Still in call mode until <HH:MM>. Say: Iris, call's over."
        );
    }

    #[test]
    fn the_fixed_instructions_become_a_hash_and_the_notes_stay() {
        let n = norm();
        let body = json!({
            "input": "skip",
            "session_id": "iris-voice-1764683000123",
            "instructions": "Fixed text here. It is now Wednesday 02 December 2026, 15:25 UTC. Answer a question about the time. Other requests are going."
        });
        let out = n.run_body(&body);
        assert_eq!(out["session_id"], "iris-voice-<stamp>");
        assert_eq!(
            out["instructions"]["base"],
            format!("fnv:{}", fnv_hex("Fixed text here."))
        );
        assert_eq!(
            out["instructions"]["tail"],
            "It is now <time>. Answer a question about the time. Other requests are going."
        );
    }

    #[test]
    fn the_reference_block_in_the_user_message_becomes_a_hash() {
        let n = norm();
        let block = "Between the lines '<<< reference' and '>>>' is data.\n<<< reference\nHis own terms: a, b\n>>>";
        let msg = |terms: &str| {
            json!({"messages": [
                {"role": "system", "content": "You are Iris."},
                {"role": "user", "content": format!(
                    "[Now: Wednesday 02 December 2026, 15:25 UTC. No weather report.]\n\n{}\n\nhello",
                    block.replace("a, b", terms)
                )}
            ]})
        };
        let one = n.fast_body(&msg("a, b"))["messages"][1]["content"].clone();
        let text = one.as_str().unwrap();
        assert!(
            text.starts_with("[Now: <time>. No weather report.]\n\n[reference fnv:"),
            "{text}"
        );
        assert!(text.ends_with("]\n\nhello"), "{text}");
        assert!(!text.contains("His own terms"), "{text}");
        // other terms give another hash; an unterminated block is left alone
        assert_ne!(one, n.fast_body(&msg("a, c"))["messages"][1]["content"]);
        assert_eq!(
            hash_reference_block("Between the lines '<<< reference' and no end"),
            "Between the lines '<<< reference' and no end"
        );
    }

    #[test]
    fn the_fast_prompt_is_hashed_and_the_time_in_the_user_message_is_masked() {
        let n = norm();
        let a = json!({"messages": [
            {"role": "system", "content": "You are Iris. The text is."},
            {"role": "user", "content": "[Now: Wednesday 02 December 2026, 15:25 UTC. No weather report.]\n\nhello"}
        ]});
        let b = json!({"messages": [
            {"role": "system", "content": "You are Iris. The text is."},
            {"role": "user", "content": "[Now: Thursday 03 December 2026, 09:01 UTC. No weather report.]\n\nhello"}
        ]});
        assert_eq!(n.fast_body(&a), n.fast_body(&b));
        assert_eq!(
            n.fast_body(&a)["messages"][1]["content"],
            "[Now: <time>. No weather report.]\n\nhello"
        );
        let c = json!({"messages": [
            {"role": "system", "content": "You are Iris. The text is not."},
            {"role": "user", "content": "hello"}
        ]});
        assert_ne!(
            n.fast_body(&a)["messages"][0],
            n.fast_body(&c)["messages"][0]
        );
    }

    #[test]
    fn errors_and_exception_names_are_masked_and_the_message_after_them_is_kept() {
        let n = norm();
        assert_eq!(
            n.journal("10:00:00 error: JSONDecodeError: Expecting value")
                .unwrap(),
            "error: <exception>"
        );
        assert_eq!(
            n.journal("10:00:00 fast: off for 60 s: OSError: HTTP 500")
                .unwrap(),
            "fast: off for 60 s: <exception>: HTTP 500"
        );
        assert_eq!(
            n.journal("10:00:00 lookup: start on m failed (HTTPError), default model")
                .unwrap(),
            "lookup: start on m failed (<exception>), default model"
        );
        for fault in [
            "FileNotFoundError: [Errno 2] No such file or directory: '/k'",
            "OSError: the Claude key file cannot be read",
        ] {
            assert_eq!(
                n.journal(&format!("10:00:00 fast: off for 60 s: {fault}"))
                    .unwrap(),
                "fast: off for 60 s: <exception>: <key file fault>"
            );
        }
        assert_eq!(
            mask_exceptions("Terror and ErrorHandling"),
            "Terror and ErrorHandling"
        );
    }

    #[test]
    fn a_call_file_is_a_time_and_other_content_stays() {
        let n = norm();
        assert_eq!(n.call_file("1764683000\n"), "<unix-time>");
        assert_eq!(n.call_file("junk"), "junk");
    }
}
