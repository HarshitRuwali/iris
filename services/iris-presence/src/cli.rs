//! The command line, read the way Python's `argparse` read it for the program this replaces:
//!
//! ```text
//! iris-presence [-h] {tick,status,away,home,auto} ...
//! iris-presence tick [-h] [--dry-run]
//! iris-presence status [-h] [--json]
//! iris-presence away [-h] [--until UNTIL] [--for FOR_DAYS] [{day,days}]
//! iris-presence home [-h]
//! iris-presence auto [-h]
//! ```
//!
//! The rules that matter, all argparse's: a long option may be shortened to any prefix
//! (`--dry` is `--dry-run`, `--j` is `--json`); `--opt=value` gives an option its value; `--` ends
//! the options; an argument that starts like a negative number, has a space in it or is a lone
//! `-` is a word; an unknown option or a stray word is collected and reported at the end as
//! `unrecognized arguments`; `-h` prints the help of the command it follows, at once, so a
//! mistake after it is never seen.

use crate::help::*;
use crate::pytext::{int, repr};

/// What a command line asks for.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Command {
    Tick {
        dry_run: bool,
    },
    Status {
        json: bool,
    },
    Away {
        until: Option<String>,
        for_days: Option<i64>,
    },
    Home,
    Auto,
}

/// What reading the command line came to.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Parsed {
    /// Do this.
    Run(Command),
    /// Print `stdout` and `stderr` and exit with `code` (help is 0, a usage error 2).
    Exit {
        code: i32,
        stdout: String,
        stderr: String,
    },
}

/// One option of a command: its long name, whether it takes a value, and the name an error
/// gives it.
struct Opt {
    long: &'static str,
    takes_value: bool,
    shown: &'static str,
}

const HELP_OPT: Opt = Opt {
    long: "--help",
    takes_value: false,
    shown: "-h/--help",
};
const CMDS: [&str; 5] = ["tick", "status", "away", "home", "auto"];

/// The options of a command, help first.
fn options(cmd: &str) -> Vec<Opt> {
    let extra: Vec<Opt> = match cmd {
        "tick" => vec![Opt {
            long: "--dry-run",
            takes_value: false,
            shown: "--dry-run",
        }],
        "status" => vec![Opt {
            long: "--json",
            takes_value: false,
            shown: "--json",
        }],
        "away" => vec![
            Opt {
                long: "--until",
                takes_value: true,
                shown: "--until",
            },
            Opt {
                long: "--for",
                takes_value: true,
                shown: "--for",
            },
        ],
        _ => Vec::new(),
    };
    std::iter::once(HELP_OPT).chain(extra).collect()
}

/// The usage and help of a command (`""` is the program itself).
fn texts(cmd: &str) -> (&'static str, &'static str) {
    match cmd {
        "tick" => (TICK_USAGE, TICK_HELP),
        "status" => (STATUS_USAGE, STATUS_HELP),
        "away" => (AWAY_USAGE, AWAY_HELP),
        "home" => (HOME_USAGE, HOME_HELP),
        "auto" => (AUTO_USAGE, AUTO_HELP),
        _ => (MAIN_USAGE, MAIN_HELP),
    }
}

/// `usage`, then `prog: error: message`, exit 2.
fn usage_error(cmd: &str, message: &str) -> Parsed {
    let prog = if cmd.is_empty() {
        "iris-presence".to_owned()
    } else {
        format!("iris-presence {cmd}")
    };
    Parsed::Exit {
        code: 2,
        stdout: String::new(),
        stderr: format!("{}\n{prog}: error: {message}\n", texts(cmd).0),
    }
}

/// What one argument is to a command.
enum Arg {
    Word,
    /// An option: its index in the command's list, and the value glued on with `=` or, for a
    /// short flag, the rest of the word.
    Opt(usize, Option<String>),
    Unknown,
}

