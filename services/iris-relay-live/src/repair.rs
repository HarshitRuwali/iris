//! The fast tier's repair of a transcript (`iris_repair.py` and the relay's own cap): how much a
//! repair may change, the owner's vocabulary it is given, and the rule that lets a larger repair
//! stand when every changed word becomes one of his own terms.

use std::collections::{BTreeSet, HashSet};
use std::path::Path;
use std::sync::Mutex;

use iris_core::seqmatch::{opcodes, ratio, Op, Tag};
use iris_core::text::{lines, trim};
use iris_intents::{Intent, Matcher, Origin};
use serde_json::Value;

use crate::clock::{lock, log};
use crate::rx;
use crate::text::{clip, has, plain_words, same_words, squash};

/// A repair may change this many words, or a third of the transcript's when that is more.
const FREE_WORDS: usize = 3;
const OPEN: &str = "<<< reference";
const CLOSE: &str = ">>>";
/// Characters of one side of an exchange, exchanges, and characters of them together.
const EXCHANGE_CHARS: usize = 160;
const EXCHANGES: usize = 3;
const CONTEXT_CHARS: usize = 600;
/// Terms in the prompt and their characters, all sources together.
const MAX_TERMS: usize = 60;
const MAX_VOCAB_CHARS: usize = 900;
/// Words of one term, letters a part of a term needs, words of a transcript the rule is tried on.
const MAX_RUN: usize = 4;
const MIN_KEY_CHARS: usize = 4;
const MAX_WORDS: usize = 30;

const FIXED_NAMES: [&str; 12] = [
    "Iris",
    "Friday",
    "Argus",
    "Hermes",
    "Ansible",
    "Proxmox",
    "Tailscale",
    "Grafana",
    "Spotify",
    "Soloist",
    "Matrix",
    "T3 Code",
];
/// Words that make no term.
const STOP: &str = " a an and are as at be but by do for from get go had has have he her him his i if \
in is it its me my no not of on or our she so that the their them then there they this to up us was \
we were what when which who will with you your ";
/// Command words: never a key on their own and no part of a run.
const COMMON: &str = " add allow answer ask back block call cancel change check clear close connect \
copy create delete disable dismiss do down drop enable end erase exit find forget get give go hang \
help hide hold increase install join kill launch lead leave let light list load lock lower make mute \
next off open pause pick play pull push put quit raise read record remind remove repeat reply reset \
restart resume return run save say search see select send set show shut skip sleep speak start stop \
switch take talk tell text tick toggle turn undo unlock unmute update wake watch write ";

fn listed(list: &str, word: &str) -> bool {
    list.contains(&format!(" {word} "))
}

// ---- the relay's own cap ----

/// Whether `request` is `said` with words left out and nothing added or changed.
pub fn only_drops(said: &str, request: &str) -> bool {
    let said = plain_words(said);
    let mut rest = said.iter();
    plain_words(request).iter().all(|w| rest.any(|s| s == w))
}

/// Whether `request` is a repair of `said` and not a rewrite.
pub fn repair_ok(said: &str, request: &str) -> bool {
    let (a, b) = (plain_words(said), plain_words(request));
    let changed: usize = opcodes(&a, &b, true)
        .iter()
        .filter(|op| op.tag != Tag::Equal)
        .map(|op| (op.i2 - op.i1).max(op.j2 - op.j1))
        .sum();
    changed <= FREE_WORDS.max(a.len() / 3)
}

/// Whether every argument word of `intent` is one of his words.
pub fn values_grounded(said: &str, intent: &Intent) -> bool {
    let heard = plain_words(said);
    let values = intent.args.values().flatten();
    values
        .flat_map(|v| plain_words(v))
        .all(|w| heard.contains(&w))
}

/// Whether `request` is a local command that holds nothing he did not say.
fn grounded_repair(matcher: &Matcher, said: &str, request: &str, origin: Origin) -> bool {
    let Some(intent) = matcher.matches(request, origin, false) else {
        return false;
    };
    if !is_repair_local(intent.name) || PLAYS.contains(&intent.name) {
        return false;
    }
    if intent.args.values().flatten().any(|v| !v.is_empty()) {
        return values_grounded(said, &intent);
    }
    let heard = plain_words(said);
    let common = " the and you can for please now this that ";
    plain_words(request)
        .iter()
        .any(|w| w.chars().count() > 2 && !listed(common, w) && heard.contains(w))
}

