//! What the command does with its options: read the message, check it, post it or ping, and turn
//! the result into the text and the exit status the Python client gave.
//!
//! The order of the checks is the Python client's, because the first one that fails is the one
//! reported: an empty message, then a target that is not `matrix` or `matrix:...`, then a message
//! that is too large, then the socket. `--ping` sends no message and checks none of them.

use crate::cli::{self, Options, Parsed};
use crate::help;
use iris_core::paths::Env;
use iris_matrix::wire::MAX_REQUEST_BYTES;
use iris_matrix::{socket_path, Client, Delivery, Error, Target, Usage};
use std::ffi::OsString;
use std::io::{Read, Write};
use std::path::PathBuf;
use std::time::Duration;

/// How a run ends when it does not send: the status and the line printed after `iris-matrix-send: `.
struct Stop {
    code: u8,
    text: String,
}

impl Stop {
    /// A request that was not sent because of how it was asked for: exit 2.
    fn usage(text: impl Into<String>) -> Stop {
        Stop {
            code: iris_matrix::error::EXIT_USAGE,
            text: text.into(),
        }
    }
}

impl From<Error> for Stop {
    fn from(error: Error) -> Stop {
        Stop {
            code: error.exit_code(),
            text: error.to_string(),
        }
    }
}

/// The one stderr line of a post the gateway queued for a retry. It has no `iris-matrix-send: `
/// prefix: it is not an error, and a caller can match it with `startswith("queued:")`.
pub const QUEUED_LINE: &str = "queued: the homeserver is unreachable; the gateway will retry";

/// The start of the one stderr line of a push that fell back to Matrix; the reason follows.
pub const FALLBACK_PREFIX: &str = "fell back to Matrix: ";

/// Print `text` and a newline. A closed pipe is the reader's business and does not change the
/// outcome of a post that has already happened, so a failure to write is dropped on purpose.
fn say(out: &mut dyn Write, text: &str) {
    let _ = writeln!(out, "{text}");
}

/// The message: the word given, or stdin when there is none or it is `-`. Stdin is read up to the
/// size limit and no further, so a message that cannot be sent is refused without reading the rest.
fn read_message(options: &Options, stdin: &mut dyn Read) -> Result<String, Stop> {
    if let Some(word) = options.message.as_deref().filter(|word| *word != "-") {
        return Ok(word.to_owned());
    }
    let mut bytes = Vec::new();
    let limit = u64::try_from(MAX_REQUEST_BYTES)
        .unwrap_or(u64::MAX)
        .saturating_add(1);
    stdin
        .take(limit)
        .read_to_end(&mut bytes)
        .map_err(|e| Stop {
            code: iris_matrix::error::EXIT_FAILED,
            text: format!("cannot read the message from stdin: {e}"),
        })?;
    if bytes.len() > MAX_REQUEST_BYTES {
        return Err(Error::Usage(Usage::TooLarge).into());
    }
    String::from_utf8(bytes).map_err(|_| Stop::usage("the message is not valid UTF-8"))
}

/// The timeout in seconds as a duration: above zero, finite and within what a clock can count.
fn timeout_of(seconds: f64) -> Result<Duration, Stop> {
    let usable = seconds > 0.0 && seconds.is_finite();
    match usable.then(|| Duration::try_from_secs_f64(seconds)) {
        Some(Ok(timeout)) => Ok(timeout),
        _ => Err(Error::Usage(Usage::Timeout).into()),
    }
}

/// The socket: `--socket` when it is not empty, else what the environment names.
fn client_for(options: &Options, env: &Env) -> Result<Client, Stop> {
    if let Some(path) = options.socket.as_deref().filter(|path| !path.is_empty()) {
        return Ok(Client::new(PathBuf::from(path)));
    }
    match socket_path(env) {
        Ok(path) => Ok(Client::new(path)),
        Err(e) => Err(Stop::usage(format!(
            "cannot work out the socket path ({e}): pass --socket"
        ))),
    }
}