/// argparse's test for a word that only looks like an option: a negative number, or text with a
/// space in it.
fn looks_like_word(arg: &str) -> bool {
    let digits = arg.strip_prefix('-').unwrap_or("");
    let negative = !digits.is_empty()
        && (digits.chars().all(|c| c.is_ascii_digit())
            || digits.split_once('.').is_some_and(|(whole, frac)| {
                whole.chars().all(|c| c.is_ascii_digit())
                    && !frac.is_empty()
                    && frac.chars().all(|c| c.is_ascii_digit())
            }));
    negative || arg.contains(' ')
}

/// `-h` with `rest` glued on, as argparse reads it: the help shows at once unless the next
/// character is `=` or `-`, which make an `ignored explicit argument` error (for `=` the value
/// is what follows it); another `h` is `-h` again.
fn short_help(rest: &str) -> Arg {
    let mut rest = rest;
    loop {
        match rest.chars().next() {
            Some('=') => return Arg::Opt(0, Some(rest[1..].to_owned())),
            Some('-') => return Arg::Opt(0, Some(rest.to_owned())),
            Some('h') => rest = &rest[1..],
            _ => return Arg::Opt(0, None),
        }
    }
}

fn classify(arg: &str, opts: &[Opt]) -> Arg {
    if !arg.starts_with('-') || arg.len() == 1 || arg == "--" {
        return Arg::Word;
    }
    let long_names = || opts.iter().enumerate().map(|(i, o)| (i, o.long));
    if arg == "-h" {
        return Arg::Opt(0, None);
    }
    if let Some((i, _)) = long_names().find(|(_, name)| *name == arg) {
        return Arg::Opt(i, None);
    }
    if let Some((name, value)) = arg.split_once('=') {
        if let Some((i, _)) = long_names().find(|(_, long)| *long == name) {
            return Arg::Opt(i, Some(value.to_owned()));
        }
    }
    if arg.starts_with("--") {
        let (prefix, value) = arg
            .split_once('=')
            .map_or((arg, None), |(p, v)| (p, Some(v.to_owned())));
        if let Some((i, _)) = long_names().find(|(_, long)| long.starts_with(prefix)) {
            return Arg::Opt(i, value);
        }
    } else if let Some(rest) = arg.strip_prefix("-h") {
        return short_help(rest);
    }
    if looks_like_word(arg) {
        Arg::Word
    } else {
        Arg::Unknown
    }
}

/// What `arg` is: a word when the options have ended (after `--`), else what [`classify`] says.
fn kind_of(arg: &str, words_only: bool, opts: &[Opt]) -> Arg {
    if words_only {
        Arg::Word
    } else {
        classify(arg, opts)
    }
}

/// The result of reading the arguments after a command word.
struct Sub {
    command: Command,
    extras: Vec<String>,
}

/// What the arguments of one command have set so far.
#[derive(Default)]
struct Seen {
    dry_run: bool,
    json: bool,
    until: Option<String>,
    for_days: Option<i64>,
    unit_seen: bool,
    extras: Vec<String>,
}

/// The error for an option that takes no value but was given one with `=`.
fn ignored_explicit(cmd: &str, shown: &str, rest: &str) -> Parsed {
    usage_error(
        cmd,
        &format!("argument {shown}: ignored explicit argument {}", repr(rest)),
    )
}

/// A word: the unit of `away`, or a stray word.
fn take_word(cmd: &str, arg: &str, seen: &mut Seen) -> Result<(), Parsed> {
    if cmd != "away" || seen.unit_seen {
        seen.extras.push(arg.to_owned());
        return Ok(());
    }
    seen.unit_seen = true;
    if arg == "day" || arg == "days" {
        return Ok(());
    }
    let msg = format!(
        "argument unit: invalid choice: {} (choose from 'day', 'days')",
        repr(arg)
    );
    Err(usage_error(cmd, &msg))
}

