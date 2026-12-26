//! The spoken-word alias table (`aliases.json`): what the recogniser writes wrong, and the
//! commands whose first sound it lost. The crate embeds the file; the relay's Python reads the
//! same file, so there is one table.
//!
//! - `replace`: a word or phrase the recogniser writes for another ("lamb" for "lamp", "chilly"
//!   for "chill", "party more" for "party mode"), replaced wherever it stands as a whole word in
//!   the normalised text ([`Aliases::apply`]). It is the one table of such words: nothing else
//!   in the crate rewrites a transcript for matching, apart from the one-edit repair of a look
//!   name (`lamp.rs`), which is a rule and not a list. The table is applied twice, so a
//!   replacement that holds another aliased phrase is repaired too ("chilly more", "chill
//!   more", "chill mode").
//! - `bent`: whole utterances that are one command with its first sound lost ("or the songs"
//!   for "pause the songs"): a lead of up to three filler words, one of the sounds heard, then
//!   an object with an optional determiner and tail, or one of the bare endings
//!   ([`Aliases::bent_command`]). They are commands only while music plays.

use std::fmt;
use std::path::Path;
use std::sync::OnceLock;

use serde_json::Value;

use crate::text::normalize;

/// The table the crate embeds: the one file `aliases.json` of this crate, which the relay's
/// Python module reads through a link beside it.
pub(crate) const BUILTIN: &str = include_str!("../data/aliases.json");

/// How many times [`Aliases::apply`] applies the table to a text (the relay's `ALIAS_PASSES`):
/// a replacement may itself hold an aliased phrase, and a third pass is never made.
const ALIAS_PASSES: usize = 2;

/// Why an alias table could not be read.
#[derive(Debug, PartialEq, Eq)]
pub enum AliasError {
    /// The file is not valid JSON.
    Json(String),
    /// The JSON does not have the table's shape: `replace` an object of strings, `bent` a list
    /// of objects with `to` and the lists `lead`, `heard`, `determiners`, `objects`, `tails`
    /// and `bare`.
    Shape(&'static str),
    /// The file exists but cannot be read.
    Io(String),
}

impl fmt::Display for AliasError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            AliasError::Json(why) => write!(f, "not valid JSON: {why}"),
            AliasError::Shape(what) => write!(f, "wrong shape: {what}"),
            AliasError::Io(why) => write!(f, "cannot be read: {why}"),
        }
    }
}

impl std::error::Error for AliasError {}

/// One "bent" entry: the command it stands for and the words its utterances are made of.
#[derive(Clone, Debug, PartialEq, Eq)]
struct Bent {
    /// The normalised command text the utterance means.
    to: String,
    lead: Vec<String>,
    heard: Vec<String>,
    determiners: Vec<String>,
    objects: Vec<String>,
    tails: Vec<String>,
    bare: Vec<String>,
}

/// `s` without the leading phrase `phrase` and one space after it.
fn after_word<'a>(s: &'a str, phrase: &str) -> Option<&'a str> {
    s.strip_prefix(phrase)?.strip_prefix(' ')
}

impl Bent {
    /// Whether `core` is, all of it: up to three lead words, a heard sound, then the object
    /// (the relay's `bent_pattern`).
    fn covers(&self, core: &str) -> bool {
        self.after_lead(core, 3)
    }

    fn after_lead(&self, s: &str, left: u8) -> bool {
        self.after_heard(s)
            || (left > 0
                && self
                    .lead
                    .iter()
                    .filter_map(|w| after_word(s, w))
                    .any(|rest| self.after_lead(rest, left - 1)))
    }

    fn after_heard(&self, s: &str) -> bool {
        self.heard
            .iter()
            .filter_map(|w| after_word(s, w))
            .any(|rest| self.is_ending(rest))
    }

    /// What may follow the heard sound: a bare ending, or the object.
    fn is_ending(&self, rest: &str) -> bool {
        self.bare.iter().any(|b| b == rest)
            || [Some(rest), after_word(rest, "all")]
                .into_iter()
                .flatten()
                .any(|s| self.is_object(s))
    }