/// Post the message, or ping (a ready ping is [`Delivery::Sent`]).
fn deliver(options: &Options, env: &Env, stdin: &mut dyn Read) -> Result<Delivery, Stop> {
    if options.ping {
        let client = client_for(options, env)?;
        let timeout = timeout_of(options.timeout)?;
        // only a channel target (`-t push`, `-t telegram:1`) changes what a ping asks; any other
        // target is ignored, as it always was
        return Ok(match Target::parse(&options.target) {
            Ok(target) if target.is_channel() => client.ping_target(&target, timeout)?,
            _ => {
                client.ping(timeout)?;
                Delivery::Sent
            }
        });
    }
    let message = read_message(options, stdin)?;
    if iris_matrix::wire::is_blank(&message) {
        return Err(Error::Usage(Usage::EmptyMessage).into());
    }
    let target = Target::parse(&options.target).map_err(|e| Error::Usage(Usage::Target(e)))?;
    let client = client_for(options, env)?;
    Ok(client.send(
        &target,
        &message,
        options.text_only,
        timeout_of(options.timeout)?,
    )?)
}

/// Run the command line `args` (without the program name) and return the exit status.
pub fn execute(
    args: &[OsString],
    env: &Env,
    stdin: &mut dyn Read,
    out: &mut dyn Write,
    err: &mut dyn Write,
) -> u8 {
    let words: Result<Vec<String>, _> = args.iter().map(|arg| arg.clone().into_string()).collect();
    let parsed = match words {
        Ok(words) => cli::parse(&words),
        Err(_) => Parsed::Error("an argument is not valid UTF-8".to_owned()),
    };
    let options = match parsed {
        Parsed::Run(options) => options,
        Parsed::Help => {
            let _ = write!(out, "{}", help::help());
            return 0;
        }
        Parsed::Error(message) => {
            let _ = write!(err, "{}", help::USAGE);
            say(err, &format!("iris-matrix-send: {message}"));
            return iris_matrix::error::EXIT_USAGE;
        }
    };
    match deliver(&options, env, stdin) {
        Ok(delivery) => {
            report(&delivery, &options, out, err);
            0
        }
        Err(stop) => {
            say(err, &format!("iris-matrix-send: {}", stop.text));
            stop.code
        }
    }
}

/// What the command prints for a delivery (every one of them exits 0).
fn report(delivery: &Delivery, options: &Options, out: &mut dyn Write, err: &mut dyn Write) {
    let word = if options.ping { "ready" } else { "sent" };
    match delivery {
        Delivery::Sent => {
            if !options.quiet {
                say(out, word);
            }
        }
        // exit 0 because the gateway took the post and will send it; nothing on stdout, so a
        // caller that reads "sent" there never takes a queued post for a delivered one
        Delivery::Queued => say(err, QUEUED_LINE),
        // a push that was still running at the gateway's budget: counted as sent, never retried
        Delivery::Unconfirmed { reason } => {
            if !options.quiet {
                say(out, word);
            }
            say(err, &format!("push unconfirmed: {reason}"));
        }
        // a push that went to the Matrix home room: still a success, with one line saying why
        Delivery::Fallback { reason, queued } => {
            if *queued {
                say(err, QUEUED_LINE);
            } else if !options.quiet {
                say(out, word);
            }
            say(err, &format!("{FALLBACK_PREFIX}{reason}"));
        }
    }
}

#[cfg(test)]
mod tests {
    use super::execute;
    use iris_core::paths::Env;
    use std::ffi::OsString;

    /// Run with `args` and `stdin`; the environment names a socket that is not there.
    fn run(args: &[&str], stdin: &[u8]) -> (u8, String, String) {
        let env = Env::from_pairs(
            [("HERMES_MATRIX_OUTBOX", "/nonexistent-dir/iris/s.sock")],
            Some(1),
        );
        let args: Vec<OsString> = args.iter().map(OsString::from).collect();
        let (mut out, mut err) = (Vec::new(), Vec::new());
        let code = execute(&args, &env, &mut &*stdin, &mut out, &mut err);
        (
            code,
            String::from_utf8(out).unwrap(),
            String::from_utf8(err).unwrap(),
        )
    }