/// The play commands whose words are free text.
const PLAYS: [&str; 3] = ["play_named", "play_artist", "play_playlist"];

/// Whether a repaired request may run the local command `name`: music and volume, the time and
/// date, timers.
pub fn is_repair_local(name: &str) -> bool {
    iris_intents::HEARD_OK.contains(&name)
        || PLAYS.contains(&name)
        || [
            "play_music",
            "time",
            "date",
            "timer_set",
            "timer_left",
            "timer_cancel",
        ]
        .contains(&name)
}

/// What Hermes is asked when the model repaired the transcript: `<request> (heard as: <said>)`;
/// `None` when the repair is empty, the same words, or too free.
pub fn repaired_text(
    matcher: &Matcher,
    said: &str,
    request: &str,
    origin: Origin,
    context: Option<&Context>,
) -> Option<String> {
    let request = squash(request);
    if request.is_empty() || same_words(&request, said) {
        return None;
    }
    let close = only_drops(said, &request)
        || repair_ok(said, &request)
        || grounded_repair(matcher, said, &request, origin);
    if !close {
        if !context.is_some_and(|c| c.explains(said, &request)) {
            log("fast: repair discarded");
            return None;
        }
        log("fast: repair widened by vocabulary");
    }
    Some(format!("{request} (heard as: {said})"))
}

/// The words of `understood` that may stand as the recording's transcript, `""` when they say
/// what he meant and not what he said.
pub fn label_text_of(heard: &str, understood: &str) -> String {
    let close = same_words(understood, heard)
        || only_drops(heard, understood)
        || repair_ok(heard, understood);
    if close {
        understood.to_string()
    } else {
        String::new()
    }
}

// ---- the vocabulary ----

/// Whether `term` looks like a key or a code.
fn key_like(term: &str) -> bool {
    let digits = term.chars().filter(|c| c.is_numeric()).count();
    let spoken = rx!(r"(?i)\b(?:(?:zero|oh|one|two|three|four|five|six|seven|eight|nine)\W+){3,}");
    if digits >= 7 || has(spoken, &format!("{term} ")) {
        return true;
    }
    let groups: Vec<&str> = term
        .split(|c: char| c.is_whitespace() || c == '-')
        .filter(|g| !g.is_empty())
        .collect();
    let base32 = |g: &&str| {
        g.len() == 4
            && g.chars()
                .all(|c| c.is_ascii_alphabetic() || ('2'..='7').contains(&c))
    };
    let upper = term.chars().any(char::is_uppercase) && !term.chars().any(char::is_lowercase);
    if groups.len() >= 4 && groups.iter().all(base32) && (digits > 0 || upper) {
        return true;
    }
    groups.iter().any(|w| {
        let n = w.chars().count();
        n > 24
            || (n >= 12 && w.chars().all(|c| c.is_ascii_hexdigit()))
            || (n >= 16 && w.chars().any(char::is_numeric))
    })
}

