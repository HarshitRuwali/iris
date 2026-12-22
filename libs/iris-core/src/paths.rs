//! Where an Iris program keeps and finds its files.
//!
//! Every rule reads the environment through an [`Env`], never through `std::env` directly,
//! so a test passes the variables it wants and never touches the real ones. The rules are
//! the ones the Python programs apply:
//!
//! | Directory | Variable | Default |
//! |---|---|---|
//! | [`data_dir`] | `IRIS_DATA_DIR` | `~/.local/share/iris` |
//! | [`hermes_home`] | `HERMES_HOME` | `~/.hermes` |
//! | [`runtime_dir`] | `XDG_RUNTIME_DIR` | `/run/user/<uid>` |
//! | [`local_bin`] | none | `~/.local/bin` |
//!
//! A variable that is set but empty counts as unset. A value that is `~` or starts with
//! `~/` is expanded with `HOME`, as `Path.expanduser()` does (`~name` is left alone), except
//! `XDG_RUNTIME_DIR`, which is taken as it is. `HOME` is needed only when a rule has to fall
//! back to a path under it or expand a `~`.

use std::collections::HashMap;
use std::ffi::{OsStr, OsString};
use std::fmt;
use std::os::unix::ffi::{OsStrExt, OsStringExt};
use std::os::unix::fs::MetadataExt;
use std::path::PathBuf;

/// The variables the path rules read, plus the user id: a snapshot, so tests build their own.
///
/// `Debug` prints the names of the variables and never a value, because an environment holds
/// secrets.
#[derive(Clone)]
pub struct Env {
    vars: HashMap<OsString, OsString>,
    uid: Option<u32>,
}

impl Env {
    /// The environment of this process and its user id.
    ///
    /// The id is the owner of `/proc/self`, which is the process's user on Linux; it is `None`
    /// when `/proc` cannot be read, and then only a `/run/user/<uid>` fallback fails.
    pub fn process() -> Env {
        let uid = std::fs::metadata("/proc/self").ok().map(|meta| meta.uid());
        Env::from_pairs(std::env::vars_os(), uid)
    }

    /// An environment made of `pairs` and the user id `uid`, for a test.
    pub fn from_pairs<I, K, V>(pairs: I, uid: Option<u32>) -> Env
    where
        I: IntoIterator<Item = (K, V)>,
        K: Into<OsString>,
        V: Into<OsString>,
    {
        let vars = pairs
            .into_iter()
            .map(|(k, v)| (k.into(), v.into()))
            .collect();
        Env { vars, uid }
    }

    /// The value of `name`; `None` when it is unset or empty.
    pub fn get(&self, name: &str) -> Option<&OsStr> {
        self.vars
            .get(OsStr::new(name))
            .map(OsString::as_os_str)
            .filter(|v| !v.is_empty())
    }

    /// The value of `name` as it is set, empty included; `None` only when it is unset. A setting
    /// that Python reads with `os.environ.get(name, default)` needs this, because there a
    /// variable set to the empty string is not the default.
    pub fn get_raw(&self, name: &str) -> Option<&OsStr> {
        self.vars.get(OsStr::new(name)).map(OsString::as_os_str)
    }

    /// The user id, when it is known.
    pub fn uid(&self) -> Option<u32> {
        self.uid
    }
}

impl fmt::Debug for Env {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        let mut names: Vec<_> = self.vars.keys().collect();
        names.sort();
        f.debug_struct("Env")
            .field("names", &names)
            .field("uid", &self.uid)
            .finish()
    }
}

/// A rule could not name a directory.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum PathError {
    /// A path under the home directory is needed and `HOME` is unset or empty.
    NoHome,
    /// `XDG_RUNTIME_DIR` is unset and the user id, which the fallback path holds, is unknown.
    NoUid,
}

impl fmt::Display for PathError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            PathError::NoHome => {
                f.write_str("HOME is not set, so the default directory cannot be named")
            }
            PathError::NoUid => {
                f.write_str("XDG_RUNTIME_DIR is not set and the user id cannot be read")
            }
        }
    }
}

