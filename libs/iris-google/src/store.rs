//! Where an account's credentials live and how they are read and written.
//!
//! ```text
//! ~/.config/iris-google/<account>/            directory, mode 0700
//!     client_secret.json                      the OAuth client; the owner copies it here, mode 0600 or tighter
//!     read.json                               the read token (Gmail and Calendar reads), mode 0600
//!     write.json                              the write token (calendar.events), mode 0600
//! ```
//!
//! Every file is checked when it is opened, through the open handle, so there is no gap between
//! the check and the read: it must be a regular file, not readable or writable by group or
//! others, and small. A token is written through `iris_core::atomic` as a temp file created with
//! mode 0600, and the mode is checked again on the handle before the first byte goes in, so a
//! token is never on disk in a file anyone else can read. The scope rule runs before a token is
//! written and again when it is loaded.

use crate::error::{Error, FileProblem};
use crate::scope::{check_scopes, TokenKind};
use crate::secret::Secret;
use iris_core::atomic;
use iris_core::paths::{home_dir, Env};
use serde_json::{json, Value};
use std::fmt;
use std::fs::{DirBuilder, File};
use std::io::{self, Read, Write};
use std::os::unix::fs::{DirBuilderExt, PermissionsExt};
use std::path::{Path, PathBuf};

/// The environment variable that moves the whole credential directory.
pub const DIR_VARIABLE: &str = "IRIS_GOOGLE_DIR";

/// No credential file is larger than this.
const MAX_FILE_BYTES: u64 = 64 * 1024;

/// The credential root: `IRIS_GOOGLE_DIR`, else `~/.config/iris-google`.
pub fn default_root(env: &Env) -> Result<PathBuf, Error> {
    if let Some(dir) = env.get(DIR_VARIABLE) {
        return Ok(PathBuf::from(dir));
    }
    let home = home_dir(env).map_err(|e| Error::Config(e.to_string()))?;
    Ok(home.join(".config/iris-google"))
}

/// A named account and the directory that holds its files.
#[derive(Debug, Clone)]
pub struct Account {
    name: String,
    dir: PathBuf,
}

/// Whether `name` is a short lower-case word that is safe as a directory name.
fn valid_account_name(name: &str) -> bool {
    let mut chars = name.chars();
    let first_ok = chars.next().is_some_and(|c| c.is_ascii_lowercase());
    first_ok
        && name.len() <= 32
        && chars.all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == '-' || c == '_')
}

impl Account {
    /// The account `name` under `root`. Touches nothing on disk.
    pub fn open(root: &Path, name: &str) -> Result<Account, Error> {
        if !valid_account_name(name) {
            return Err(Error::Input(format!(
                "bad account name {name:?}: use a short lower-case word such as personal or work"
            )));
        }
        Ok(Account {
            name: name.to_owned(),
            dir: root.join(name),
        })
    }

    /// The account name, as printed in every record.
    pub fn name(&self) -> &str {
        &self.name
    }

    /// The account directory.
    pub fn dir(&self) -> &Path {
        &self.dir
    }

    /// The file of a token.
    pub fn token_path(&self, kind: TokenKind) -> PathBuf {
        self.dir.join(kind.file_name())
    }

    /// The OAuth client file.
    pub fn client_secret_path(&self) -> PathBuf {
        self.dir.join("client_secret.json")
    }

    /// Whether the token file exists.
    pub fn has_token(&self, kind: TokenKind) -> bool {
        self.token_path(kind).is_file()
    }

    /// Create the directory (and the root above it) with mode 0700, and narrow it when it
    /// already exists wider.
    pub fn ensure_dir(&self) -> Result<(), Error> {
        let fail = |e: io::Error| Error::File {
            path: self.dir.clone(),
            problem: FileProblem::Io(e.kind()),
        };
        DirBuilder::new()
            .recursive(true)
            .mode(0o700)
            .create(&self.dir)
            .map_err(fail)?;
        let meta = std::fs::metadata(&self.dir).map_err(fail)?;
        if meta.permissions().mode() & 0o077 != 0 {
            std::fs::set_permissions(&self.dir, std::fs::Permissions::from_mode(0o700))
                .map_err(fail)?;
        }
        Ok(())
    }
}

