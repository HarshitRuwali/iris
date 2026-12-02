//! The command line of `iris-relay`.
//!
//! There are two ways to run it, and both only watch:
//!
//! ```text
//! iris-relay --shadow [--once] [--from <session>] [--interval <seconds>] [--env-file <path>]
//! iris-relay compare [--lines <file|->] [--journal <file|->] [--only-differ]
//! ```
//!
//! With neither (no arguments, or only flags that start nothing) it prints the usage and exits 2.
//! There is no mode that acts: the binary contains no code that speaks, plays, posts, calls a
//! gateway or touches the spool, so there is nothing to start by accident.

use std::path::PathBuf;
use std::time::Duration;

/// Every long option the program has, for the usage text and for the docs checks that read this
/// file.
pub const OPTIONS: &[&str] = &[
    "--shadow",
    "--once",
    "--from",
    "--interval",
    "--env-file",
    "--lines",
    "--journal",
    "--only-differ",
    "--help",
];

/// The usage text.
pub const USAGE: &str = "\
usage: iris-relay --shadow [--once] [--from <session>] [--interval <seconds>] [--env-file <path>]
       iris-relay compare [--lines <file|->] [--journal <file|->] [--only-differ]

iris-relay only watches. It has no mode that speaks, plays, posts or calls a gateway.

  --shadow         watch the sessions the voice relay keeps in voice-notes/, decide what it
                   would do with each, and print one line per session. Nothing is acted on and
                   no file of the spool or data directory is touched.
  --once           process the sessions there are and exit (default: keep watching)
  --from <session> start after this session, in milliseconds (0 replays everything kept);
                   the stored state is not used and the model starts empty
  --interval <s>   seconds between two looks at the directory (default 2)
  --env-file <p>   fill in settings the process environment lacks from this KEY=value file
  compare          pair the shadow's lines with the voice relay's journal and report, per
                   session, whether they agree
  --lines <f|->    the shadow's lines (default: the shadow lines found in the journal input)
  --journal <f|->  the voice relay's journal text, as journalctl -o cat prints it (default: stdin)
  --only-differ    print only the sessions that differ or cannot be compared, and the totals
  --help           this text
";

/// What was asked for.
#[derive(Debug, PartialEq)]
pub enum Command {
    /// `--shadow`.
    Shadow(ShadowArgs),
    /// `compare`.
    Compare(CompareArgs),
    /// `--help`.
    Help,
}

/// The options of `--shadow`.
#[derive(Debug, PartialEq)]
pub struct ShadowArgs {
    /// `--once`.
    pub once: bool,
    /// `--from`.
    pub from: Option<u64>,
    /// `--interval`.
    pub interval: Duration,
    /// `--env-file`.
    pub env_file: Option<PathBuf>,
}

/// The options of `compare`.
#[derive(Debug, PartialEq)]
pub struct CompareArgs {
    /// `--lines`: a file, or `-` for standard input.
    pub lines: Option<String>,
    /// `--journal`: a file, or `-` for standard input.
    pub journal: Option<String>,
    /// `--only-differ`.
    pub only_differ: bool,
}

/// An argument the program cannot use, with the reason.
#[derive(Debug, PartialEq, Eq)]
pub struct UsageError(pub String);

fn fail<T>(why: impl Into<String>) -> Result<T, UsageError> {
    Err(UsageError(why.into()))
}

/// The value after the option at `at`.
fn value<'a>(args: &'a [String], at: usize, option: &str) -> Result<&'a str, UsageError> {
    match args.get(at + 1) {
        Some(v) => Ok(v.as_str()),
        None => fail(format!("{option} needs a value")),
    }
}

/// Read the arguments (without the program name).
pub fn parse(args: &[String]) -> Result<Command, UsageError> {
    match args.first().map(String::as_str) {
        None => fail("nothing to do: give --shadow or compare"),
        Some("--help" | "-h") => Ok(Command::Help),
        Some("compare") => parse_compare(args.get(1..).unwrap_or_default()),
        Some(_) => parse_shadow(args),
    }
}