impl std::error::Error for PathError {}

/// The home directory: `HOME`.
pub fn home_dir(env: &Env) -> Result<PathBuf, PathError> {
    env.get("HOME").map(PathBuf::from).ok_or(PathError::NoHome)
}

/// `raw` with a leading `~` or `~/` replaced by the home directory.
pub fn expand_home(raw: &OsStr, env: &Env) -> Result<PathBuf, PathError> {
    let bytes = raw.as_bytes();
    if bytes == b"~" {
        return home_dir(env);
    }
    match bytes.strip_prefix(b"~/") {
        Some(rest) => Ok(home_dir(env)?.join(OsString::from_vec(rest.to_vec()))),
        None => Ok(PathBuf::from(raw)),
    }
}

/// The directory `var` names, or `default` under the home directory when it is not set.
fn dir_or_home(env: &Env, var: &str, default: &str) -> Result<PathBuf, PathError> {
    match env.get(var) {
        Some(value) => expand_home(value, env),
        None => Ok(home_dir(env)?.join(default)),
    }
}

/// The data directory: `IRIS_DATA_DIR`, else `~/.local/share/iris`.
pub fn data_dir(env: &Env) -> Result<PathBuf, PathError> {
    dir_or_home(env, "IRIS_DATA_DIR", ".local/share/iris")
}

/// The Hermes home: `HERMES_HOME`, else `~/.hermes`.
pub fn hermes_home(env: &Env) -> Result<PathBuf, PathError> {
    dir_or_home(env, "HERMES_HOME", ".hermes")
}

/// The runtime directory: `XDG_RUNTIME_DIR`, else `/run/user/<uid>`.
pub fn runtime_dir(env: &Env) -> Result<PathBuf, PathError> {
    if let Some(dir) = env.get("XDG_RUNTIME_DIR") {
        return Ok(PathBuf::from(dir));
    }
    let uid = env.uid().ok_or(PathError::NoUid)?;
    Ok(PathBuf::from(format!("/run/user/{uid}")))
}

/// Where user commands are installed: `~/.local/bin`.
pub fn local_bin(env: &Env) -> Result<PathBuf, PathError> {
    Ok(home_dir(env)?.join(".local/bin"))
}

#[cfg(test)]
mod tests {
    use super::{data_dir, hermes_home, home_dir, local_bin, runtime_dir, Env, PathError};
    use std::path::PathBuf;

    fn env(pairs: &[(&str, &str)], uid: Option<u32>) -> Env {
        Env::from_pairs(pairs.iter().copied(), uid)
    }

    #[test]
    fn the_defaults_sit_under_home() {
        let e = env(&[("HOME", "/home/u")], Some(1000));
        assert_eq!(data_dir(&e), Ok(PathBuf::from("/home/u/.local/share/iris")));
        assert_eq!(hermes_home(&e), Ok(PathBuf::from("/home/u/.hermes")));
        assert_eq!(local_bin(&e), Ok(PathBuf::from("/home/u/.local/bin")));
        assert_eq!(home_dir(&e), Ok(PathBuf::from("/home/u")));
    }

    #[test]
    fn get_raw_tells_an_empty_value_from_an_unset_one() {
        let e = env(&[("EMPTY", ""), ("SET", "x")], None);
        assert_eq!(e.get("EMPTY"), None, "get counts an empty value as unset");
        assert_eq!(e.get_raw("EMPTY"), Some(std::ffi::OsStr::new("")));
        assert_eq!(e.get_raw("SET"), Some(std::ffi::OsStr::new("x")));
        assert_eq!(e.get_raw("UNSET"), None);
    }

    #[test]
    fn a_variable_wins_and_needs_no_home() {
        let e = env(
            &[
                ("IRIS_DATA_DIR", "/srv/iris"),
                ("HERMES_HOME", "/srv/hermes"),
            ],
            None,
        );
        assert_eq!(data_dir(&e), Ok(PathBuf::from("/srv/iris")));
        assert_eq!(hermes_home(&e), Ok(PathBuf::from("/srv/hermes")));
    }