fn file_error(path: &Path, error: &io::Error) -> Error {
    let problem = match error.kind() {
        io::ErrorKind::NotFound => FileProblem::Missing,
        kind => FileProblem::Io(kind),
    };
    Error::File {
        path: path.to_owned(),
        problem,
    }
}

/// The text of a credential file, after checking the open handle: a regular file, mode 0600 or
/// tighter, small.
fn read_private_file(path: &Path) -> Result<String, Error> {
    let fail = |problem| Error::File {
        path: path.to_owned(),
        problem,
    };
    let file = File::open(path).map_err(|e| file_error(path, &e))?;
    let meta = file.metadata().map_err(|e| file_error(path, &e))?;
    if !meta.is_file() {
        return Err(fail(FileProblem::NotAFile));
    }
    let mode = meta.permissions().mode() & 0o777;
    if mode & 0o077 != 0 {
        return Err(fail(FileProblem::TooOpen(mode)));
    }
    if meta.len() > MAX_FILE_BYTES {
        return Err(fail(FileProblem::TooLarge));
    }
    let mut text = String::new();
    file.take(MAX_FILE_BYTES + 1)
        .read_to_string(&mut text)
        .map_err(|e| match e.kind() {
            io::ErrorKind::InvalidData => fail(FileProblem::Malformed("not UTF-8 text")),
            kind => fail(FileProblem::Io(kind)),
        })?;
    Ok(text)
}

fn json_object(path: &Path, text: &str) -> Result<serde_json::Map<String, Value>, Error> {
    let malformed = |what| Error::File {
        path: path.to_owned(),
        problem: FileProblem::Malformed(what),
    };
    match serde_json::from_str::<Value>(text) {
        Ok(Value::Object(map)) => Ok(map),
        Ok(_) => Err(malformed("not a JSON object")),
        Err(_) => Err(malformed("not JSON")),
    }
}

fn required_string(
    path: &Path,
    map: &serde_json::Map<String, Value>,
    key: &'static str,
) -> Result<String, Error> {
    match map.get(key).and_then(Value::as_str) {
        Some(value) if !value.is_empty() => Ok(value.to_owned()),
        _ => Err(Error::File {
            path: path.to_owned(),
            problem: FileProblem::Malformed(key),
        }),
    }
}

/// The OAuth client of an account (a Desktop client created for an AI-powered agent).
#[derive(Clone)]
pub struct ClientSecret {
    /// The client id; it appears in the sign-in URL, so it is not secret.
    pub client_id: String,
    /// The client secret.
    pub client_secret: Secret,
}

impl fmt::Debug for ClientSecret {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("ClientSecret")
            .field("client_id", &self.client_id)
            .field("client_secret", &self.client_secret)
            .finish()
    }
}

impl ClientSecret {
    /// Read `client_secret.json` of the account: the file Google's console downloads, with an
    /// `installed` section. Refused when group or others can read it.
    pub fn load(account: &Account) -> Result<ClientSecret, Error> {
        let path = account.client_secret_path();
        let map = json_object(&path, &read_private_file(&path)?)?;
        let Some(Value::Object(installed)) = map.get("installed") else {
            let what = if map.contains_key("web") {
                "a web client; create a Desktop app client"
            } else {
                "no installed section; download the Desktop app client's JSON"
            };
            return Err(Error::File {
                path,
                problem: FileProblem::Malformed(what),
            });
        };
        Ok(ClientSecret {
            client_id: required_string(&path, installed, "client_id")?,
            client_secret: Secret::new(required_string(&path, installed, "client_secret")?),
        })
    }
}

/// An access token and the refresh token that renews it.
#[derive(Clone)]
pub struct Token {
    /// The short-lived bearer token.
    pub access_token: Secret,
    /// The long-lived token that gets a new access token.
    pub refresh_token: Secret,
    /// When the access token stops working, in Unix seconds.
    pub expires_at: u64,
    /// The scopes granted, space separated, as Google reported them.
    pub scope: String,
    /// The client that obtained the token.
    pub client_id: String,
}