/// The value of an option: glued on with `=`, else the next word.
fn option_value(
    cmd: &str,
    opt: &Opt,
    explicit: Option<String>,
    args: &[String],
    i: &mut usize,
    opts: &[Opt],
) -> Result<String, Parsed> {
    if let Some(value) = explicit {
        return Ok(value);
    }
    match args.get(*i) {
        Some(next) if next != "--" && matches!(classify(next, opts), Arg::Word) => {
            *i += 1;
            Ok(next.clone())
        }
        _ => Err(usage_error(
            cmd,
            &format!("argument {}: expected one argument", opt.shown),
        )),
    }
}

/// An option, with the value it takes; `i` moves past a value taken from the next word.
fn take_option(
    cmd: &str,
    opts: &[Opt],
    found: (usize, Option<String>),
    args: &[String],
    i: &mut usize,
    seen: &mut Seen,
) -> Result<(), Parsed> {
    let (idx, explicit) = found;
    let opt = &opts[idx];
    if !opt.takes_value || opt.long == "--help" {
        if let Some(rest) = explicit {
            return Err(ignored_explicit(cmd, opt.shown, &rest));
        }
        if opt.long == "--help" {
            return Err(Parsed::Exit {
                code: 0,
                stdout: texts(cmd).1.to_owned(),
                stderr: String::new(),
            });
        }
        seen.dry_run |= opt.long == "--dry-run";
        seen.json |= opt.long == "--json";
        return Ok(());
    }
    let value = option_value(cmd, opt, explicit, args, i, opts)?;
    if opt.long == "--until" {
        seen.until = Some(value);
        return Ok(());
    }
    let days = int(&value).ok_or_else(|| {
        usage_error(
            cmd,
            &format!("argument --for: invalid int value: {}", repr(&value)),
        )
    })?;
    seen.for_days = Some(days);
    Ok(())
}

/// Read the arguments of one command.
fn parse_sub(cmd: &str, args: &[String]) -> Result<Sub, Parsed> {
    let opts = options(cmd);
    let mut seen = Seen::default();
    let (mut i, mut words_only) = (0, false);
    while i < args.len() {
        let arg = &args[i];
        i += 1;
        match kind_of(arg, words_only, &opts) {
            Arg::Word if arg == "--" && !words_only => {
                words_only = true;
                // Only `away` has a positional for `--` to end the options of; elsewhere
                // argparse reports it with the words after it.
                if cmd != "away" {
                    seen.extras.push(arg.clone());
                }
            }
            Arg::Word => take_word(cmd, arg, &mut seen)?,
            Arg::Unknown => seen.extras.push(arg.clone()),
            Arg::Opt(idx, explicit) => {
                take_option(cmd, &opts, (idx, explicit), args, &mut i, &mut seen)?
            }
        }
    }
    let command = match cmd {
        "tick" => Command::Tick {
            dry_run: seen.dry_run,
        },
        "status" => Command::Status { json: seen.json },
        "away" => Command::Away {
            until: seen.until,
            for_days: seen.for_days,
        },
        "home" => Command::Home,
        _ => Command::Auto,
    };
    Ok(Sub {
        command,
        extras: seen.extras,
    })
}

