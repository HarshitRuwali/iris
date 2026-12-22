//! A command line read the way Python's `argparse` reads it, for the programs that replace
//! Python ones: one level of sub-commands, long options shortened to any unambiguous prefix,
//! `--opt=value`, `-k5`, the same error sentences and exit codes. The help and usage texts are
//! given by the caller, as the original printed them.

use crate::text::{py_repr, python_int};
use std::collections::BTreeMap;

/// One option or positional argument.
#[derive(Clone, Copy)]
pub struct Arg {
    /// `--scope` for an option, `query` for a positional.
    pub name: &'static str,
    /// The one-letter form of an option.
    pub short: Option<char>,
    pub takes_value: bool,
    pub choices: &'static [&'static str],
    pub int: bool,
    pub required: bool,
}

impl Arg {
    pub const fn flag(name: &'static str) -> Arg {
        Arg {
            name,
            short: None,
            takes_value: false,
            choices: &[],
            int: false,
            required: false,
        }
    }

    pub const fn value(name: &'static str) -> Arg {
        Arg {
            takes_value: true,
            ..Arg::flag(name)
        }
    }

    pub const fn positional(name: &'static str) -> Arg {
        Arg {
            required: true,
            ..Arg::value(name)
        }
    }

    pub const fn short(self, short: char) -> Arg {
        Arg {
            short: Some(short),
            ..self
        }
    }

    pub const fn choices(self, choices: &'static [&'static str]) -> Arg {
        Arg { choices, ..self }
    }

    pub const fn int(self) -> Arg {
        Arg { int: true, ..self }
    }

    pub const fn required(self) -> Arg {
        Arg {
            required: true,
            ..self
        }
    }

    fn is_option(&self) -> bool {
        self.name.starts_with('-')
    }

    fn shown(&self) -> String {
        match self.short {
            Some(c) => format!("-{c}/{}", self.name),
            None => self.name.to_owned(),
        }
    }
}

/// A parser: the program, or one of its sub-commands.
pub struct Parser {
    /// The sub-command's word; the program's own name for the top one.
    pub name: &'static str,
    /// The `-h` text; its first paragraph is the usage an error prints.
    pub help: &'static str,
    pub args: &'static [Arg],
}

/// The values read, by argument name. A flag is present with an empty value.
#[derive(Debug, Default, PartialEq, Eq)]
pub struct Matches {
    pub command: &'static str,
    values: BTreeMap<&'static str, String>,
}

impl Matches {
    pub fn get(&self, name: &str) -> Option<&str> {
        self.values.get(name).map(String::as_str)
    }

    pub fn has(&self, name: &str) -> bool {
        self.values.contains_key(name)
    }

    pub fn int(&self, name: &str) -> Option<i64> {
        self.get(name).and_then(python_int)
    }
}

/// Help (code 0) or a usage error (code 2): what to print and how to exit.
#[derive(Debug, PartialEq, Eq)]
pub struct Exit {
    pub code: i32,
    pub stdout: String,
    pub stderr: String,
}

fn error(parser: &Parser, prog: &str, message: &str) -> Exit {
    let usage = parser.help.split("\n\n").next().unwrap_or_default();
    Exit {
        code: 2,
        stdout: String::new(),
        stderr: format!("{}\n{prog}: error: {message}\n", usage.trim_end()),
    }
}

/// A negative number, or text with a space in it, is a word though it starts with `-`.
fn looks_like_word(arg: &str) -> bool {
    let digits = arg.strip_prefix('-').unwrap_or_default();
    let number = |d: &str| !d.is_empty() && d.chars().all(|c| c.is_ascii_digit());
    let negative = number(digits)
        || digits
            .split_once('.')
            .is_some_and(|(a, b)| (a.is_empty() || number(a)) && number(b));
    negative || arg.contains(' ')
}

enum Kind {
    Word,
    Help(Option<String>),
    Option(usize, Option<String>),
    Ambiguous(String),
    Unknown,
}

/// A word that starts with `--`: an option or an unambiguous start of one.
fn long_option(arg: &str, args: &[Arg]) -> Option<Kind> {
    let (head, glued) = match arg.split_once('=') {
        Some((h, v)) => (h, Some(v.to_owned())),
        None => (arg, None),
    };
    let names: Vec<(Option<usize>, &str)> = std::iter::once((None, "--help"))
        .chain(
            args.iter()
                .enumerate()
                .filter(|(_, a)| a.is_option())
                .map(|(i, a)| (Some(i), a.name)),
        )
        .collect();
    let found: Vec<_> = match names.iter().find(|(_, n)| *n == head) {
        Some(exact) => vec![*exact],
        None => names
            .iter()
            .filter(|(_, n)| n.starts_with(head))
            .copied()
            .collect(),
    };
    match found.as_slice() {
        [(None, _)] => Some(Kind::Help(glued)),
        [(Some(i), _)] => Some(Kind::Option(*i, glued)),
        [] => None,
        more => {
            let all: Vec<&str> = more.iter().map(|(_, n)| *n).collect();
            Some(Kind::Ambiguous(format!(
                "ambiguous option: {arg} could match {}",
                all.join(", ")
            )))
        }
    }
}