impl fmt::Debug for Token {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("Token")
            .field("access_token", &self.access_token)
            .field("refresh_token", &self.refresh_token)
            .field("expires_at", &self.expires_at)
            .field("scope", &self.scope)
            .field("client_id", &self.client_id)
            .finish()
    }
}

impl Token {
    /// Whether the access token is still good for at least `margin` seconds at `now`.
    pub fn fresh_for(&self, now: u64, margin: u64) -> bool {
        self.expires_at > now.saturating_add(margin)
    }

    fn to_json(&self) -> String {
        let value = json!({
            "access_token": self.access_token.expose(),
            "refresh_token": self.refresh_token.expose(),
            "expires_at": self.expires_at,
            "scope": self.scope,
            "client_id": self.client_id,
        });
        let mut text = serde_json::to_string_pretty(&value).unwrap_or_default();
        text.push('\n');
        text
    }

    /// Read the token of `kind`, and refuse it when its scopes are not allowed for that kind.
    pub fn load(account: &Account, kind: TokenKind) -> Result<Token, Error> {
        let path = account.token_path(kind);
        let map = json_object(&path, &read_private_file(&path)?)?;
        let expires_at = map
            .get("expires_at")
            .and_then(Value::as_u64)
            .ok_or_else(|| Error::File {
                path: path.clone(),
                problem: FileProblem::Malformed("expires_at"),
            })?;
        let token = Token {
            access_token: Secret::new(required_string(&path, &map, "access_token")?),
            refresh_token: Secret::new(required_string(&path, &map, "refresh_token")?),
            expires_at,
            scope: required_string(&path, &map, "scope")?,
            client_id: required_string(&path, &map, "client_id")?,
        };
        check_scopes(kind, &token.scope)?;
        Ok(token)
    }