    /// An optional determiner, an object and an optional tail, and nothing more.
    fn is_object(&self, s: &str) -> bool {
        let starts =
            std::iter::once(s).chain(self.determiners.iter().filter_map(|d| after_word(s, d)));
        starts.into_iter().any(|start| {
            self.objects.iter().any(|o| {
                start.strip_prefix(o.as_str()).is_some_and(|tail| {
                    tail.is_empty()
                        || self
                            .tails
                            .iter()
                            .any(|t| tail.strip_prefix(' ') == Some(t.as_str()))
                })
            })
        })
    }
}

/// The alias table: the "replace" pairs, longest key first, and the "bent" entries.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Aliases {
    replace: Vec<(String, String)>,
    bent: Vec<Bent>,
}

/// The strings of the list under `key` of an object.
fn string_list(entry: &Value, key: &'static str) -> Result<Vec<String>, AliasError> {
    let shape = AliasError::Shape("a bent entry needs lists of strings");
    let list = entry.get(key).and_then(Value::as_array).ok_or(shape)?;
    list.iter()
        .map(|v| v.as_str().map(str::to_string))
        .collect::<Option<Vec<_>>>()
        .ok_or(AliasError::Shape("a bent entry needs lists of strings"))
}

fn bent_entry(entry: &Value) -> Result<Bent, AliasError> {
    let to = entry
        .get("to")
        .and_then(Value::as_str)
        .ok_or(AliasError::Shape("a bent entry needs a `to` string"))?;
    Ok(Bent {
        to: normalize(to),
        lead: string_list(entry, "lead")?,
        heard: string_list(entry, "heard")?,
        determiners: string_list(entry, "determiners")?,
        objects: string_list(entry, "objects")?,
        tails: string_list(entry, "tails")?,
        bare: string_list(entry, "bare")?,
    })
}

/// The "replace" pairs of the file, lower case, longest key first.
fn replace_pairs(raw: &Value) -> Result<Vec<(String, String)>, AliasError> {
    let Some(table) = raw.get("replace") else {
        return Ok(Vec::new());
    };
    let table = table
        .as_object()
        .ok_or(AliasError::Shape("`replace` must be an object"))?;
    let mut pairs = Vec::with_capacity(table.len());
    for (key, value) in table {
        let value = value
            .as_str()
            .ok_or(AliasError::Shape("`replace` maps words to words"))?;
        // an empty key would match between every two characters; the table has none
        if !key.is_empty() {
            pairs.push((key.to_lowercase(), value.to_lowercase()));
        }
    }
    pairs.sort_by_key(|(key, _)| std::cmp::Reverse(key.chars().count()));
    Ok(pairs)
}

fn is_az09(c: char) -> bool {
    c.is_ascii_lowercase() || c.is_ascii_digit()
}

impl Aliases {
    /// No aliases at all (the relay's `NO_ALIASES`).
    pub fn none() -> Aliases {
        Aliases::default()
    }

    /// The table embedded in the crate: `aliases.json`.
    pub fn builtin() -> Aliases {
        Aliases::embedded().clone()
    }