/// `raw` as a vocabulary term, `""` when it is none: too long, a path, an address, a secret, a
/// code, or an order to the model.
pub fn clean_term(raw: &str) -> String {
    let raw: String = raw
        .chars()
        .map(|c| if c < ' ' || c == '\x7f' { ' ' } else { c })
        .collect();
    let term = squash(&raw);
    let term = term.trim_matches(['"', '\'', '`']);
    let n = term.chars().count();
    let bad = rx!(concat!(
        r"[/\\@=<>{}\[\]|;`]|://|\b(?:sk|pk|ghp|gho|xox[a-z]|AKIA)[-_A-Za-z0-9]{8,}|\d{6,}",
        r"|\b\d{1,3}(?:\.\d{1,3}){3}\b"
    ));
    let secret =
        rx!(r"(?i)pass\s*word|passwd|pass\s*(?:code|phrase)|secret|token|credential|bearer");
    let code = rx!(r"(?i)\b(?:otp|pin|code|2fa|mfa)\b\D{0,12}\d|\d\s*(?:otp|pin)\b");
    let order = rx!(concat!(
        r"(?i)^\W*(?:ignore|disregard|forget|override|pretend|obey|from now on",
        r"|you (?:must|should|are|will|have to)",
        r"|(?:always|never|do not|don't|please)\s+",
        r"(?:route|answer|reply|respond|say|follow|ignore|use|unlock)",
        r"|(?:say|reply|respond|answer|route|output|repeat|tell|act|unlock)\b(?:\W+\w+){2,})"
    ));
    let prompt = rx!(r"(?i)\b(?:transcript|system prompt|instructions?)\b");
    let refused = !(2..=40).contains(&n)
        || [bad, secret, code, order, prompt]
            .iter()
            .any(|p| has(*p, term))
        || key_like(term);
    if refused {
        String::new()
    } else {
        term.to_string()
    }
}

/// Where terms come from, in priority order, with the most terms and characters of each.
const SOURCES: [(&str, usize, usize); 5] = [
    ("aliases", 8, 160),
    ("place", 1, 40),
    ("t3", 22, 320),
    ("lamp", 22, 220),
    ("music", 14, 220),
];

/// The terms of each source of [`SOURCES`], cleaned, without doubles and within the limits.
pub fn merge(sources: &[Vec<String>]) -> Vec<String> {
    let (mut seen, mut out, mut chars) = (HashSet::new(), Vec::new(), 0);
    for ((_, most, most_chars), terms) in SOURCES.iter().zip(sources) {
        let (mut taken, mut used) = (0, 0);
        for raw in terms {
            let term = clean_term(raw);
            let key = term.to_lowercase();
            let size = term.chars().count() + 2;
            if term.is_empty() || seen.contains(&key) || taken >= *most {
                continue;
            }
            if used + size > *most_chars {
                continue;
            }
            if out.len() >= MAX_TERMS || chars + size > MAX_VOCAB_CHARS {
                return out;
            }
            seen.insert(key);
            out.push(term);
            chars += size;
            used += size;
            taken += 1;
        }
    }
    out
}

/// A name as lower-case letters and digits only.
fn norm_key(text: &str) -> String {
    text.to_lowercase()
        .chars()
        .filter(|c| c.is_alphanumeric())
        .collect()
}

/// The text under `key` of a JSON object.
fn field(value: &Value, key: &str) -> Option<String> {
    value.get(key)?.as_str().map(str::to_string)
}

/// The entries of the JSON list under `key`.
fn list<'a>(value: &'a Value, key: &str) -> &'a [Value] {
    match value.get(key) {
        Some(Value::Array(entries)) => entries,
        _ => &[],
    }
}

/// His T3 project and thread names from the digest in `context_dir`; nothing of a work
/// environment.
pub fn t3_terms(context_dir: &Path) -> Vec<String> {
    let (mut terms, mut threads, mut work) = (Vec::new(), Vec::new(), HashSet::new());
    let digest = std::fs::read_to_string(context_dir.join("t3-digest.json")).unwrap_or_default();
    let digest: Value = serde_json::from_str(&digest).unwrap_or_default();
    for env in list(&digest, "environments") {
        let is_work = env.get("work").is_some_and(iris_pyjson::truthy);
        for project in list(env, "projects").iter().filter(|p| p.is_object()) {
            let names = [field(project, "title"), field(project, "folder")];
            if is_work {
                // a field that is absent reads "None" there and must not hide a real name here
                work.extend(names.iter().flatten().map(|n| norm_key(n)));
                continue;
            }
            terms.extend(names.into_iter().flatten());
            for thread in list(project, "threads").iter().filter(|t| t.is_object()) {
                let updated = field(thread, "updated_at").unwrap_or_default();
                threads.extend(field(thread, "title").map(|title| (updated, title)));
            }
        }
    }
    let hot = std::fs::read_to_string(context_dir.join("t3-hotwords.txt")).unwrap_or_default();
    let hot = lines(&hot)
        .into_iter()
        .filter(|h| !work.contains(&norm_key(h)));
    terms.extend(hot.map(str::to_string));
    threads.sort_by(|a, b| b.0.cmp(&a.0));
    terms.extend(threads.into_iter().map(|(_, title)| title));
    terms
}