    /// Store the token of `kind`. The scope rule runs first: a token with scopes that kind may
    /// not hold is refused and nothing is written. The file is created with mode 0600 and the
    /// mode is verified on the handle before the first byte is written.
    pub fn save(&self, account: &Account, kind: TokenKind) -> Result<(), Error> {
        check_scopes(kind, &self.scope)?;
        account.ensure_dir()?;
        let path = account.token_path(kind);
        let text = self.to_json();
        let mut seen_mode = None;
        let result = atomic::write_with(&path, Some(0o600), |file| {
            let mode = file.metadata()?.permissions().mode() & 0o777;
            if mode & 0o077 != 0 {
                seen_mode = Some(mode);
                return Err(io::Error::other("the new token file is open to others"));
            }
            file.write_all(text.as_bytes())
        });
        match (result, seen_mode) {
            (Ok(()), _) => Ok(()),
            (Err(_), Some(mode)) => Err(Error::File {
                path,
                problem: FileProblem::TooOpen(mode),
            }),
            (Err(e), None) => Err(file_error(&path, &e)),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::{default_root, Account, ClientSecret, Token};
    use crate::error::{Error, FileProblem};
    use crate::scope::{TokenKind, CALENDAR_EVENTS, GMAIL_READONLY};
    use crate::secret::Secret;
    use crate::testkit::mode_of as mode;
    use iris_core::paths::Env;
    use iris_core::scratch::Scratch;
    use std::os::unix::fs::PermissionsExt;

    fn token(scope: &str) -> Token {
        Token {
            access_token: Secret::new("access-token-value"),
            refresh_token: Secret::new("refresh-token-value"),
            expires_at: 2_000_000_000,
            scope: scope.to_owned(),
            client_id: "client-1.apps.googleusercontent.com".to_owned(),
        }
    }

    #[test]
    fn account_names_are_short_lower_case_words() {
        let root = std::path::Path::new("/r");
        for name in ["personal", "work", "a", "p1", "my-work_2"] {
            assert!(Account::open(root, name).is_ok(), "{name}");
        }
        for name in [
            "",
            "Personal",
            "1a",
            "../x",
            "a/b",
            "a b",
            "all.",
            &"a".repeat(33),
        ] {
            assert!(Account::open(root, name).is_err(), "{name:?}");
        }
    }

    #[test]
    fn the_root_is_the_override_or_under_home() {
        let env = Env::from_pairs([("HOME", "/home/x")], None);
        assert_eq!(
            default_root(&env).unwrap(),
            std::path::PathBuf::from("/home/x/.config/iris-google")
        );
        let env = Env::from_pairs([("HOME", "/home/x"), ("IRIS_GOOGLE_DIR", "/t/g")], None);
        assert_eq!(
            default_root(&env).unwrap(),
            std::path::PathBuf::from("/t/g")
        );
        let none = Env::from_pairs(Vec::<(&str, &str)>::new(), None);
        assert!(default_root(&none).is_err());
    }

    #[test]
    fn a_saved_token_is_private_in_a_private_directory_and_loads_back() {
        let scratch = Scratch::new("google-store").unwrap();
        let account = Account::open(scratch.path(), "personal").unwrap();
        token(GMAIL_READONLY)
            .save(&account, TokenKind::Read)
            .unwrap();
        assert_eq!(mode(account.dir()), 0o700);
        assert_eq!(mode(&account.token_path(TokenKind::Read)), 0o600);
        let back = Token::load(&account, TokenKind::Read).unwrap();
        assert_eq!(back.access_token.expose(), "access-token-value");
        assert_eq!(back.scope, GMAIL_READONLY);
        // saving again replaces it whole and leaves no temp file behind
        token(GMAIL_READONLY)
            .save(&account, TokenKind::Read)
            .unwrap();
        let names: Vec<_> = std::fs::read_dir(account.dir())
            .unwrap()
            .map(|e| e.unwrap().file_name().to_string_lossy().into_owned())
            .collect();
        assert_eq!(names, ["read.json"]);
    }

    #[test]
    fn a_loose_account_directory_is_narrowed() {
        let scratch = Scratch::new("google-store-dir").unwrap();
        let account = Account::open(scratch.path(), "work").unwrap();
        std::fs::create_dir_all(account.dir()).unwrap();
        std::fs::set_permissions(account.dir(), std::fs::Permissions::from_mode(0o755)).unwrap();
        account.ensure_dir().unwrap();
        assert_eq!(mode(account.dir()), 0o700);
    }

    #[test]
    fn a_token_with_a_scope_its_kind_may_not_hold_is_refused_and_not_written() {
        let scratch = Scratch::new("google-store-scope").unwrap();
        let account = Account::open(scratch.path(), "personal").unwrap();
        let wide = format!("{GMAIL_READONLY} {CALENDAR_EVENTS}");
        let error = token(&wide).save(&account, TokenKind::Read).unwrap_err();
        assert_eq!(error.class(), "scope");
        assert!(!account.token_path(TokenKind::Read).exists());
        assert!(!account.dir().exists(), "not even the directory is created");
        let error = token(GMAIL_READONLY)
            .save(&account, TokenKind::Write)
            .unwrap_err();
        assert_eq!(error.class(), "scope");
        assert!(!account.token_path(TokenKind::Write).exists());
    }

    #[test]
    fn a_token_file_that_gained_a_scope_is_refused_on_load() {
        let scratch = Scratch::new("google-store-load").unwrap();
        let account = Account::open(scratch.path(), "personal").unwrap();
        token(GMAIL_READONLY)
            .save(&account, TokenKind::Read)
            .unwrap();
        let path = account.token_path(TokenKind::Read);
        let text = std::fs::read_to_string(&path).unwrap();
        let edited = text.replace(
            GMAIL_READONLY,
            &format!("{GMAIL_READONLY} https://www.googleapis.com/auth/gmail.modify"),
        );
        std::fs::write(&path, edited).unwrap();
        let error = Token::load(&account, TokenKind::Read).unwrap_err();
        assert_eq!(error.class(), "scope");
    }

    #[test]
    fn a_token_file_open_to_others_is_refused() {
        let scratch = Scratch::new("google-store-open").unwrap();
        let account = Account::open(scratch.path(), "personal").unwrap();
        token(GMAIL_READONLY)
            .save(&account, TokenKind::Read)
            .unwrap();
        let path = account.token_path(TokenKind::Read);
        std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o640)).unwrap();
        match Token::load(&account, TokenKind::Read).unwrap_err() {
            Error::File {
                problem: FileProblem::TooOpen(0o640),
                ..
            } => {}
            other => panic!("{other}"),
        }
    }