    #[test]
    fn an_empty_variable_is_unset() {
        let e = env(
            &[
                ("HOME", "/h"),
                ("IRIS_DATA_DIR", ""),
                ("HERMES_HOME", ""),
                ("XDG_RUNTIME_DIR", ""),
            ],
            Some(7),
        );
        assert_eq!(data_dir(&e), Ok(PathBuf::from("/h/.local/share/iris")));
        assert_eq!(hermes_home(&e), Ok(PathBuf::from("/h/.hermes")));
        assert_eq!(runtime_dir(&e), Ok(PathBuf::from("/run/user/7")));
        assert_eq!(
            home_dir(&env(&[("HOME", "")], None)),
            Err(PathError::NoHome)
        );
    }

    #[test]
    fn a_leading_tilde_is_expanded_with_home() {
        let e = env(
            &[
                ("HOME", "/h"),
                ("IRIS_DATA_DIR", "~/data"),
                ("HERMES_HOME", "~"),
            ],
            None,
        );
        assert_eq!(data_dir(&e), Ok(PathBuf::from("/h/data")));
        assert_eq!(hermes_home(&e), Ok(PathBuf::from("/h")));
        // only `~` and `~/`: `~other` and a tilde inside the path are kept as written
        let e = env(&[("HOME", "/h"), ("IRIS_DATA_DIR", "~other/x")], None);
        assert_eq!(data_dir(&e), Ok(PathBuf::from("~other/x")));
        let e = env(&[("HOME", "/h"), ("IRIS_DATA_DIR", "/a/~/b")], None);
        assert_eq!(data_dir(&e), Ok(PathBuf::from("/a/~/b")));
        // without HOME a tilde cannot be expanded
        let e = env(&[("IRIS_DATA_DIR", "~/data")], None);
        assert_eq!(data_dir(&e), Err(PathError::NoHome));
    }

    #[test]
    fn a_default_without_home_is_an_error_not_a_guess() {
        let e = env(&[], Some(1));
        assert_eq!(data_dir(&e), Err(PathError::NoHome));
        assert_eq!(hermes_home(&e), Err(PathError::NoHome));
        assert_eq!(local_bin(&e), Err(PathError::NoHome));
    }

    #[test]
    fn the_runtime_dir_is_the_variable_or_run_user_uid() {
        let e = env(&[("XDG_RUNTIME_DIR", "/run/u")], None);
        assert_eq!(runtime_dir(&e), Ok(PathBuf::from("/run/u")));
        // taken as it is: no tilde expansion
        let e = env(&[("XDG_RUNTIME_DIR", "~/run"), ("HOME", "/h")], None);
        assert_eq!(runtime_dir(&e), Ok(PathBuf::from("~/run")));
        assert_eq!(
            runtime_dir(&env(&[], Some(1000))),
            Ok(PathBuf::from("/run/user/1000"))
        );
        assert_eq!(runtime_dir(&env(&[], None)), Err(PathError::NoUid));
    }

    #[test]
    fn a_non_utf8_value_is_kept_byte_for_byte() {
        use std::os::unix::ffi::OsStringExt;
        let raw = std::ffi::OsString::from_vec(vec![b'/', b'x', 0xff]);
        let e = Env::from_pairs(
            [(std::ffi::OsString::from("IRIS_DATA_DIR"), raw.clone())],
            None,
        );
        assert_eq!(data_dir(&e), Ok(PathBuf::from(raw)));
    }

    #[test]
    fn debug_shows_names_and_never_values() {
        let e = env(
            &[("API_SERVER_KEY", "s3cr3t-value"), ("HOME", "/h")],
            Some(5),
        );
        let shown = format!("{e:?}");
        assert!(
            shown.contains("API_SERVER_KEY") && shown.contains("HOME"),
            "{shown}"
        );
        assert!(
            !shown.contains("s3cr3t-value") && !shown.contains("/h\""),
            "{shown}"
        );
    }

    #[test]
    fn the_process_environment_reports_a_user_id_on_linux() {
        assert!(Env::process().uid().is_some());
    }
}
