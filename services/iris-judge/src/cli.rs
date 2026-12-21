//! The command line of `iris_judge.py`, parsed as argparse parses it: `--flag value`,
//! `--flag=value` and unambiguous prefixes, with the same help, errors and exit codes.

use iris_core::paths::Env;
use iris_core::text::py_repr;

use crate::bench;
use crate::config::python_int;
use crate::pyfmt::{complain, say};

const USAGE: &str = "usage: iris-judge [-h] {run,bench,prune,report} ...";

const HELP: &str = "usage: iris-judge [-h] {run,bench,prune,report} ...

iris-judge: decides with a local model whether talk the wake rule ignored was
meant for Iris.

positional arguments:
  {run,bench,prune,report}
    run                 the daemon
    bench               score the prompt on a case file
    prune               free disk: the oldest room days over the limits, trim
                        the logs
    report              markdown report of the log and the relay's outcomes

options:
  -h, --help            show this help message and exit";

const BARE_HELP: &str = "
options:
  -h, --help  show this help message and exit";

const BENCH_USAGE: &str = "usage: iris-judge bench [-h] [--cases CASES] [--modes MODES] \
[--rule RULE]
                        [--repeat REPEAT] [--ignore-dialog] [--show-errors]";

const BENCH_HELP: &str = "
options:
  -h, --help       show this help message and exit
  --cases CASES    jsonl of {context, text, for_iris, note, dialog?} (default:
                   the installed copy)
  --modes MODES    comma list of name, all
  --rule RULE      an iris-listen binary: add the wake rule as a baseline row
  --repeat REPEAT  run every case this many times
  --ignore-dialog  leave the cases' conversations out: the prompt and the
                   filter as before them
  --show-errors    list the cases that were wrong";

const REPORT_USAGE: &str = "usage: iris-judge report [-h] [--days DAYS] [--out OUT]";

const REPORT_HELP: &str = "
options:
  -h, --help   show this help message and exit
  --days DAYS  local days to cover, today included
  --out OUT    write here instead of stdout";

/// A subcommand's flags: the name and whether it takes a value.
type Flags = &'static [(&'static str, bool)];

struct Command {
    name: &'static str,
    usage: &'static str,
    help: &'static str,
    flags: Flags,
}

const COMMANDS: [Command; 4] = [
    Command {
        name: "run",
        usage: "usage: iris-judge run [-h]",
        help: BARE_HELP,
        flags: &[],
    },
    Command {
        name: "bench",
        usage: BENCH_USAGE,
        help: BENCH_HELP,
        flags: &[
            ("--cases", true),
            ("--modes", true),
            ("--rule", true),
            ("--repeat", true),
            ("--ignore-dialog", false),
            ("--show-errors", false),
        ],
    },
    Command {
        name: "prune",
        usage: "usage: iris-judge prune [-h]",
        help: BARE_HELP,
        flags: &[],
    },
    Command {
        name: "report",
        usage: REPORT_USAGE,
        help: REPORT_HELP,
        flags: &[("--days", true), ("--out", true)],
    },
];

/// Why the program stops before running a command.
#[derive(Debug, PartialEq, Eq)]
pub enum Stop {
    Help(String),
    Error(String),
}

/// The flags given, in order.
#[derive(Debug, PartialEq, Eq)]
pub struct Parsed {
    pub command: &'static str,
    pub values: Vec<(&'static str, String)>,
}

impl Parsed {
    fn value(&self, flag: &str, default: &str) -> String {
        let found = self.values.iter().rev().find(|(f, _)| *f == flag);
        found.map_or(default.to_string(), |(_, v)| v.clone())
    }

