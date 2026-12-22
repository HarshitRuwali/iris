//! The settings (`iris_notify_config.py`): environment variables, then ~/.config/iris/env.

use iris_core::text::{lines, python_int, trim};
use regex::Regex;
use std::collections::HashMap;
use std::path::PathBuf;
use std::sync::LazyLock;

pub const SOURCES: [&str; 6] = ["meetings", "t3", "wrap", "weekly", "alerts", "speaker"];
const WEEKDAYS: [&str; 7] = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"];

fn compile(pattern: &str) -> Regex {
    Regex::new(pattern).expect("a constant pattern")
}

static KEY: LazyLock<Regex> = LazyLock::new(|| compile(r"^[A-Z][A-Z0-9_]*$"));
static HHMM: LazyLock<Regex> = LazyLock::new(|| compile(r"^\s*(\d{1,2}):(\d{2})\s*$"));
static WEEKLY: LazyLock<Regex> = LazyLock::new(|| compile(r"^\s*([A-Za-z]{3})[a-z]*\s+(\S+)\s*$"));

/// Fill `env` from the text of a `KEY=VALUE` file without overriding a key already set.
pub fn add_env_file(text: &str, env: &mut HashMap<String, String>) {
    for line in lines(text) {
        let Some((key, value)) = trim(line).split_once('=') else {
            continue;
        };
        if KEY.is_match(key) {
            let value = trim(value).trim_matches(['\'', '"']);
            env.entry(key.to_owned())
                .or_insert_with(|| value.to_owned());
        }
    }
}

fn parse_hhmm(text: &str) -> Option<(u32, u32)> {
    let found = HHMM.captures(text)?;
    let hour: u32 = found[1].parse().ok()?;
    let minute: u32 = found[2].parse().ok()?;
    (hour < 24 && minute < 60).then_some((hour, minute))
}

/// (weekday, 0 is Monday; hour; minute) from "Sun 20:00".
fn parse_weekly(text: &str) -> Option<(u32, u32, u32)> {
    let found = WEEKLY.captures(text)?;
    let day = found[1].to_lowercase();
    let day = WEEKDAYS.iter().position(|d| *d == day)?;
    let (hour, minute) = parse_hhmm(&found[2])?;
    Some((day as u32, hour, minute))
}

pub struct Config {
    pub data: PathBuf,
    pub enabled: bool,
    pub speak: bool,
    pub sources: [bool; 6],
    pub meeting_lead_min: i64,
    pub calendar_account: String,
    pub calendar_refresh_s: i64,
    pub wrap_at: (u32, u32),
    pub weekly_at: (u32, u32, u32),
    pub quiet_from: (u32, u32),
    pub quiet_to: (u32, u32),
    pub speak_gap_s: i64,
    pub unknown_voice_s: i64,
    pub hold_s: i64,
    pub mail_bin: String,
    pub matrix_bin: String,
    pub journalctl: String,
    pub sink: String,
}