/// A word that starts with one `-`: a letter, with its value glued on or not.
fn short_option(arg: &str, args: &[Arg]) -> Option<Kind> {
    let mut chars = arg.chars().skip(1);
    let letter = chars.next();
    let rest: String = chars.collect();
    let rest = match rest.strip_prefix('=') {
        Some(value) => Some(value.to_owned()),
        None => (!rest.is_empty()).then_some(rest),
    };
    if letter == Some('h') {
        return Some(Kind::Help(rest.filter(|r| !r.starts_with('h'))));
    }
    let i = args.iter().position(|a| a.short == letter)?;
    Some(Kind::Option(i, rest))
}

fn classify(arg: &str, args: &[Arg]) -> Kind {
    if arg.len() < 2 || !arg.starts_with('-') || arg == "--" {
        return Kind::Word;
    }
    let option = if arg.starts_with("--") {
        long_option(arg, args)
    } else {
        short_option(arg, args)
    };
    option.unwrap_or_else(|| {
        if looks_like_word(arg) {
            Kind::Word
        } else {
            Kind::Unknown
        }
    })
}

fn store(
    parser: &Parser,
    prog: &str,
    arg: &Arg,
    value: String,
    found: &mut Matches,
) -> Result<(), Exit> {
    if arg.int && python_int(&value).is_none() {
        let message = format!(
            "argument {}: invalid int value: {}",
            arg.shown(),
            py_repr(&value)
        );
        return Err(error(parser, prog, &message));
    }
    if !arg.choices.is_empty() && !arg.choices.contains(&value.as_str()) {
        let choices: Vec<String> = arg.choices.iter().map(|c| py_repr(c)).collect();
        let message = format!(
            "argument {}: invalid choice: {} (choose from {})",
            arg.shown(),
            py_repr(&value),
            choices.join(", ")
        );
        return Err(error(parser, prog, &message));
    }
    found.values.insert(arg.name, value);
    Ok(())
}

fn asked_help(parser: &Parser, prog: &str, given: Option<String>) -> Exit {
    match given {
        None => Exit {
            code: 0,
            stdout: parser.help.to_owned(),
            stderr: String::new(),
        },
        Some(rest) => {
            let message = format!(
                "argument -h/--help: ignored explicit argument {}",
                py_repr(&rest)
            );
            error(parser, prog, &message)
        }
    }
}

/// An option that was named: its value is the glued one, else the next word when it takes one.
fn take_option(
    parser: &Parser,
    prog: &str,
    index: usize,
    glued: Option<String>,
    args: &[String],
    at: &mut usize,
    found: &mut Matches,
) -> Result<(), Exit> {
    // The index is one `classify` found in these arguments.
    let Some(option) = parser.args.get(index) else {
        return Ok(());
    };
    if !option.takes_value {
        if let Some(rest) = glued {
            let message = format!(
                "argument {}: ignored explicit argument {}",
                option.shown(),
                py_repr(&rest)
            );
            return Err(error(parser, prog, &message));
        }
        found.values.insert(option.name, String::new());
        return Ok(());
    }
    let next = args
        .get(*at)
        .filter(|n| *n != "--" && matches!(classify(n, parser.args), Kind::Word));
    let value = match (glued, next) {
        (Some(value), _) => value,
        (None, Some(next)) => {
            *at += 1;
            next.clone()
        }
        (None, None) => {
            let message = format!("argument {}: expected one argument", option.shown());
            return Err(error(parser, prog, &message));
        }
    };
    store(parser, prog, option, value, found)
}

/// Read the words of one parser from `args[*at..]`. With `commands`, stop at the first word
/// and return it.
fn take_words<'a>(
    parser: &Parser,
    prog: &str,
    args: &'a [String],
    at: &mut usize,
    commands: bool,
    found: &mut Matches,
    extras: &mut Vec<String>,
) -> Result<Option<&'a str>, Exit> {
    let mut positionals = parser.args.iter().filter(|a| !a.is_option());
    let mut words_only = false;
    while let Some(arg) = args.get(*at) {
        *at += 1;
        let kind = if words_only {
            Kind::Word
        } else {
            classify(arg, parser.args)
        };
        match kind {
            Kind::Word if arg == "--" && !words_only => words_only = true,
            Kind::Word if commands => return Ok(Some(arg)),
            Kind::Word => match positionals.next() {
                Some(p) => store(parser, prog, p, arg.clone(), found)?,
                None => extras.push(arg.clone()),
            },
            Kind::Unknown => extras.push(arg.clone()),
            Kind::Ambiguous(message) => return Err(error(parser, prog, &message)),
            Kind::Help(given) => return Err(asked_help(parser, prog, given)),
            Kind::Option(i, glued) => take_option(parser, prog, i, glued, args, at, found)?,
        }
    }
    Ok(None)
}