    #[test]
    fn the_checks_run_in_the_python_clients_order() {
        // empty message before a bad target
        let (code, _, err) = run(&["-t", "telegram:1"], b"  ");
        assert_eq!(
            (
                code,
                err.ends_with("iris-matrix-send: the message is empty\n")
            ),
            (2, true),
            "{err}"
        );
        let (code, _, err) = run(&["-t", "Telegram:1", "hi"], b"");
        assert_eq!(code, 2);
        assert!(
            err.ends_with(
                "iris-matrix-send: the target must be 'matrix', 'matrix:<room>[:<thread>]', 'push', '<platform>' or '<platform>:<chat_id>'\n"
            ),
            "{err}"
        );
        // a bad target before the socket, which would be exit 3
        let (code, _, _) = run(&["-t", "matrix", "hi"], b"");
        assert_eq!(code, 3);
    }

    #[test]
    fn a_ping_checks_no_message_and_no_target() {
        let (code, out, err) = run(&["--ping", "-t", "Telegram:1", ""], b"");
        assert_eq!((code, out.as_str()), (3, ""));
        assert!(
            err.contains("no gateway at /nonexistent-dir/iris/s.sock (FileNotFoundError)"),
            "{err}"
        );
    }

    #[test]
    fn a_usage_error_prints_the_usage_then_the_reason() {
        let (code, out, err) = run(&["--bogus"], b"");
        assert_eq!((code, out.as_str()), (2, ""));
        assert!(err.starts_with("usage: iris-matrix-send [-h]"), "{err}");
        assert!(
            err.ends_with("iris-matrix-send: unrecognized arguments: --bogus\n"),
            "{err}"
        );
    }

    #[test]
    fn the_help_goes_to_stdout_with_status_0() {
        let (code, out, err) = run(&["--help"], b"");
        assert_eq!((code, err.as_str()), (0, ""));
        assert!(
            out.contains("--socket SOCKET") && out.contains("--timeout TIMEOUT"),
            "{out}"
        );
    }

    #[test]
    fn a_timeout_that_is_not_a_positive_number_is_a_usage_error() {
        for bad in ["0", "-1", "nan", "inf", "1e300"] {
            let (code, _, err) = run(&["--timeout", bad, "hi"], b"");
            assert_eq!(code, 2, "{bad}: {err}");
            assert!(
                err.contains("the timeout must be above zero"),
                "{bad}: {err}"
            );
        }
        let (code, _, err) = run(&["--timeout", "0.5", "hi"], b"");
        assert_eq!(code, 3, "{err}");
    }

    #[test]
    fn stdin_that_is_not_utf8_or_is_too_large_is_refused_without_a_send() {
        let (code, _, err) = run(&[], b"a\xffb");
        assert_eq!(code, 2);
        assert!(
            err.ends_with("iris-matrix-send: the message is not valid UTF-8\n"),
            "{err}"
        );
        let big = vec![b'x'; 300 * 1024];
        let (code, _, err) = run(&["-"], &big);
        assert_eq!(code, 2);
        assert!(err.contains("too large"), "{err}");
    }

    #[test]
    fn an_argument_that_is_not_utf8_is_a_usage_error() {
        use std::os::unix::ffi::OsStringExt;
        let env = Env::from_pairs([("HERMES_MATRIX_OUTBOX", "/nonexistent-dir/s")], Some(1));
        let args = [OsString::from_vec(vec![0xff, 0xfe])];
        let (mut out, mut err) = (Vec::new(), Vec::new());
        assert_eq!(execute(&args, &env, &mut &b""[..], &mut out, &mut err), 2);
        assert!(String::from_utf8(err)
            .unwrap()
            .contains("an argument is not valid UTF-8"));
    }

    #[test]
    fn an_environment_with_no_socket_path_asks_for_socket() {
        let env = Env::from_pairs(std::iter::empty::<(&str, &str)>(), None);
        let (mut out, mut err) = (Vec::new(), Vec::new());
        let args = [OsString::from("hi")];
        assert_eq!(execute(&args, &env, &mut &b""[..], &mut out, &mut err), 2);
        assert!(String::from_utf8(err).unwrap().contains("pass --socket"));
    }
}