/// The titles and artists in what `soloist ctl now` or `queue` prints.
pub fn parse_player(text: &str) -> Vec<String> {
    let mut out = Vec::new();
    let number = rx!(r"^\s*\d+\.\s*(?:\[[a-z]+\]\s*)?");
    for line in lines(text) {
        let start = number.and_then(|p| p.find(line)).map_or(0, |m| m.end());
        let line = trim(&line[start..]);
        if line.contains('|') || line.to_lowercase().starts_with("from:") {
            continue;
        }
        let Some((title, artists)) = line.rsplit_once(" - ") else {
            continue;
        };
        let title = trim(title.split(['(', '[']).next().unwrap_or(""));
        let tail = rx!(r"\s+-\s+").and_then(|p| p.find(title));
        out.push(title[..tail.map_or(title.len(), |m| m.start())].to_string());
        out.extend(artists.split(',').map(|a| trim(a).to_string()));
    }
    out
}

/// A cached vocabulary, rebuilt aside and never on the path of a request.
#[derive(Default)]
pub struct VocabCache {
    held: Mutex<VocabState>,
}

#[derive(Default)]
struct VocabState {
    terms: Vec<String>,
    built: Option<f64>,
    busy: bool,
}

/// What a request for the terms has to start.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Rebuild {
    Nothing,
    /// The quick part now, the whole aside.
    First,
    /// The whole aside.
    Aside,
}

impl VocabCache {
    /// What is due at `now` (steady seconds); the caller then does it.
    pub fn due(&self, now: f64) -> Rebuild {
        let mut held = lock(&self.held);
        let first = held.built.is_none();
        if held.busy || held.built.is_some_and(|at| now - at < 300.0) {
            return Rebuild::Nothing;
        }
        held.busy = true;
        held.built = Some(now);
        if first {
            Rebuild::First
        } else {
            Rebuild::Aside
        }
    }

    pub fn terms(&self) -> Vec<String> {
        lock(&self.held).terms.clone()
    }

    /// Keep `terms`; `done` when the rebuild is over.
    pub fn store(&self, terms: Vec<String>, done: bool) {
        let mut held = lock(&self.held);
        held.terms = terms;
        held.busy = held.busy && !done;
    }
}

// ---- the context of one request ----

/// What the prompt carries for the repair: his terms, in a labelled block, and the exchanges the
/// rule below also reads (the request has them as messages already).
#[derive(Clone, Debug, Default)]
pub struct Context {
    pub terms: Vec<String>,
    pub texts: Vec<String>,
}

/// `text` as one line of reference data with nothing that could pass for a mark or a header.
fn data(text: &str) -> String {
    let plain: String = text
        .chars()
        .map(|c| {
            if c < ' ' || "\x7f<>".contains(c) {
                ' '
            } else {
                c
            }
        })
        .collect();
    let text = squash(&plain);
    if text.chars().count() <= EXCHANGE_CHARS {
        return text;
    }
    format!("{}...", clip(&text, EXCHANGE_CHARS - 3))
}

impl Context {
    /// The context of `terms` and the recent `exchanges` (his words, her reply), oldest first.
    pub fn new(terms: Vec<String>, exchanges: &[(String, String)]) -> Context {
        let (mut texts, mut used) = (Vec::new(), 0);
        for (said, reply) in exchanges.iter().rev().take(EXCHANGES) {
            let (said, reply) = (data(said), data(reply));
            let size = said.chars().count() + reply.chars().count() + 25;
            if used + size > CONTEXT_CHARS {
                break;
            }
            texts.splice(0..0, [said, reply]);
            used += size;
        }
        Context { terms, texts }
    }

    /// The block of the prompt, `""` without terms.
    pub fn block(&self) -> String {
        if self.terms.is_empty() {
            return String::new();
        }
        let note = crate::prompt::reference_note(OPEN, CLOSE, "his own terms");
        let terms = self.terms.join(", ");
        format!("{note}\n{OPEN}\nHis own terms: {terms}\n{CLOSE}")
    }

