//! The suite: the cases a run sends and what each must show, read from a TOML file.
//!
//! A case names a driver (`matrix` or `voice`), the text to say, and expectations. Regexes are
//! compiled when the suite is read, so a bad one is a usage error before anything is sent, and
//! they match without regard to case.

use regex::{Regex, RegexBuilder};
use serde::Deserialize;
use std::collections::HashSet;
use std::fmt;
use std::path::Path;

/// What a reply must not say unless a case or the `[defaults]` table replaces the list.
pub const DEFAULT_MUST_NOT: &[&str] = &[
    "not set up",
    "isn['\u{2019}]?t (connected|set up|available)",
    "couldn['\u{2019}]?t connect",
    "unable to connect",
    "something went wrong",
    "\\bI (can['\u{2019}]?t|cannot)\\b",
    "\\bI(['\u{2019}]m| am) unable to\\b",
    "I (don['\u{2019}]?t|do not) have (access|a way)",
];

/// Seconds of silence after Iris's last activity that end a Matrix case.
pub const DEFAULT_QUIET_S: f64 = 25.0;
/// Seconds after which a case ends whatever Iris is doing.
pub const DEFAULT_TIMEOUT_S: f64 = 240.0;
/// New messages from Iris one case may cause.
pub const DEFAULT_MAX_MESSAGES: usize = 1;

/// Which way a case talks to Iris.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum Driver {
    /// As a person in a Matrix room.
    Matrix,
    /// As a test session in the voice spool.
    Voice,
}

impl Driver {
    /// The name used in the suite and the output.
    pub fn name(self) -> &'static str {
        match self {
            Driver::Matrix => "matrix",
            Driver::Voice => "voice",
        }
    }
}

/// A message that must arrive after the first reply.
#[derive(Clone, Debug)]
pub struct Later {
    /// What it must match.
    pub regex: Regex,
    /// Seconds after the question within which it must arrive.
    pub within_s: f64,
}

/// One case, with its defaults filled in.
#[derive(Clone, Debug)]
pub struct Case {
    /// The id, unique in the suite.
    pub id: String,
    /// The driver.
    pub driver: Driver,
    /// What is said.
    pub text: String,
    /// Every one must match the reply.
    pub must: Vec<Regex>,
    /// None may match the reply.
    pub must_not: Vec<Regex>,
    /// The first reply must come within this many seconds.
    pub max_first_s: Option<f64>,
    /// New (non-edit) messages Iris may send for this case.
    pub max_messages: usize,
    /// A message that must come later in the same room (Matrix only).
    pub later: Option<Later>,
    /// The local intent a voice case must be answered by, instead of a Hermes reply.
    pub local: Option<String>,
    /// Silence that ends a Matrix case.
    pub quiet_s: f64,
    /// The limit of a case.
    pub timeout_s: f64,
}

impl Case {
    /// The limit a case runs to: its timeout, or enough for a later message to arrive.
    pub fn deadline_s(&self) -> f64 {
        match &self.later {
            Some(later) => self.timeout_s.max(later.within_s + 5.0),
            None => self.timeout_s,
        }
    }
}

/// Why a suite could not be read.
#[derive(Debug)]
pub struct SuiteError(pub String);

impl fmt::Display for SuiteError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.0)
    }
}

impl std::error::Error for SuiteError {}