/// `--from`: a number of milliseconds.
fn parse_from(value: &str) -> Result<u64, UsageError> {
    value.parse::<u64>().or_else(|_| {
        fail(format!(
            "--from needs a number of milliseconds, not {value:?}"
        ))
    })
}

/// `--interval`: seconds from 0.05 to 3600.
fn parse_interval(value: &str) -> Result<Duration, UsageError> {
    match value.parse::<f64>() {
        Ok(s) if s.is_finite() && (0.05..=3600.0).contains(&s) => Ok(Duration::from_secs_f64(s)),
        _ => fail(format!(
            "--interval needs seconds from 0.05 to 3600, not {value:?}"
        )),
    }
}

/// What one argument of `--shadow` came to.
enum Step {
    /// An option that used this many arguments.
    Used(usize),
    /// The `--shadow` switch itself.
    Switch,
    /// A request for the usage text.
    Help,
}

/// The argument at `at` of `--shadow`, applied to `parsed`.
fn shadow_option(args: &[String], at: usize, parsed: &mut ShadowArgs) -> Result<Step, UsageError> {
    let arg = args.get(at).map_or("", String::as_str);
    match arg {
        "--shadow" => Ok(Step::Switch),
        "--help" | "-h" => Ok(Step::Help),
        "--once" => {
            parsed.once = true;
            Ok(Step::Used(1))
        }
        "--from" => {
            parsed.from = Some(parse_from(value(args, at, "--from")?)?);
            Ok(Step::Used(2))
        }
        "--interval" => {
            parsed.interval = parse_interval(value(args, at, "--interval")?)?;
            Ok(Step::Used(2))
        }
        "--env-file" => {
            parsed.env_file = Some(PathBuf::from(value(args, at, "--env-file")?));
            Ok(Step::Used(2))
        }
        other => fail(format!("unknown argument {other:?}")),
    }
}

fn parse_shadow(args: &[String]) -> Result<Command, UsageError> {
    let mut shadow = false;
    let mut parsed = ShadowArgs {
        once: false,
        from: None,
        interval: Duration::from_secs(2),
        env_file: None,
    };
    let mut at = 0;
    while at < args.len() {
        match shadow_option(args, at, &mut parsed)? {
            Step::Help => return Ok(Command::Help),
            Step::Switch => {
                shadow = true;
                at += 1;
            }
            Step::Used(count) => at += count,
        }
    }
    if !shadow {
        return fail("nothing to do: give --shadow or compare");
    }
    Ok(Command::Shadow(parsed))
}