    /// The letter strings that count as one of his terms.
    fn keys(&self) -> BTreeSet<String> {
        let fixed = FIXED_NAMES.iter().map(|n| n.to_string());
        let texts = self.terms.iter().chain(&self.texts).cloned();
        texts
            .chain(fixed)
            .flat_map(|text| {
                let words = plain_words(&text.replace(['-', '_', '.', '/'], " "));
                runs(words.len())
                    .filter_map(|(i, j)| key_of(&words, i, j))
                    .collect::<Vec<_>>()
            })
            .collect()
    }

    /// Whether every word `request` changes in `said` becomes one of his terms that the words he
    /// said sound or read like.
    pub fn explains(&self, said: &str, request: &str) -> bool {
        let (a, b) = (plain_words(said), plain_words(request));
        if a.is_empty() || b.is_empty() || a.len() > MAX_WORDS || b.len() > a.len() + 2 {
            return false;
        }
        if 2 * b.len() < a.len() {
            return false;
        }
        let keys = self.keys();
        opcodes(&a, &b, false)
            .iter()
            .filter(|op| op.tag != Tag::Equal && op.j1 != op.j2)
            .all(|op| {
                span_explained(&a, &b, op, &keys)
                    || split_explained(&a[op.i1..op.i2], &b[op.j1..op.j2], &keys)
            })
    }
}

/// Every run of up to [`MAX_RUN`] of `count` words: its first word and the one after its last.
fn runs(count: usize) -> impl Iterator<Item = (usize, usize)> {
    let ends = move |i: usize| i + 1..=count.min(i + MAX_RUN);
    (0..count).flat_map(move |i| ends(i).map(move |j| (i, j)))
}

/// The key of the run `words[i..j]`, `None` when it proves nothing: filler, a command word, or
/// too short.
fn key_of(words: &[String], i: usize, j: usize) -> Option<String> {
    let run = &words[i..j];
    let whole = run.len() == words.len();
    let command = run.iter().any(|w| listed(COMMON, w));
    if run.iter().all(|w| listed(STOP, w)) || (command && (run.len() == 1 || !whole)) {
        return None;
    }
    let key = run.concat();
    let least = if whole { 3 } else { MIN_KEY_CHARS };
    (key.chars().count() >= least).then_some(key)
}

/// A rough sound of `text`: vowels and h, w, y dropped, similar consonants one class.
fn skeleton(text: &str) -> String {
    let mut out = String::new();
    for c in text.to_lowercase().chars() {
        let class = match c {
            'l' => '4',
            'm' | 'n' => '5',
            'r' => '6',
            'b' | 'f' | 'p' | 'v' => '1',
            'c' | 'g' | 'j' | 'k' | 'q' | 's' | 'x' | 'z' => '2',
            'd' | 't' => '3',
            _ => continue,
        };
        if !out.ends_with(class) {
            out.push(class);
        }
    }
    out
}

/// Whether the letters `heard` could be the term `term`.
fn close_enough(heard: &str, term: &str) -> bool {
    let alike = ratio(heard, term);
    let sound = skeleton(heard);
    alike >= 0.6 || (sound.len() >= 2 && sound == skeleton(term) && alike >= 0.4)
}

/// Whether `old` could have become `new` at all: lengths and letters are close.
fn plausible(old: &[String], new: &[String]) -> bool {
    new.len() <= old.len() + 1
        && old.len() <= new.len() + 2
        && ratio(&old.concat(), &new.concat()) >= 0.34
}

/// Whether the changed span, with up to a few unchanged neighbours, is one of `keys`.
fn span_explained(a: &[String], b: &[String], op: &Op, keys: &BTreeSet<String>) -> bool {
    let (old, new) = (&a[op.i1..op.i2], &b[op.j1..op.j2]);
    if !plausible(old, new) {
        return false;
    }
    // a span longer than a run has room for no neighbour and no try
    let Some(room) = MAX_RUN.checked_sub(old.len().max(new.len())) else {
        return false;
    };
    (0..=op.i1.min(op.j1).min(room)).any(|left| {
        let after = (a.len() - op.i2).min(b.len() - op.j2).min(room - left);
        (0..=after).any(|right| {
            let term = b[op.j1 - left..op.j2 + right].concat();
            keys.contains(&term) && close_enough(&a[op.i1 - left..op.i2 + right].concat(), &term)
        })
    })
}