impl Config {
    /// Settings from a mapping and the home directory.
    pub fn new(env: &HashMap<String, String>, home: &std::path::Path) -> Config {
        let get = |key: &str| env.get(key).map(String::as_str);
        let flag = |key: &str| {
            let value = trim(get(key).unwrap_or("1")).to_lowercase();
            ["1", "true", "yes", "on"].contains(&value.as_str())
        };
        let number = |key: &str, default: i64, low: i64| {
            get(key)
                .and_then(python_int)
                .filter(|v| *v >= low)
                .unwrap_or(default)
        };
        let time = |key: &str, default| get(key).and_then(parse_hhmm).unwrap_or(default);
        let bin = |key: &str, name: &str| {
            get(key).map_or_else(
                || {
                    home.join(".local/bin")
                        .join(name)
                        .to_string_lossy()
                        .into_owned()
                },
                str::to_owned,
            )
        };
        let data = get("IRIS_DATA_DIR")
            .filter(|d| !d.is_empty())
            .map_or_else(|| home.join(".local/share/iris"), PathBuf::from);
        Config {
            data,
            enabled: flag("IRIS_NOTIFY"),
            speak: flag("IRIS_NOTIFY_SPEAK"),
            sources: SOURCES.map(|name| flag(&format!("IRIS_NOTIFY_{}", name.to_uppercase()))),
            meeting_lead_min: number("IRIS_NOTIFY_MEETING_MINUTES", 15, 1),
            calendar_account: get("IRIS_NOTIFY_CALENDAR_ACCOUNT")
                .unwrap_or("personal")
                .to_owned(),
            calendar_refresh_s: number("IRIS_NOTIFY_CALENDAR_REFRESH_S", 300, 30),
            wrap_at: time("IRIS_NOTIFY_WRAP_AT", (21, 30)),
            weekly_at: get("IRIS_NOTIFY_WEEKLY_AT")
                .and_then(parse_weekly)
                .unwrap_or((6, 20, 0)),
            quiet_from: time("IRIS_NOTIFY_QUIET_FROM", (23, 30)),
            quiet_to: time("IRIS_NOTIFY_QUIET_TO", (8, 0)),
            speak_gap_s: number("IRIS_NOTIFY_SPEAK_GAP_S", 120, 0),
            unknown_voice_s: number("IRIS_NOTIFY_UNKNOWN_VOICE_S", 7200, 0),
            hold_s: number("IRIS_NOTIFY_HOLD_S", 600, 0),
            mail_bin: bin("IRIS_NOTIFY_MAIL", "iris-mail"),
            matrix_bin: bin("IRIS_MATRIX_SEND", "iris-matrix-send"),
            journalctl: get("IRIS_NOTIFY_JOURNALCTL")
                .unwrap_or("journalctl")
                .to_owned(),
            sink: get("IRIS_SINK").unwrap_or_default().to_owned(),
        }
    }

    pub fn source_on(&self, name: &str) -> bool {
        SOURCES
            .iter()
            .zip(self.sources)
            .any(|(n, on)| *n == name && on)
    }

    pub fn spool(&self) -> PathBuf {
        self.data.join("voice-spool")
    }

    pub fn state_file(&self) -> PathBuf {
        self.data.join("notify-state.json")
    }

    pub fn lock_file(&self) -> PathBuf {
        self.data.join("notify.lock")
    }

    pub fn alerts_file(&self) -> PathBuf {
        self.data.join("alerts.jsonl")
    }

    pub fn presence_file(&self) -> PathBuf {
        self.data.join("presence.json")
    }

    pub fn digest_file(&self) -> PathBuf {
        self.data.join("context/t3-digest.json")
    }

    pub fn work_terms_file(&self) -> PathBuf {
        self.data.join("context/work-terms.json")
    }
}

#[cfg(test)]
mod tests {
    use super::{add_env_file, Config};
    use std::collections::HashMap;

    #[test]
    fn the_file_never_overrides_and_bad_values_give_the_default() {
        let mut env = HashMap::from([("IRIS_NOTIFY_SPEAK".to_owned(), " OFF ".to_owned())]);
        add_env_file(
            "IRIS_NOTIFY_SPEAK=1\n IRIS_NOTIFY_WRAP_AT='9:05' \nlower=1\n\
IRIS_NOTIFY_WEEKLY_AT=Friday 25:00\nIRIS_NOTIFY_HOLD_S=-1\nIRIS_NOTIFY_T3=no\n",
            &mut env,
        );
        let cfg = Config::new(&env, "/h".as_ref());
        assert!(!cfg.speak && cfg.enabled);
        assert_eq!(cfg.wrap_at, (9, 5));
        assert_eq!(cfg.weekly_at, (6, 20, 0));
        assert_eq!(cfg.hold_s, 600);
        assert!(!cfg.source_on("t3") && cfg.source_on("wrap"));
        assert_eq!(cfg.matrix_bin, "/h/.local/bin/iris-matrix-send");
    }
}
