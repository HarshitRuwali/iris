//! Settings and paths, read from the environment as `iris_judge.py` reads them.

use std::path::PathBuf;

use iris_core::paths::Env;
use iris_core::text::{py_repr, trim};

use crate::pyfmt::warn;

pub const DEFAULT_URL: &str = "http://127.0.0.1:8099/v1/chat/completions";
pub const DEFAULT_MODEL: &str = "qwen3.8-27b";

fn raw(env: &Env, name: &str) -> Option<String> {
    env.get_raw(name).map(|v| v.to_string_lossy().into_owned())
}

/// `text` without the underscores Python allows between two digits; `None` when one stands
/// anywhere else.
fn plain_digits(text: &str) -> Option<String> {
    let chars: Vec<char> = text.chars().collect();
    let digit_at = |at: Option<usize>| {
        at.and_then(|i| chars.get(i))
            .is_some_and(char::is_ascii_digit)
    };
    let misplaced = chars
        .iter()
        .enumerate()
        .any(|(i, &c)| c == '_' && !(digit_at(i.checked_sub(1)) && digit_at(Some(i + 1))));
    (!misplaced).then(|| chars.iter().filter(|&&c| c != '_').collect())
}

/// A finite number above zero in the variable `name`, else `default` (with a log line when it
/// is set to something else).
pub fn env_float(env: &Env, name: &str, default: f64) -> f64 {
    let Some(text) = raw(env, name).filter(|t| !trim(t).is_empty()) else {
        return default;
    };
    let value = plain_digits(trim(&text)).and_then(|t| t.parse::<f64>().ok());
    match value.filter(|v| v.is_finite() && *v > 0.0) {
        Some(value) => value,
        None => {
            warn(&format!(
                "{name}={} is not a number above zero, using {default:?}",
                py_repr(&text)
            ));
            default
        }
    }
}

/// `int(text)`, saturated to what an `i64` holds.
pub fn python_int(text: &str) -> Option<i64> {
    let digits = plain_digits(trim(text))?;
    let unsigned = digits.strip_prefix(['+', '-']).unwrap_or(&digits);
    if unsigned.is_empty() || !unsigned.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    let limit = if digits.starts_with('-') {
        i64::MIN
    } else {
        i64::MAX
    };
    Some(digits.parse().unwrap_or(limit))
}

/// A whole number of at least `minimum` in the variable `name`, else `default`.
pub fn env_int(env: &Env, name: &str, default: i64, minimum: i64) -> i64 {
    let Some(text) = raw(env, name).filter(|t| !trim(t).is_empty()) else {
        return default;
    };
    match python_int(&text).filter(|v| *v >= minimum) {
        Some(value) => value,
        None => {
            warn(&format!(
                "{name}={} is not a whole number of at least {minimum}, using {default}",
                py_repr(&text)
            ));
            default
        }
    }
}

/// Where everything is.
#[derive(Debug, Clone)]
pub struct Paths {
    pub room: PathBuf,
    pub spool: PathBuf,
    pub judge: PathBuf,
    pub mode_file: PathBuf,
    pub dialog: PathBuf,
    pub cases: PathBuf,
}

impl Paths {
    pub fn from_env(env: &Env) -> Paths {
        let home = env.get("HOME").map(PathBuf::from).unwrap_or_default();
        let or = |name: &str, default: &str| {
            env.get(name)
                .map_or_else(|| home.join(default), PathBuf::from)
        };
        let judge = or("IRIS_JUDGE_DIR", ".local/share/iris/judge");
        Paths {
            room: or("ROOM_DIR", ".local/share/iris/room"),
            spool: or("SPOOL_DIR", ".local/share/iris/voice-spool"),
            mode_file: or("IRIS_JUDGE_MODE_FILE", ".config/iris/judge-mode"),
            dialog: env
                .get("IRIS_DIALOG_FILE")
                .map_or_else(|| judge.join("dialog.json"), PathBuf::from),
            cases: home.join(".local/share/iris/judge-cases.jsonl"),
            judge,
        }
    }
}

/// Settings read once, when the program starts.
#[derive(Debug, Clone)]
pub struct Config {
    pub url: String,
    pub model: String,
    pub context_n: usize,
    pub context_s: f64,
    pub timeout_s: f64,
    pub max_age_s: f64,
    pub convo_s: f64,
    pub convo_room_s: f64,
    pub max_per_min: usize,
    pub log_days: i64,
    /// IRIS_JUDGE_MODE, the mode when the mode file names none.
    pub env_mode: String,
}

impl Config {
    pub fn from_env(env: &Env) -> Config {
        let url = raw(env, "IRIS_JUDGE_URL").unwrap_or_else(|| DEFAULT_URL.to_string());
        let model = raw(env, "IRIS_JUDGE_MODEL").unwrap_or_default();
        let model = trim(&model);
        let count = |v: i64| usize::try_from(v).unwrap_or(usize::MAX);
        Config {
            url: trim(&url).to_string(),
            model: if model.is_empty() {
                DEFAULT_MODEL.to_string()
            } else {
                model.to_string()
            },
            context_n: count(env_int(env, "IRIS_JUDGE_CONTEXT_N", 6, 0)),
            context_s: env_float(env, "IRIS_JUDGE_CONTEXT_S", 120.0),
            timeout_s: env_float(env, "IRIS_JUDGE_TIMEOUT_S", 4.0),
            max_age_s: env_float(env, "IRIS_JUDGE_MAX_AGE_S", 6.0),
            convo_s: env_float(env, "IRIS_JUDGE_CONVO_S", 180.0),
            convo_room_s: env_float(env, "IRIS_JUDGE_CONVO_ROOM_S", 45.0),
            max_per_min: count(env_int(env, "IRIS_JUDGE_MAX_PER_MIN", 20, 1)),
            log_days: env_int(env, "IRIS_JUDGE_LOG_DAYS", 30, 1),
            env_mode: raw(env, "IRIS_JUDGE_MODE").unwrap_or_default(),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn env(name: &str, value: &str) -> Env {
        Env::from_pairs([(name, value)], None)
    }

    #[test]
    fn junk_and_non_positive_numbers_fall_back() {
        for bad in ["0", "-3", "nan", "inf", "abc", "_1", "1__0", "  "] {
            assert_eq!(env_float(&env("T", bad), "T", 4.0), 4.0, "{bad}");
        }
        for (text, want) in [(" 2.5 ", 2.5), ("1_000", 1000.0), ("5.", 5.0)] {
            assert_eq!(env_float(&env("T", text), "T", 4.0), want);
        }
        assert_eq!(env_int(&env("T", "0"), "T", 20, 1), 20);
        assert_eq!(env_int(&env("T", "0"), "T", 6, 0), 0);
        assert_eq!(env_int(&env("T", "2.5"), "T", 6, 0), 6);
        assert_eq!(env_int(&env("T", " +7 "), "T", 6, 0), 7);
    }

    #[test]
    fn an_empty_url_means_no_model_and_an_empty_model_means_the_default() {
        assert_eq!(Config::from_env(&env("IRIS_JUDGE_URL", "")).url, "");
        assert_eq!(Config::from_env(&env("X", "")).url, DEFAULT_URL);
        let config = Config::from_env(&env("IRIS_JUDGE_MODEL", "  "));
        assert_eq!(config.model, DEFAULT_MODEL);
    }
}