    #[test]
    fn missing_and_malformed_files_say_so() {
        let scratch = Scratch::new("google-store-bad").unwrap();
        let account = Account::open(scratch.path(), "personal").unwrap();
        match Token::load(&account, TokenKind::Read).unwrap_err() {
            Error::File {
                problem: FileProblem::Missing,
                ..
            } => {}
            other => panic!("{other}"),
        }
        account.ensure_dir().unwrap();
        let path = account.token_path(TokenKind::Read);
        for body in ["not json", "[]", "{\"access_token\":\"a\"}"] {
            std::fs::write(&path, body).unwrap();
            std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o600)).unwrap();
            match Token::load(&account, TokenKind::Read).unwrap_err() {
                Error::File {
                    problem: FileProblem::Malformed(_),
                    ..
                } => {}
                other => panic!("{body}: {other}"),
            }
        }
    }

    fn write_client(account: &Account, body: &str, mode: u32) {
        account.ensure_dir().unwrap();
        let path = account.client_secret_path();
        std::fs::write(&path, body).unwrap();
        std::fs::set_permissions(&path, std::fs::Permissions::from_mode(mode)).unwrap();
    }

    #[test]
    fn the_client_secret_is_read_from_the_installed_section() {
        let scratch = Scratch::new("google-store-client").unwrap();
        let account = Account::open(scratch.path(), "personal").unwrap();
        write_client(
            &account,
            r#"{"installed":{"client_id":"id-1","client_secret":"fake-client-secret","project_id":"p"}}"#,
            0o600,
        );
        let client = ClientSecret::load(&account).unwrap();
        assert_eq!(client.client_id, "id-1");
        assert_eq!(client.client_secret.expose(), "fake-client-secret");
        assert!(!format!("{client:?}").contains("fake-client-secret"));
    }

    #[test]
    fn a_group_or_world_readable_client_secret_is_refused() {
        let scratch = Scratch::new("google-store-client-open").unwrap();
        let account = Account::open(scratch.path(), "personal").unwrap();
        let body = r#"{"installed":{"client_id":"i","client_secret":"s"}}"#;
        for loose in [0o644, 0o640, 0o604, 0o660] {
            write_client(&account, body, loose);
            match ClientSecret::load(&account).unwrap_err() {
                Error::File {
                    problem: FileProblem::TooOpen(found),
                    ..
                } => assert_eq!(found, loose),
                other => panic!("{loose:o}: {other}"),
            }
        }
        write_client(&account, body, 0o400);
        assert!(ClientSecret::load(&account).is_ok());
    }

    #[test]
    fn a_web_client_and_a_client_without_a_secret_are_named() {
        let scratch = Scratch::new("google-store-client-kind").unwrap();
        let account = Account::open(scratch.path(), "personal").unwrap();
        write_client(
            &account,
            r#"{"web":{"client_id":"i","client_secret":"s"}}"#,
            0o600,
        );
        let text = ClientSecret::load(&account).unwrap_err().to_string();
        assert!(text.contains("Desktop"), "{text}");
        write_client(&account, r#"{"installed":{"client_id":"i"}}"#, 0o600);
        assert!(ClientSecret::load(&account).is_err());
    }

    #[test]
    fn a_token_prints_without_its_secrets() {
        let shown = format!("{:?}", token(GMAIL_READONLY));
        assert!(shown.contains("redacted") && shown.contains("gmail.readonly"));
        assert!(!shown.contains("access-token-value") && !shown.contains("refresh-token-value"));
    }

    #[test]
    fn freshness_leaves_a_margin() {
        let t = token(GMAIL_READONLY);
        assert!(t.fresh_for(1_999_999_000, 120));
        assert!(!t.fresh_for(1_999_999_900, 120));
    }
}