/// Read the whole command line (without the program name).
pub fn parse(args: &[String]) -> Parsed {
    let top = [HELP_OPT];
    let mut extras = Vec::new();
    let (mut i, mut words_only) = (0, false);
    let mut chosen = None;
    while i < args.len() {
        let arg = &args[i];
        i += 1;
        let kind = kind_of(arg, words_only, &top);
        match kind {
            Arg::Word if arg == "--" && !words_only => words_only = true,
            Arg::Word => {
                chosen = Some(arg.as_str());
                break;
            }
            Arg::Unknown => extras.push(arg.clone()),
            Arg::Opt(_, Some(rest)) => {
                return usage_error(
                    "",
                    &format!(
                        "argument -h/--help: ignored explicit argument {}",
                        repr(&rest)
                    ),
                );
            }
            Arg::Opt(..) => {
                return Parsed::Exit {
                    code: 0,
                    stdout: MAIN_HELP.to_owned(),
                    stderr: String::new(),
                }
            }
        }
    }
    let Some(cmd) = chosen else {
        return usage_error("", "the following arguments are required: cmd");
    };
    if !CMDS.contains(&cmd) {
        let choices: Vec<String> = CMDS.iter().map(|c| repr(c)).collect();
        return usage_error(
            "",
            &format!(
                "argument cmd: invalid choice: {} (choose from {})",
                repr(cmd),
                choices.join(", ")
            ),
        );
    }
    match parse_sub(cmd, &args[i..]) {
        Err(done) => done,
        Ok(sub) => {
            extras.extend(sub.extras);
            if extras.is_empty() {
                Parsed::Run(sub.command)
            } else {
                usage_error("", &format!("unrecognized arguments: {}", extras.join(" ")))
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::{parse, Command, Parsed};

    fn argv(line: &str) -> Vec<String> {
        line.split_whitespace().map(str::to_owned).collect()
    }

    fn exit(line: &str) -> (i32, String, String) {
        match parse(&argv(line)) {
            Parsed::Exit {
                code,
                stdout,
                stderr,
            } => (code, stdout, stderr),
            Parsed::Run(cmd) => panic!("{line:?} ran {cmd:?}"),
        }
    }

    fn away(until: Option<&str>, for_days: Option<i64>) -> Parsed {
        Parsed::Run(Command::Away {
            until: until.map(str::to_owned),
            for_days,
        })
    }

    #[test]
    fn each_command_and_its_options_are_read() {
        let rows = [
            ("tick", Command::Tick { dry_run: false }),
            ("tick --dry-run", Command::Tick { dry_run: true }),
            ("tick --dry", Command::Tick { dry_run: true }),
            ("status --json", Command::Status { json: true }),
            ("status --j", Command::Status { json: true }),
            ("status", Command::Status { json: false }),
            ("home", Command::Home),
            ("auto", Command::Auto),
            ("-- tick", Command::Tick { dry_run: false }),
        ];
        for (line, want) in rows {
            assert_eq!(parse(&argv(line)), Parsed::Run(want), "{line}");
        }
    }

    #[test]
    fn away_takes_an_end_in_every_spelling() {
        let rows = [
            ("away", away(None, None)),
            ("away --for 7 days", away(None, Some(7))),
            ("away --for=3", away(None, Some(3))),
            ("away --f 2 day", away(None, Some(2))),
            ("away --for -1", away(None, Some(-1))),
            ("away --for +2", away(None, Some(2))),
            ("away --for 1_0", away(None, Some(10))),
            ("away --until tuesday", away(Some("tuesday"), None)),
            ("away --until=2026-12-05", away(Some("2026-12-05"), None)),
            ("away --u 2026-12-30", away(Some("2026-12-30"), None)),
            ("away days", away(None, None)),
            ("away -- days", away(None, None)),
        ];
        for (line, want) in rows {
            assert_eq!(parse(&argv(line)), want, "{line}");
        }
    }

    #[test]
    fn help_is_printed_for_the_command_it_follows_and_stops_the_reading() {
        for (line, first) in [
            ("-h", "usage: iris-presence [-h] {tick"),
            ("-h tick", "usage: iris-presence [-h] {tick"),
            ("tick -h", "usage: iris-presence tick [-h] [--dry-run]"),
            ("status --help", "usage: iris-presence status [-h] [--json]"),
            (
                "away -h --for",
                "usage: iris-presence away [-h] [--until UNTIL]",
            ),
            ("tick -hx", "usage: iris-presence tick [-h] [--dry-run]"),
            ("status -hjson", "usage: iris-presence status [-h] [--json]"),
            ("tick -hh", "usage: iris-presence tick [-h] [--dry-run]"),
            ("-hq", "usage: iris-presence [-h] {tick"),
            ("home -h", "usage: iris-presence home [-h]"),
            ("auto -h", "usage: iris-presence auto [-h]"),
            (
                "tick -h --dry-run",
                "usage: iris-presence tick [-h] [--dry-run]",
            ),
        ] {
            let (code, out, err) = exit(line);
            assert_eq!((code, err.as_str()), (0, ""), "{line}");
            assert!(out.starts_with(first), "{line}: {out}");
        }
    }

    #[test]
    fn mistakes_are_exit_2_with_the_usage_and_argparses_words() {
        let main_usage = "usage: iris-presence [-h] {tick,status,away,home,auto} ...";
        let away_usage =
            "usage: iris-presence away [-h] [--until UNTIL] [--for FOR_DAYS] [{day,days}]";
        let rows = [
            ("", format!("{main_usage}\niris-presence: error: the following arguments are required: cmd\n")),
            ("-x", format!("{main_usage}\niris-presence: error: the following arguments are required: cmd\n")),
            ("bogus", format!("{main_usage}\niris-presence: error: argument cmd: invalid choice: 'bogus' (choose from 'tick', 'status', 'away', 'home', 'auto')\n")),
            ("ti", format!("{main_usage}\niris-presence: error: argument cmd: invalid choice: 'ti' (choose from 'tick', 'status', 'away', 'home', 'auto')\n")),
            ("tick --x", format!("{main_usage}\niris-presence: error: unrecognized arguments: --x\n")),
            ("tick extra", format!("{main_usage}\niris-presence: error: unrecognized arguments: extra\n")),
            ("home x", format!("{main_usage}\niris-presence: error: unrecognized arguments: x\n")),
            ("tick -n", format!("{main_usage}\niris-presence: error: unrecognized arguments: -n\n")),
            ("away --for 1 days days", format!("{main_usage}\niris-presence: error: unrecognized arguments: days\n")),
            ("away --for x", format!("{away_usage}\niris-presence away: error: argument --for: invalid int value: 'x'\n")),
            ("away --for", format!("{away_usage}\niris-presence away: error: argument --for: expected one argument\n")),
            ("away --until", format!("{away_usage}\niris-presence away: error: argument --until: expected one argument\n")),
            ("away --for --until", format!("{away_usage}\niris-presence away: error: argument --for: expected one argument\n")),
            ("away --for 2 weeks", format!("{away_usage}\niris-presence away: error: argument unit: invalid choice: 'weeks' (choose from 'day', 'days')\n")),
            ("away 3", format!("{away_usage}\niris-presence away: error: argument unit: invalid choice: '3' (choose from 'day', 'days')\n")),
            ("tick --dry-run=1", "usage: iris-presence tick [-h] [--dry-run]\niris-presence tick: error: argument --dry-run: ignored explicit argument '1'\n".to_owned()),
            ("tick -h=x", "usage: iris-presence tick [-h] [--dry-run]\niris-presence tick: error: argument -h/--help: ignored explicit argument 'x'\n".to_owned()),
            ("tick -h-x", "usage: iris-presence tick [-h] [--dry-run]\niris-presence tick: error: argument -h/--help: ignored explicit argument '-x'\n".to_owned()),
            ("tick -hh=x", "usage: iris-presence tick [-h] [--dry-run]\niris-presence tick: error: argument -h/--help: ignored explicit argument 'x'\n".to_owned()),
            ("status --", format!("{main_usage}\niris-presence: error: unrecognized arguments: --\n")),
            ("tick --dry-run --", format!("{main_usage}\niris-presence: error: unrecognized arguments: --\n")),
            ("tick -- x", format!("{main_usage}\niris-presence: error: unrecognized arguments: -- x\n")),
            ("status -- --json", format!("{main_usage}\niris-presence: error: unrecognized arguments: -- --json\n")),
            ("auto -- -h", format!("{main_usage}\niris-presence: error: unrecognized arguments: -- -h\n")),
        ];
        for (line, want) in rows {
            assert_eq!(exit(line), (2, String::new(), want), "{line:?}");
        }
    }
}
