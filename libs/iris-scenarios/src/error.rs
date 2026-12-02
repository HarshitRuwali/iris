//! The one error type of the harness: a message that says what failed and where.

use std::fmt;

/// A harness failure, carried as the sentence the runner prints.
#[derive(Debug)]
pub struct Error(String);

impl Error {
    /// An error with `message`.
    pub fn new(message: impl Into<String>) -> Error {
        Error(message.into())
    }

    /// The message.
    pub fn message(&self) -> &str {
        &self.0
    }

    /// The same error with `context` in front: "context: message".
    pub fn context(self, context: impl fmt::Display) -> Error {
        Error(format!("{context}: {}", self.0))
    }
}

impl fmt::Display for Error {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.0)
    }
}

impl std::error::Error for Error {}

impl From<std::io::Error> for Error {
    fn from(e: std::io::Error) -> Error {
        Error(e.to_string())
    }
}

/// A result with the harness error.
pub type Result<T> = std::result::Result<T, Error>;

/// Add `context` to the error of `result`.
pub fn with_context<T, E: fmt::Display>(
    result: std::result::Result<T, E>,
    context: impl fmt::Display,
) -> Result<T> {
    result.map_err(|e| Error(format!("{context}: {e}")))
}

#[cfg(test)]
mod tests {
    use super::{with_context, Error};

    #[test]
    fn context_goes_in_front_of_the_message() {
        let e = Error::new("no such file").context("scenario a.json");
        assert_eq!(e.to_string(), "scenario a.json: no such file");
        let r: Result<(), &str> = Err("bad");
        assert_eq!(
            with_context(r, "step 3").unwrap_err().message(),
            "step 3: bad"
        );
    }
}