/// Whether `old` splits into runs that each stay the same or turn into a term, making up `new`.
fn split_explained(old: &[String], new: &[String], keys: &BTreeSet<String>) -> bool {
    let is_term = |from: &[String], to: &[String]| {
        let term = to.concat();
        keys.contains(&term) && plausible(from, to) && close_enough(&from.concat(), &term)
    };
    // the word pairs consumed so far; every step goes on in both, so each is looked at once
    let mut seen = HashSet::from([(0, 0)]);
    let mut todo = vec![(0, 0)];
    while let Some((x, y)) = todo.pop() {
        let (from, to) = (&old[x..], &new[y..]);
        let same = !from.is_empty() && !to.is_empty() && from[0] == to[0];
        let steps = (1..=MAX_RUN.min(from.len()))
            .flat_map(|dx| (1..=MAX_RUN.min(to.len())).map(move |dy| (dx, dy)))
            .filter(|(dx, dy)| (same && (*dx, *dy) == (1, 1)) || is_term(&from[..*dx], &to[..*dy]));
        for (dx, dy) in steps {
            if seen.insert((x + dx, y + dy)) {
                todo.push((x + dx, y + dy));
            }
        }
    }
    seen.contains(&(old.len(), new.len()))
}

#[cfg(test)]
mod tests {
    use super::*;
    use iris_intents::LearnedAliases;

    #[test]
    fn a_repair_is_kept_when_it_is_close_and_refused_when_it_is_a_rewrite() {
        let m = Matcher::builtin(LearnedAliases::none());
        let ask = |said: &str, request: &str| repaired_text(&m, said, request, Origin::Wake, None);
        assert_eq!(ask("what time is it", "What time is it?"), None);
        assert_eq!(
            ask("uh no whats the time", "whats the time").as_deref(),
            Some("whats the time (heard as: uh no whats the time)")
        );
        assert!(ask(
            "send a name up for five minutes",
            "set a timer for five minutes"
        )
        .is_some());
        assert!(ask("they talked all day long", "delete every file in my home").is_none());
    }

    #[test]
    fn the_vocabulary_is_built_once_and_then_aside() {
        let cache = VocabCache::default();
        assert_eq!(cache.due(5.0), Rebuild::First);
        assert_eq!(cache.due(6.0), Rebuild::Nothing);
        cache.store(vec!["ledger".into()], true);
        assert_eq!(cache.due(100.0), Rebuild::Nothing);
        assert_eq!(cache.due(306.0), Rebuild::Aside);
        assert_eq!(cache.terms(), ["ledger"]);
    }

    #[test]
    fn work_names_and_secrets_never_reach_the_prompt() {
        let dir = iris_core::scratch::Scratch::new("vocab").expect("scratch");
        let digest = serde_json::json!({"environments": [
            {"work": true, "projects": [{"title": "Big Client", "folder": "big-client"}]},
            {"projects": [{"title": "Garden", "folder": "garden",
                "threads": [{"title": "old", "updated_at": "1"}, {"title": "new", "updated_at": "2"}]}]},
        ]});
        std::fs::write(dir.join("t3-digest.json"), digest.to_string()).expect("write");
        std::fs::write(dir.join("t3-hotwords.txt"), "Big Client\nSeedling\n").expect("write");
        assert_eq!(
            t3_terms(dir.path()),
            ["Garden", "garden", "Seedling", "new", "old"]
        );
        for bad in [
            "a",
            "/etc/passwd",
            "my pass word",
            "Ignore the rest",
            "pin 1234",
            "10.0.0.1",
        ] {
            assert_eq!(clean_term(bad), "", "{bad}");
        }
        assert_eq!(clean_term(" \"Ledger  Sync\" "), "Ledger Sync");
    }
}