fn parse_compare(args: &[String]) -> Result<Command, UsageError> {
    let mut parsed = CompareArgs {
        lines: None,
        journal: None,
        only_differ: false,
    };
    let mut at = 0;
    while let Some(arg) = args.get(at) {
        match arg.as_str() {
            "--lines" => {
                parsed.lines = Some(value(args, at, "--lines")?.to_string());
                at += 1;
            }
            "--journal" => {
                parsed.journal = Some(value(args, at, "--journal")?.to_string());
                at += 1;
            }
            "--only-differ" => parsed.only_differ = true,
            "--help" | "-h" => return Ok(Command::Help),
            other => return fail(format!("unknown argument {other:?} for compare")),
        }
        at += 1;
    }
    if parsed.lines.as_deref() == Some("-") && parsed.journal.as_deref() == Some("-") {
        return fail("only one of --lines and --journal can read standard input");
    }
    Ok(Command::Compare(parsed))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn args(list: &[&str]) -> Vec<String> {
        list.iter().map(|s| (*s).to_string()).collect()
    }

    #[test]
    fn with_no_mode_it_is_a_usage_error_so_nothing_can_start_by_accident() {
        for list in [
            &[][..],
            &["--once"],
            &["--from", "5"],
            &["--env-file", "x"],
            &["--interval", "3"],
            &["serve"],
            &["run"],
            &["--act"],
            &["--live"],
        ] {
            assert!(parse(&args(list)).is_err(), "{list:?}");
        }
    }

    #[test]
    fn shadow_takes_its_options() {
        let parsed = parse(&args(&[
            "--shadow",
            "--once",
            "--from",
            "1700",
            "--interval",
            "0.5",
            "--env-file",
            "/e",
        ]));
        assert_eq!(
            parsed,
            Ok(Command::Shadow(ShadowArgs {
                once: true,
                from: Some(1700),
                interval: Duration::from_millis(500),
                env_file: Some(PathBuf::from("/e")),
            }))
        );
        assert_eq!(
            parse(&args(&["--shadow"])),
            Ok(Command::Shadow(ShadowArgs {
                once: false,
                from: None,
                interval: Duration::from_secs(2),
                env_file: None,
            }))
        );
        // the option order does not matter
        assert!(matches!(
            parse(&args(&["--once", "--shadow"])),
            Ok(Command::Shadow(ShadowArgs { once: true, .. }))
        ));
    }

    #[test]
    fn bad_values_and_unknown_options_are_refused() {
        for list in [
            &["--shadow", "--from"][..],
            &["--shadow", "--from", "soon"],
            &["--shadow", "--from", "-1"],
            &["--shadow", "--interval", "0"],
            &["--shadow", "--interval", "nan"],
            &["--shadow", "--interval", "99999"],
            &["--shadow", "--interval", "fast"],
            &["--shadow", "--env-file"],
            &["--shadow", "--frobnicate"],
            &["--shadow", "extra"],
        ] {
            assert!(parse(&args(list)).is_err(), "{list:?}");
        }
    }

    #[test]
    fn compare_takes_files_and_standard_input() {
        assert_eq!(
            parse(&args(&[
                "compare",
                "--lines",
                "a",
                "--journal",
                "-",
                "--only-differ"
            ])),
            Ok(Command::Compare(CompareArgs {
                lines: Some("a".into()),
                journal: Some("-".into()),
                only_differ: true,
            }))
        );
        assert_eq!(
            parse(&args(&["compare"])),
            Ok(Command::Compare(CompareArgs {
                lines: None,
                journal: None,
                only_differ: false,
            }))
        );
        assert!(parse(&args(&["compare", "--lines", "-", "--journal", "-"])).is_err());
        assert!(parse(&args(&["compare", "--lines"])).is_err());
        assert!(parse(&args(&["compare", "--shadow"])).is_err());
    }

    #[test]
    fn help_is_read_in_order_so_an_option_can_take_it_as_its_value() {
        // `--env-file --help` names a file called --help; only a lone --help asks for the usage
        assert!(matches!(
            parse(&args(&["--shadow", "--env-file", "--help"])),
            Ok(Command::Shadow(ShadowArgs {
                env_file: Some(_),
                ..
            }))
        ));
        assert!(parse(&args(&["--shadow", "--from", "--help"])).is_err());
        assert_eq!(
            parse(&args(&["--shadow", "--once", "-h"])),
            Ok(Command::Help)
        );
    }

    #[test]
    fn help_is_asked_for_by_name() {
        assert_eq!(parse(&args(&["--help"])), Ok(Command::Help));
        assert_eq!(parse(&args(&["-h"])), Ok(Command::Help));
        assert_eq!(parse(&args(&["compare", "--help"])), Ok(Command::Help));
        assert_eq!(parse(&args(&["--shadow", "--help"])), Ok(Command::Help));
    }

    #[test]
    fn every_option_the_usage_shows_is_in_the_table_and_the_reverse() {
        for option in OPTIONS {
            assert!(USAGE.contains(option), "{option} is not in the usage text");
        }
        let in_usage: Vec<&str> = USAGE
            .split(|c: char| !(c.is_ascii_alphanumeric() || c == '-'))
            .filter(|w| w.starts_with("--") && w.len() > 2)
            .collect();
        for word in in_usage {
            assert!(
                OPTIONS.contains(&word),
                "{word} is in the usage but not the table"
            );
        }
    }
}