fn missing(parser: &Parser, prog: &str, found: &Matches) -> Result<(), Exit> {
    let names: Vec<String> = parser
        .args
        .iter()
        .filter(|a| a.required && !found.has(a.name))
        .map(Arg::shown)
        .collect();
    if names.is_empty() {
        return Ok(());
    }
    let message = format!("the following arguments are required: {}", names.join(", "));
    Err(error(parser, prog, &message))
}

/// Read a command line (without the program name). `dest` is what the original called the
/// sub-command in its errors.
pub fn parse(
    top: &Parser,
    dest: &str,
    commands: &[Parser],
    args: &[String],
) -> Result<Matches, Exit> {
    let mut found = Matches::default();
    let mut extras = Vec::new();
    let mut at = 0;
    let word = take_words(top, top.name, args, &mut at, true, &mut found, &mut extras)?;
    let Some(word) = word else {
        let message = format!("the following arguments are required: {dest}");
        return Err(error(top, top.name, &message));
    };
    let Some(sub) = commands.iter().find(|c| c.name == word) else {
        let choices: Vec<String> = commands.iter().map(|c| py_repr(c.name)).collect();
        let message = format!(
            "argument {dest}: invalid choice: {} (choose from {})",
            py_repr(word),
            choices.join(", ")
        );
        return Err(error(top, top.name, &message));
    };
    found.command = sub.name;
    let prog = format!("{} {}", top.name, sub.name);
    take_words(sub, &prog, args, &mut at, false, &mut found, &mut extras)?;
    missing(sub, &prog, &found)?;
    if !extras.is_empty() {
        let message = format!("unrecognized arguments: {}", extras.join(" "));
        return Err(error(top, top.name, &message));
    }
    Ok(found)
}

/// [`parse`] for a program's own words: help or the complaint is printed, and the exit code to
/// leave with is the error.
pub fn parse_or_exit(
    top: &Parser,
    dest: &str,
    commands: &[Parser],
    args: &[std::ffi::OsString],
    out: &mut dyn std::io::Write,
) -> Result<Matches, i32> {
    let args: Vec<String> = args
        .iter()
        .map(|a| a.to_string_lossy().into_owned())
        .collect();
    parse(top, dest, commands, &args).map_err(|exit| {
        let _ = out.write_all(exit.stdout.as_bytes());
        eprint!("{}", exit.stderr);
        exit.code
    })
}

#[cfg(test)]
mod tests {
    use super::{parse, Arg, Exit, Matches, Parser};

    const TOP: Parser = Parser {
        name: "p",
        help: "usage: p [-h] {go} ...\n\ntext\n",
        args: &[Arg::value("--db"), Arg::flag("--no-x")],
    };
    const SUBS: [Parser; 1] = [Parser {
        name: "go",
        help: "usage: p go\n       [-h]\n\ntext\n",
        args: &[
            Arg::value("--scope").choices(&["a", "b"]),
            Arg::positional("query"),
            Arg::value("--limit").short('k').int(),
            Arg::value("--source"),
        ],
    }];

    fn run(line: &str) -> Result<Matches, Exit> {
        let args: Vec<String> = line.split_whitespace().map(str::to_owned).collect();
        parse(&TOP, "command", &SUBS, &args)
    }

    #[test]
    fn options_are_read_in_every_spelling() {
        for line in [
            "go q -k 7",
            "go -k7 q",
            "go -k=7 q",
            "go --lim=7 q",
            "--db x go --limit 7 -- q",
        ] {
            let m = run(line).unwrap();
            assert_eq!(
                (m.get("query"), m.int("--limit")),
                (Some("q"), Some(7)),
                "{line}"
            );
        }
        assert!(run("--no go q").unwrap().has("--no-x"));
        assert_eq!(run("go -5").unwrap().get("query"), Some("-5"));
    }

    #[test]
    fn mistakes_say_what_argparse_says() {
        let tail = |line: &str| {
            let e = run(line).unwrap_err();
            (e.code, e.stderr)
        };
        let sub = "usage: p go\n       [-h]\np go: error: ";
        let top = "usage: p [-h] {go} ...\np: error: ";
        for (line, want) in [
            (
                "",
                format!("{top}the following arguments are required: command\n"),
            ),
            (
                "no",
                format!("{top}argument command: invalid choice: 'no' (choose from 'go')\n"),
            ),
            (
                "go",
                format!("{sub}the following arguments are required: query\n"),
            ),
            ("go q --z", format!("{top}unrecognized arguments: --z\n")),
            (
                "go q -k z",
                format!("{sub}argument -k/--limit: invalid int value: 'z'\n"),
            ),
            (
                "go q --scope c",
                format!("{sub}argument --scope: invalid choice: 'c' (choose from 'a', 'b')\n"),
            ),
            (
                "go q --scope",
                format!("{sub}argument --scope: expected one argument\n"),
            ),
            (
                "go q --s x",
                format!("{sub}ambiguous option: --s could match --scope, --source\n"),
            ),
        ] {
            assert_eq!(tail(line), (2, want), "{line:?}");
        }
        assert_eq!(run("go -h").unwrap_err().stdout, SUBS[0].help);
    }
}