    fn has(&self, flag: &str) -> bool {
        self.values.iter().any(|(f, _)| *f == flag)
    }
}

fn fail(usage: &str, prog: &str, message: &str) -> Stop {
    Stop::Error(format!("{usage}\n{prog}: error: {message}"))
}

/// The flag `typed` names: itself, or the only one it starts.
fn flag_of(command: &Command, typed: &str) -> Result<Option<(&'static str, bool)>, Stop> {
    let all = command.flags.iter().copied().chain([("--help", false)]);
    if let Some(exact) = all.clone().find(|(name, _)| *name == typed) {
        return Ok(Some(exact));
    }
    if typed == "-h" {
        return Ok(Some(("--help", false)));
    }
    if !typed.starts_with("--") {
        return Ok(None);
    }
    let matches: Vec<_> = all.filter(|(name, _)| name.starts_with(typed)).collect();
    match matches.as_slice() {
        [] => Ok(None),
        [only] => Ok(Some(*only)),
        many => {
            let names: Vec<&str> = many.iter().map(|(n, _)| *n).collect();
            let message = format!("ambiguous option: {typed} could match {}", names.join(", "));
            let prog = format!("iris-judge {}", command.name);
            Err(fail(command.usage, &prog, &message))
        }
    }
}

fn looks_like_flag(text: &str) -> bool {
    text.len() > 1 && text.starts_with('-') && text.parse::<f64>().is_err()
}

fn parse_flags(command: &Command, args: &[String]) -> Result<Parsed, Stop> {
    let prog = format!("iris-judge {}", command.name);
    let mut parsed = Parsed {
        command: command.name,
        values: Vec::new(),
    };
    let mut unknown = Vec::new();
    let mut rest = args.iter();
    while let Some(arg) = rest.next() {
        let (typed, inline) = match arg.split_once('=') {
            Some((name, value)) if name.starts_with("--") => (name, Some(value.to_string())),
            _ => (arg.as_str(), None),
        };
        let Some((name, takes)) = flag_of(command, typed)? else {
            unknown.push(arg.clone());
            continue;
        };
        if let (false, Some(value)) = (takes, &inline) {
            let message = format!(
                "argument {name}: ignored explicit argument {}",
                py_repr(value)
            );
            return Err(fail(command.usage, &prog, &message));
        }
        if name == "--help" {
            return Err(Stop::Help(format!("{}\n{}", command.usage, command.help)));
        }
        let mut value = String::new();
        if takes {
            let next = || rest.next().filter(|v| !looks_like_flag(v)).cloned();
            value = inline.or_else(next).ok_or_else(|| {
                let message = format!("argument {name}: expected one argument");
                fail(command.usage, &prog, &message)
            })?;
        }
        if (name == "--repeat" || name == "--days") && python_int(&value).is_none() {
            let message = format!("argument {name}: invalid int value: {}", py_repr(&value));
            return Err(fail(command.usage, &prog, &message));
        }
        parsed.values.push((name, value));
    }
    if unknown.is_empty() {
        Ok(parsed)
    } else {
        let message = format!("unrecognized arguments: {}", unknown.join(" "));
        Err(fail(USAGE, "iris-judge", &message))
    }
}

pub fn parse(args: &[String]) -> Result<Parsed, Stop> {
    let mut unknown = Vec::new();
    let mut rest = args.iter();
    for arg in rest.by_ref() {
        if arg == "-h" || (arg.len() > 2 && "--help".starts_with(arg.as_str())) {
            return Err(Stop::Help(HELP.to_string()));
        }
        if looks_like_flag(arg) {
            unknown.push(arg.clone());
            continue;
        }
        let Some(command) = COMMANDS.iter().find(|c| c.name == arg) else {
            let message = format!(
                "argument command: invalid choice: {} (choose from 'run', 'bench', 'prune', \
                 'report')",
                py_repr(arg)
            );
            return Err(fail(USAGE, "iris-judge", &message));
        };
        let tail: Vec<String> = rest.cloned().collect();
        let parsed = parse_flags(command, &tail)?;
        if unknown.is_empty() {
            return Ok(parsed);
        }
        let message = format!("unrecognized arguments: {}", unknown.join(" "));
        return Err(fail(USAGE, "iris-judge", &message));
    }
    let message = "the following arguments are required: command";
    Err(fail(USAGE, "iris-judge", message))
}

fn int_of(parsed: &Parsed, flag: &str, default: i64) -> i64 {
    python_int(&parsed.value(flag, "")).unwrap_or(default)
}

fn dispatch(parsed: &Parsed, env: &Env) -> u8 {
    match parsed.command {
        "run" => crate::daemon::run(env),
        "bench" => {
            let options = bench::Options {
                cases: parsed.value("--cases", ""),
                modes: parsed.value("--modes", "name,all"),
                rule: parsed.value("--rule", ""),
                repeat: int_of(parsed, "--repeat", 1),
                ignore_dialog: parsed.has("--ignore-dialog"),
                show_errors: parsed.has("--show-errors"),
            };
            bench::run(env, &options)
        }
        "prune" => crate::prune::run(env),
        _ => crate::report::run(
            env,
            int_of(parsed, "--days", 14),
            &parsed.value("--out", ""),
        ),
    }
}

/// The exit code.
pub fn run(args: &[String], env: &Env) -> u8 {
    match parse(args) {
        Ok(parsed) => dispatch(&parsed, env),
        Err(Stop::Help(text)) => {
            say(&text);
            0
        }
        Err(Stop::Error(text)) => {
            complain(&text);
            2
        }
    }
}

/// [`run`] on the arguments and environment of this process: the exit code.
pub fn run_process() -> u8 {
    let args = std::env::args_os().skip(1);
    let args: Vec<String> = args.map(|a| a.to_string_lossy().into_owned()).collect();
    run(&args, &Env::process())
}
