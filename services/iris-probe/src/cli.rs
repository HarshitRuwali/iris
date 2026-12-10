//! The command line.

use crate::suite::Driver;

/// The text `--help` prints.
pub const HELP: &str = "\
iris-probe: test Iris end to end the way a person uses her, score the answers, post a scorecard.

usage:
  iris-probe run [--suite PATH] [--only ID]... [--driver matrix|voice] [--post] [--dry-run]
  iris-probe check
  iris-probe history [-n N]
  iris-probe --help | --version

run      send the suite's cases, judge the answers, print one JSON line per case and one for
         the run, and add the run to the history. --suite defaults to
         ~/.config/iris/probe-suite.toml. --only keeps the named cases (repeat it, or give
         a comma list); --driver keeps one driver's cases. --post sends a short scorecard
         to the home room through the matrix-outbox socket. --dry-run prints the cases it
         would send, checks the configuration, and sends and records nothing.
check    the credentials file is readable and mode 0600, the probe room holds both accounts,
         the voice spool is writable and the relay's journal can be read.
history  the last N runs (default 10), newest last.

environment:
  IRIS_PROBE_CONFIG   the Matrix credentials file (default ~/.config/iris/probe-matrix.json)
  IRIS_DATA_DIR       the data directory (default ~/.local/share/iris): the voice spool is
                      voice-spool/ and the history probe/history.jsonl

exit status: 0 every case passed (or was skipped), 1 a case failed or a check did not hold,
2 a usage or configuration error.
";

/// What was asked for.
#[derive(Debug, PartialEq)]
pub enum Command {
    /// `run`.
    Run {
        /// The suite file, when given.
        suite: Option<String>,
        /// The cases to keep; empty keeps all.
        only: Vec<String>,
        /// The driver to keep.
        driver: Option<Driver>,
        /// Post the scorecard.
        post: bool,
        /// Send nothing.
        dry_run: bool,
    },
    /// `check`.
    Check,
    /// `history`.
    History {
        /// How many runs.
        n: usize,
    },
    /// `--help`.
    Help,
    /// `--version`.
    Version,
}

fn value<'a>(args: &'a [String], i: usize, flag: &str) -> Result<&'a str, String> {
    args.get(i + 1)
        .map(String::as_str)
        .ok_or_else(|| format!("{flag} needs a value"))
}

/// Read the arguments (without the program name).
pub fn parse(args: &[String]) -> Result<Command, String> {
    let Some(first) = args.first() else {
        return Err("no command".to_owned());
    };
    match first.as_str() {
        "-h" | "--help" | "help" => Ok(Command::Help),
        "-V" | "--version" => Ok(Command::Version),
        "check" => match args.get(1) {
            None => Ok(Command::Check),
            Some(extra) => Err(format!("check takes no argument, got {extra}")),
        },
        "history" => parse_history(&args[1..]),
        "run" => parse_run(&args[1..]),
        other => Err(format!("unknown command {other}")),
    }
}

fn parse_history(args: &[String]) -> Result<Command, String> {
    let mut n = 10;
    let mut i = 0;
    while i < args.len() {
        match args[i].as_str() {
            "-n" => {
                let word = value(args, i, "-n")?;
                n = word
                    .parse::<usize>()
                    .ok()
                    .filter(|n| *n > 0)
                    .ok_or_else(|| format!("-n needs a number above zero, got {word}"))?;
                i += 2;
            }
            other => return Err(format!("history: unknown argument {other}")),
        }
    }
    Ok(Command::History { n })
}

fn parse_run(args: &[String]) -> Result<Command, String> {
    let (mut suite, mut only, mut driver) = (None, Vec::new(), None);
    let (mut post, mut dry_run) = (false, false);
    let mut i = 0;
    while i < args.len() {
        match args[i].as_str() {
            "--suite" => {
                suite = Some(value(args, i, "--suite")?.to_owned());
                i += 2;
            }
            "--only" => {
                only.extend(
                    value(args, i, "--only")?
                        .split(',')
                        .filter(|id| !id.is_empty())
                        .map(str::to_owned),
                );
                i += 2;
            }
            "--driver" => {
                driver = Some(match value(args, i, "--driver")? {
                    "matrix" => Driver::Matrix,
                    "voice" => Driver::Voice,
                    other => return Err(format!("--driver is matrix or voice, got {other}")),
                });
                i += 2;
            }
            "--post" => {
                post = true;
                i += 1;
            }
            "--dry-run" => {
                dry_run = true;
                i += 1;
            }
            other => return Err(format!("run: unknown argument {other}")),
        }
    }
    Ok(Command::Run {
        suite,
        only,
        driver,
        post,
        dry_run,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    fn words(line: &str) -> Vec<String> {
        line.split_whitespace().map(str::to_owned).collect()
    }

    #[test]
    fn run_reads_every_option() {
        let got = parse(&words(
            "run --suite s.toml --only a,b --only c --driver voice --post --dry-run",
        ))
        .unwrap();
        assert_eq!(
            got,
            Command::Run {
                suite: Some("s.toml".to_owned()),
                only: vec!["a".to_owned(), "b".to_owned(), "c".to_owned()],
                driver: Some(Driver::Voice),
                post: true,
                dry_run: true,
            }
        );
    }

    #[test]
    fn the_other_commands_read() {
        assert_eq!(parse(&words("check")).unwrap(), Command::Check);
        assert_eq!(
            parse(&words("history -n 3")).unwrap(),
            Command::History { n: 3 }
        );
        assert_eq!(
            parse(&words("history")).unwrap(),
            Command::History { n: 10 }
        );
        assert_eq!(parse(&words("--help")).unwrap(), Command::Help);
        assert_eq!(parse(&words("--version")).unwrap(), Command::Version);
    }

    #[test]
    fn bad_usage_is_an_error_with_the_reason() {
        for (line, want) in [
            ("", "no command"),
            ("dance", "unknown command"),
            ("run --driver fax", "matrix or voice"),
            ("run --suite", "needs a value"),
            ("run --nope", "unknown argument"),
            ("history -n 0", "above zero"),
            ("history -n x", "above zero"),
            ("check now", "no argument"),
        ] {
            let err = parse(&words(line)).unwrap_err();
            assert!(err.contains(want), "{line:?} gave {err:?}");
        }
    }

    #[test]
    fn the_help_names_every_flag_the_parser_takes() {
        for flag in ["--suite", "--only", "--driver", "--post", "--dry-run", "-n"] {
            assert!(HELP.contains(flag), "{flag}");
        }
    }
}