    /// The embedded table, parsed once and borrowed.
    pub(crate) fn embedded() -> &'static Aliases {
        static TABLE: OnceLock<Aliases> = OnceLock::new();
        TABLE.get_or_init(|| Aliases::from_json(BUILTIN).unwrap_or_default())
    }

    /// The table in the JSON text `text`.
    pub fn from_json(text: &str) -> Result<Aliases, AliasError> {
        let raw: Value = serde_json::from_str(text).map_err(|e| AliasError::Json(e.to_string()))?;
        let bent = match raw.get("bent") {
            None => Vec::new(),
            Some(list) => list
                .as_array()
                .ok_or(AliasError::Shape("`bent` must be a list"))?
                .iter()
                .map(bent_entry)
                .collect::<Result<_, _>>()?,
        };
        Ok(Aliases {
            replace: replace_pairs(&raw)?,
            bent,
        })
    }

    /// The table in the file `path`; no aliases when the file is absent (an installed relay
    /// without it still runs), an error when it is there and unreadable or malformed.
    pub fn load(path: &Path) -> Result<Aliases, AliasError> {
        match std::fs::read(path) {
            Ok(bytes) => {
                let text = String::from_utf8(bytes)
                    .map_err(|_| AliasError::Io("not UTF-8".to_string()))?;
                Aliases::from_json(&text)
            }
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(Aliases::none()),
            Err(e) => Err(AliasError::Io(e.to_string())),
        }
    }

    /// The "replace" table: written, said.
    pub fn replacements(&self) -> impl Iterator<Item = (&str, &str)> {
        self.replace.iter().map(|(k, v)| (k.as_str(), v.as_str()))
    }

    /// The replacement for the key that starts `rest`, when the key is followed by a word edge.
    fn replacement_at(&self, rest: &str) -> Option<(usize, &str)> {
        self.replace.iter().find_map(|(key, value)| {
            let after = rest.strip_prefix(key.as_str())?;
            let word_after = after.chars().next().is_some_and(is_az09);
            (!word_after).then_some((key.len(), value.as_str()))
        })
    }

    /// `core` (a normalised utterance) with every aliased word or phrase replaced, whole
    /// words only: the relay's `alias`. The same text when none is in it. The table is applied
    /// twice (the relay's `ALIAS_PASSES`), or once when the first pass changes nothing, so two
    /// mishearings in one phrase ("chilly more") are both repaired.
    pub fn apply(&self, core: &str) -> String {
        let mut text = core.to_string();
        for _ in 0..ALIAS_PASSES {
            let fixed = self.apply_once(&text);
            if fixed == text {
                break;
            }
            text = fixed;
        }
        text
    }

    /// One pass of the table over `core`: each key that stands as a whole word is replaced by
    /// its value, and the values are not read again within the pass.
    fn apply_once(&self, core: &str) -> String {
        let mut out = String::with_capacity(core.len());
        let mut rest = core;
        let mut word_before = false;
        while let Some(c) = rest.chars().next() {
            let hit = if word_before {
                None
            } else {
                self.replacement_at(rest)
            };
            let len = hit.map_or(c.len_utf8(), |(len, _)| len);
            let (done, tail) = rest.split_at_checked(len).unwrap_or((rest, ""));
            out.push_str(hit.map_or(done, |(_, value)| value));
            word_before = done.chars().next_back().is_some_and(is_az09);
            rest = tail;
        }
        out
    }

    /// The command text of the first "bent" entry that is all of `core`, if any.
    pub fn bent_command(&self, core: &str) -> Option<&str> {
        self.bent
            .iter()
            .find(|b| b.covers(core))
            .map(|b| b.to.as_str())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_embedded_table_loads_with_its_replacements_and_its_bent_entry() {
        let table = Aliases::builtin();
        assert!(table
            .replacements()
            .any(|(k, v)| (k, v) == ("lamb", "lamp")));
        assert_eq!(table.bent.len(), 1);
        assert_eq!(Aliases::from_json(BUILTIN), Ok(table));
    }

    #[test]
    fn replacements_apply_to_whole_words_only() {
        let table = Aliases::builtin();
        assert_eq!(table.apply("turn on the lamb"), "turn on the lamp");
        assert_eq!(table.apply("party more"), "party mode");
        assert_eq!(table.apply("a clump of lumps"), "a clump of lumps");
        assert_eq!(table.apply("the lambda function"), "the lambda function");
        assert_eq!(table.apply("swapy five"), "spotify");
        assert_eq!(table.apply("swapy fivee"), "spotify fivee");
        assert_eq!(table.apply("lamb lamb"), "lamp lamp");
        assert_eq!(table.apply(""), "");
        assert_eq!(
            Aliases::none().apply("turn on the lamb"),
            "turn on the lamb"
        );
    }

    #[test]
    fn the_lamp_and_party_mishearings_are_rows_of_the_table() {
        let table = Aliases::builtin();
        for (said, meant) in [
            ("make the lamp chilly", "make the lamp chill"),
            ("chilled", "chill"),
            ("a shill", "a chill"),
            ("disco more", "disco mode"),
            ("rainbow more", "rainbow mode"),
            ("breathe more", "breathe mode"),
            ("chill more", "chill mode"),
        ] {
            assert_eq!(table.apply(said), meant, "{said}");
        }
    }

    #[test]
    fn a_lamp_and_her_name_run_together_are_the_lamp() {
        let table = Aliases::builtin();
        for (said, meant) in [
            ("turn off the vampiris", "turn off the lamp"),
            ("turn off the lamp cyrus", "turn off the lamp"),
            ("turn off the ram service", "turn off the lamp"),
            ("turn on the fucking labs", "turn on the lamp"),
            ("turn of the damn", "turn off the lamp"),
            ("here is one of the lamps", "turn off the lamp"),
        ] {
            assert_eq!(table.apply(said), meant, "{said}");
        }
    }

    #[test]
    fn the_table_is_applied_twice_so_two_mishearings_in_one_phrase_are_repaired() {
        let table = Aliases::builtin();
        for said in ["chilly more", "shill more", "chilled more"] {
            assert_eq!(table.apply(said), "chill mode", "{said}");
        }
        assert_eq!(Aliases::none().apply("chilly more"), "chilly more");
    }

    #[test]
    fn a_third_pass_is_never_made_and_a_pass_that_changes_nothing_ends_the_run() {
        let table = Aliases::from_json(
            r#"{"replace": {"zig": "zag", "zag": "zog", "zog": "pause the music"}}"#,
        )
        .unwrap();
        assert_eq!(table.apply("zog"), "pause the music");
        assert_eq!(table.apply("zag"), "pause the music", "two passes");
        assert_eq!(table.apply("zig"), "zog", "the third pass is not made");
        assert_eq!(table.apply("zig zag"), "zog pause the music");
        let grows = Aliases::from_json(r#"{"replace": {"a": "a a"}}"#).unwrap();
        assert_eq!(grows.apply("a"), "a a a a", "two passes, however it grows");
    }

    #[test]
    fn a_bent_command_is_the_whole_utterance() {
        let table = Aliases::builtin();
        for said in [
            "or the songs",
            "yeah it is all songs",
            "position songs",
            "was all",
        ] {
            assert_eq!(table.bent_command(said), Some("pause the music"), "{said}");
        }
        for said in [
            "add this to all songs",
            "good songs",
            "or the weather",
            "pass the salt",
        ] {
            assert_eq!(table.bent_command(said), None, "{said}");
        }
    }

    #[test]
    fn a_table_of_its_own_is_read_with_case_folded() {
        let table = Aliases::from_json(r#"{"replace": {"Foo Bar": "Time"}}"#).unwrap();
        assert_eq!(table.apply("what foo bar is it"), "what time is it");
    }

    #[test]
    fn a_missing_file_is_no_aliases_and_a_malformed_one_is_an_error() {
        let dir = iris_core::scratch::Scratch::new("aliases").unwrap();
        assert_eq!(Aliases::load(&dir.join("nope.json")), Ok(Aliases::none()));
        let bad = dir.join("bad.json");
        std::fs::write(&bad, "{not json").unwrap();
        assert!(matches!(Aliases::load(&bad), Err(AliasError::Json(_))));
        let odd = dir.join("odd.json");
        std::fs::write(&odd, r#"{"bent": [{"to": "x"}]}"#).unwrap();
        assert!(matches!(Aliases::load(&odd), Err(AliasError::Shape(_))));
    }
}