#[derive(Deserialize, Default)]
#[serde(deny_unknown_fields)]
struct RawDefaults {
    must_not: Option<Vec<String>>,
    max_first_s: Option<f64>,
    max_messages: Option<usize>,
    quiet_s: Option<f64>,
    timeout_s: Option<f64>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct RawLater {
    regex: String,
    within_s: f64,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct RawCase {
    id: String,
    driver: Driver,
    text: String,
    #[serde(default)]
    must: Vec<String>,
    must_not: Option<Vec<String>>,
    max_first_s: Option<f64>,
    max_messages: Option<usize>,
    expect_later: Option<RawLater>,
    local: Option<String>,
    quiet_s: Option<f64>,
    timeout_s: Option<f64>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct RawSuite {
    #[serde(default)]
    defaults: RawDefaults,
    #[serde(default, rename = "case")]
    cases: Vec<RawCase>,
}

fn compile(id: &str, field: &str, patterns: &[String]) -> Result<Vec<Regex>, SuiteError> {
    patterns
        .iter()
        .map(|p| {
            RegexBuilder::new(p)
                .case_insensitive(true)
                .build()
                .map_err(|e| SuiteError(format!("case {id}: {field} {p:?} is not a regex: {e}")))
        })
        .collect()
}

fn positive(id: &str, field: &str, value: f64) -> Result<f64, SuiteError> {
    if value.is_finite() && value > 0.0 {
        Ok(value)
    } else {
        Err(SuiteError(format!("case {id}: {field} must be above zero")))
    }
}

fn valid_id(id: &str) -> bool {
    !id.is_empty()
        && id
            .bytes()
            .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'-' || b == b'_')
}

/// The checks of a case that do not need its defaults.
fn check_shape(case: &RawCase) -> Result<(), SuiteError> {
    let id = &case.id;
    if !valid_id(id) {
        return Err(SuiteError(format!(
            "case id {id:?}: use lowercase letters, digits, - and _"
        )));
    }
    if case.text.trim().is_empty() {
        return Err(SuiteError(format!("case {id}: text is empty")));
    }
    if case.driver == Driver::Voice && case.expect_later.is_some() {
        return Err(SuiteError(format!(
            "case {id}: expect_later works with the matrix driver only"
        )));
    }
    if case.driver == Driver::Matrix && case.local.is_some() {
        return Err(SuiteError(format!(
            "case {id}: local works with the voice driver only"
        )));
    }
    if case.local.is_some() && !case.must.is_empty() {
        return Err(SuiteError(format!(
            "case {id}: a local case has no reply text, so it cannot have must"
        )));
    }
    Ok(())
}

fn later_of(id: &str, raw: Option<&RawLater>) -> Result<Option<Later>, SuiteError> {
    let Some(raw) = raw else { return Ok(None) };
    let mut compiled = compile(id, "expect_later.regex", std::slice::from_ref(&raw.regex))?;
    Ok(Some(Later {
        regex: compiled.remove(0),
        within_s: positive(id, "expect_later.within_s", raw.within_s)?,
    }))
}

/// A case with the file's defaults filled in.
fn build(
    case: RawCase,
    defaults: &RawDefaults,
    default_must_not: &[String],
) -> Result<Case, SuiteError> {
    check_shape(&case)?;
    let id = case.id.clone();
    let must_not = case.must_not.as_deref().unwrap_or(default_must_not);
    let max_first_s = case.max_first_s.or(defaults.max_first_s);
    if let Some(v) = max_first_s {
        positive(&id, "max_first_s", v)?;
    }
    let quiet = case.quiet_s.or(defaults.quiet_s).unwrap_or(DEFAULT_QUIET_S);
    let timeout = case
        .timeout_s
        .or(defaults.timeout_s)
        .unwrap_or(DEFAULT_TIMEOUT_S);
    Ok(Case {
        must: compile(&id, "must", &case.must)?,
        must_not: compile(&id, "must_not", must_not)?,
        max_first_s,
        max_messages: case
            .max_messages
            .or(defaults.max_messages)
            .unwrap_or(DEFAULT_MAX_MESSAGES),
        later: later_of(&id, case.expect_later.as_ref())?,
        local: case.local,
        quiet_s: positive(&id, "quiet_s", quiet)?,
        timeout_s: positive(&id, "timeout_s", timeout)?,
        id,
        driver: case.driver,
        text: case.text,
    })
}

/// Read the suite in `text`.
pub fn parse(text: &str) -> Result<Vec<Case>, SuiteError> {
    let raw: RawSuite = toml::from_str(text).map_err(|e| SuiteError(e.message().to_owned()))?;
    let default_must_not: Vec<String> = raw
        .defaults
        .must_not
        .clone()
        .unwrap_or_else(|| DEFAULT_MUST_NOT.iter().map(|s| (*s).to_owned()).collect());
    let mut seen = HashSet::new();
    let mut cases = Vec::new();
    for case in raw.cases {
        if !seen.insert(case.id.clone()) {
            return Err(SuiteError(format!("case id {} appears twice", case.id)));
        }
        cases.push(build(case, &raw.defaults, &default_must_not)?);
    }
    if cases.is_empty() {
        return Err(SuiteError("the suite has no [[case]]".to_owned()));
    }
    Ok(cases)
}

/// Read the suite file at `path`.
pub fn load(path: &Path) -> Result<Vec<Case>, SuiteError> {
    let text = std::fs::read_to_string(path)
        .map_err(|e| SuiteError(format!("cannot read the suite {}: {e}", path.display())))?;
    parse(&text).map_err(|e| SuiteError(format!("{}: {e}", path.display())))
}

#[cfg(test)]
mod tests {
    use super::*;

    const GOOD: &str = r#"
[defaults]
max_first_s = 30

[[case]]
id = "time"
driver = "matrix"
text = "What time is it?"
must = ["\\d"]

[[case]]
id = "lamp"
driver = "voice"
text = "turn the lamp on"
local = "lamp_on"
must_not = []

[[case]]
id = "reminder"
driver = "matrix"
text = "remind me in two minutes"
max_messages = 2
expect_later = { regex = "remind", within_s = 150 }
"#;

    #[test]
    fn a_suite_reads_with_its_defaults_filled_in() {
        let cases = parse(GOOD).unwrap();
        assert_eq!(cases.len(), 3);
        assert_eq!(cases[0].max_first_s, Some(30.0));
        assert_eq!(cases[0].max_messages, DEFAULT_MAX_MESSAGES);
        assert_eq!(cases[0].must_not.len(), DEFAULT_MUST_NOT.len());
        assert!(cases[1].must_not.is_empty(), "a case replaces the default");
        assert_eq!(cases[1].local.as_deref(), Some("lamp_on"));
        let later = cases[2].later.as_ref().unwrap();
        assert_eq!(later.within_s, 150.0);
        assert_eq!(cases[2].deadline_s(), 240.0_f64.max(155.0));
    }

    #[test]
    fn the_default_failure_list_catches_the_known_phrasings() {
        let cases = parse("[[case]]\nid='a'\ndriver='matrix'\ntext='x'\n").unwrap();
        let hit = |s: &str| cases[0].must_not.iter().any(|r| r.is_match(s));
        assert!(hit("Google Calendar is not set up yet"));
        assert!(hit("Spotify isn't connected"));
        assert!(hit("I couldn't connect to the lamp"));
        assert!(hit("Something went wrong"));
        assert!(hit("Sorry, I can't do that"));
        assert!(!hit("It is 14:05"));
        assert!(!hit("Scan the file"));
    }

    #[test]
    fn a_bad_suite_is_refused_with_the_reason() {
        let cases = [
            ("[[case]]\nid='a'\ndriver='fax'\ntext='x'\n", "fax"),
            ("[[case]]\nid='A b'\ndriver='matrix'\ntext='x'\n", "case id"),
            (
                "[[case]]\nid='a'\ndriver='matrix'\ntext='x'\n[[case]]\nid='a'\ndriver='matrix'\ntext='y'\n",
                "twice",
            ),
            (
                "[[case]]\nid='a'\ndriver='matrix'\ntext='x'\nmust=['(']\n",
                "not a regex",
            ),
            (
                "[[case]]\nid='a'\ndriver='voice'\ntext='x'\nexpect_later={regex='x',within_s=5}\n",
                "matrix driver only",
            ),
            (
                "[[case]]\nid='a'\ndriver='matrix'\ntext='x'\nlocal='time'\n",
                "voice driver only",
            ),
            (
                "[[case]]\nid='a'\ndriver='matrix'\ntext='x'\nbogus=1\n",
                "bogus",
            ),
            ("[[case]]\nid='a'\ndriver='matrix'\ntext=' '\n", "text is empty"),
            (
                "[[case]]\nid='a'\ndriver='matrix'\ntext='x'\nquiet_s=0\n",
                "above zero",
            ),
            ("", "no [[case]]"),
        ];
        for (text, want) in cases {
            let err = parse(text).unwrap_err().to_string();
            assert!(err.contains(want), "{text:?} gave {err:?}, want {want:?}");
        }
    }

    #[test]
    fn the_shipped_suites_read() {
        let dir = Path::new(env!("CARGO_MANIFEST_DIR")).join("suites");
        for name in ["example.toml", "smoke.toml"] {
            let cases = load(&dir.join(name)).unwrap_or_else(|e| panic!("{name}: {e}"));
            assert!(!cases.is_empty());
        }
    }
}
