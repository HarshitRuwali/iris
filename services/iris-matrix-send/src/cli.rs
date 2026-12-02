//! The command line, read the way Python's `argparse` read it for the client this replaces.
//!
//! ```text
//! iris-matrix-send [-h] [-q] [-t TARGET] [--socket SOCKET] [--timeout TIMEOUT]
//!                  [--text-only] [--ping] [message]
//! ```
//!
//! The rules are argparse's (Python 3.14), written down here so the table in the tests can be
//! checked against the real thing:
//!
//! - `--` ends the options: every later word is the message, even if it starts with `-`.
//! - An argument that does not start with `-`, a lone `-`, one with a space in it, and one that
//!   starts like a negative number (`-5`, `-.5`, `-5x`) is a word, not an option.
//! - A long option may be shortened to any unique prefix (`--tex` is `--text-only`); a prefix
//!   that fits several is an error that lists them, raised when the word is reached (so
//!   `-h --t` prints the help). `--opt=value` gives an option its value.
//! - `-t` and `-q` are the only short options besides `-h`. They may be joined (`-qt matrix`)
//!   and a value may be attached (`-tmatrix`, `-t=matrix`).
//! - An option that takes a value takes the next word, which must be a word and not an option
//!   or `--`; a later copy of an option replaces an earlier one.
//! - There is at most one message; a second word is an unrecognised argument. An unknown
//!   option is collected and reported at the end, unless `-h` comes first, which prints the help.
//! - `--timeout` takes a number as Python's `float()` reads it (surrounding white space, `inf`,
//!   `nan` and underscores between digits are accepted here; range is checked when it is used).

use std::collections::VecDeque;

/// What a command line asks for.
#[derive(Debug, Clone, PartialEq)]
pub struct Options {
    /// `-q`: print nothing on success.
    pub quiet: bool,
    /// `-t`: where to post; `matrix` unless given.
    pub target: String,
    /// `--socket`: the socket, `None` when not given.
    pub socket: Option<String>,
    /// `--timeout`: seconds, 120 unless given.
    pub timeout: f64,
    /// `--text-only`: post the text verbatim.
    pub text_only: bool,
    /// `--ping`: send nothing, ask whether the gateway could send.
    pub ping: bool,
    /// The message word, `None` when there is none (the message is on stdin).
    pub message: Option<String>,
}

impl Default for Options {
    fn default() -> Options {
        Options {
            quiet: false,
            target: "matrix".to_owned(),
            socket: None,
            timeout: 120.0,
            text_only: false,
            ping: false,
            message: None,
        }
    }
}

/// The result of reading a command line.
#[derive(Debug, Clone, PartialEq)]
pub enum Parsed {
    /// Do what the options say.
    Run(Options),
    /// `-h` or `--help`: print the help and exit 0.
    Help,
    /// A usage error; the text goes after `iris-matrix-send: `, exit 2.
    Error(String),
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Kind {
    Help,
    Quiet,
    Target,
    Socket,
    Timeout,
    TextOnly,
    Ping,
}

/// One option: its short form, its long form and whether it takes a value.
struct Spec {
    kind: Kind,
    short: Option<char>,
    long: &'static str,
    takes_value: bool,
}

/// The options in the order argparse lists them in an "ambiguous option" error.
static SPECS: [Spec; 7] = [
    Spec {
        kind: Kind::Help,
        short: Some('h'),
        long: "--help",
        takes_value: false,
    },
    Spec {
        kind: Kind::Quiet,
        short: Some('q'),
        long: "--quiet",
        takes_value: false,
    },
    Spec {
        kind: Kind::Target,
        short: Some('t'),
        long: "--to",
        takes_value: true,
    },
    Spec {
        kind: Kind::Socket,
        short: None,
        long: "--socket",
        takes_value: true,
    },
    Spec {
        kind: Kind::Timeout,
        short: None,
        long: "--timeout",
        takes_value: true,
    },
    Spec {
        kind: Kind::TextOnly,
        short: None,
        long: "--text-only",
        takes_value: false,
    },
    Spec {
        kind: Kind::Ping,
        short: None,
        long: "--ping",
        takes_value: false,
    },
];

impl Spec {
    /// How an error names the option: `-q/--quiet`, `--socket`.
    fn display(&self) -> String {
        match self.short {
            Some(c) => format!("-{c}/{}", self.long),
            None => self.long.to_owned(),
        }
    }

    fn is(&self, arg: &str) -> bool {
        arg == self.long
            || self.short.is_some_and(|c| {
                arg.strip_prefix('-')
                    .is_some_and(|rest| rest.chars().eq([c]))
            })
    }
}

/// The option written exactly as `arg` (`-q` or `--quiet`).
fn exact(arg: &str) -> Option<&'static Spec> {
    SPECS.iter().find(|spec| spec.is(arg))
}

/// One word of the command line, once classified.
#[derive(Debug, Clone, Copy)]
enum Arg<'a> {
    Positional(&'a str),
    Separator,
    /// An option, with the text after `=` when it was written `--opt=value`.
    Option(&'static Spec, Option<&'a str>),
    /// A short option with the rest of its word attached: `-tmatrix`, `-qt`.
    Cluster(&'static Spec, &'a str),
    /// A `--long` word that is a prefix of several options; it is an error when it is reached.
    Ambiguous(&'a str),
    Unknown(&'a str),
}

impl std::fmt::Debug for Spec {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(&self.display())
    }
}

/// Whether `arg` starts like a negative number, which argparse takes for a word.
fn looks_negative(arg: &str) -> bool {
    let rest = arg.strip_prefix('-').unwrap_or_default();
    let rest = rest.strip_prefix('.').unwrap_or(rest);
    rest.chars().next().is_some_and(char::is_numeric)
}

/// The text of a `--long` word before any `=`, and the text after it.
fn split_long(arg: &str) -> (&str, Option<&str>) {
    match arg.split_once('=') {
        Some((prefix, value)) => (prefix, Some(value)),
        None => (arg, None),
    }
}

/// The options a `--long` word is a prefix of.
fn fits(arg: &str) -> Vec<&'static Spec> {
    let (prefix, _) = split_long(arg);
    SPECS
        .iter()
        .filter(|spec| spec.long.starts_with(prefix))
        .collect()
}

/// The option a `--long` word shortens; a prefix of several options is [`Arg::Ambiguous`].
fn abbreviation(arg: &str) -> Option<Arg<'_>> {
    match fits(arg).as_slice() {
        [] => None,
        [one] => Some(Arg::Option(one, split_long(arg).1)),
        _ => Some(Arg::Ambiguous(arg)),
    }
}

/// The error for an ambiguous `--long` word, naming the options it could be.
fn ambiguity(arg: &str) -> String {
    let names: Vec<&str> = fits(arg).iter().map(|spec| spec.long).collect();
    format!("ambiguous option: {arg} could match {}", names.join(", "))
}

/// `-xREST` where `-x` is a short option.
fn short_cluster(arg: &str) -> Option<Arg<'_>> {
    let mut chars = arg.strip_prefix('-')?.chars();
    let first = chars.next()?;
    let spec = SPECS.iter().find(|spec| spec.short == Some(first))?;
    Some(Arg::Cluster(spec, chars.as_str()))
}

/// What one word is, in the order argparse asks.
fn classify_one(arg: &str) -> Arg<'_> {
    if !arg.starts_with('-') || arg == "-" {
        return Arg::Positional(arg);
    }
    if let Some(spec) = exact(arg) {
        return Arg::Option(spec, None);
    }
    if let Some((spec, value)) = arg
        .split_once('=')
        .and_then(|(name, value)| exact(name).map(|spec| (spec, value)))
    {
        return Arg::Option(spec, Some(value));
    }
    let found = if arg.starts_with("--") {
        abbreviation(arg)
    } else {
        short_cluster(arg)
    };
    if let Some(found) = found {
        return found;
    }
    if looks_negative(arg) || arg.contains(' ') {
        return Arg::Positional(arg);
    }
    Arg::Unknown(arg)
}

/// Classify every word. Everything after the first `--` is a word without being looked at.
fn classify(args: &[String]) -> Vec<Arg<'_>> {
    let mut found = Vec::with_capacity(args.len());
    let mut rest = args.iter();
    while let Some(arg) = rest.next() {
        if arg == "--" {
            found.push(Arg::Separator);
            found.extend(rest.by_ref().map(|word| Arg::Positional(word)));
            break;
        }
        found.push(classify_one(arg));
    }
    found
}

/// An option with the value it was given, when it takes one.
struct Action<'a> {
    spec: &'static Spec,
    value: Option<&'a str>,
}

/// The value of an option that takes one: the attached text, else the next word.
fn value_of<'a>(
    spec: &'static Spec,
    attached: Option<&'a str>,
    following: &mut VecDeque<Arg<'a>>,
) -> Result<&'a str, String> {
    if let Some(value) = attached {
        return Ok(value);
    }
    match following.front() {
        Some(Arg::Positional(word)) => {
            let word = *word;
            following.pop_front();
            Ok(word)
        }
        _ => Err(format!(
            "argument {}: expected one argument",
            spec.display()
        )),
    }
}

/// The options in a joined word like `-qtmatrix`, in order. Characters that are not options
/// after the first flag are reported as an unrecognised `-REST` argument, as in argparse.
fn cluster<'a>(
    first: &'static Spec,
    rest: &'a str,
    following: &mut VecDeque<Arg<'a>>,
    extras: &mut Vec<String>,
) -> Result<Vec<Action<'a>>, String> {
    let mut actions = Vec::new();
    let mut spec = first;
    let mut attached = Some(rest).filter(|text| !text.is_empty());
    loop {
        if spec.takes_value {
            actions.push(Action {
                spec,
                value: Some(value_of(spec, attached, following)?),
            });
            return Ok(actions);
        }
        actions.push(Action { spec, value: None });
        let Some(text) = attached else {
            return Ok(actions);
        };
        if text.starts_with('-') {
            return Err(format!(
                "argument {}: ignored explicit argument '{text}'",
                spec.display()
            ));
        }
        let next = text
            .chars()
            .next()
            .and_then(|c| SPECS.iter().find(|s| s.short == Some(c)));
        let Some(next) = next else {
            extras.push(format!("-{text}"));
            return Ok(actions);
        };
        spec = next;
        attached = text.get(1..).filter(|more| !more.is_empty());
    }
}

/// The options one word asks for.
fn actions_of<'a>(
    arg: Arg<'a>,
    following: &mut VecDeque<Arg<'a>>,
    extras: &mut Vec<String>,
) -> Result<Vec<Action<'a>>, String> {
    match arg {
        Arg::Option(spec, attached) if spec.takes_value => Ok(vec![Action {
            spec,
            value: Some(value_of(spec, attached, following)?),
        }]),
        Arg::Option(spec, Some(text)) => Err(format!(
            "argument {}: ignored explicit argument '{text}'",
            spec.display()
        )),
        Arg::Option(spec, None) => Ok(vec![Action { spec, value: None }]),
        Arg::Cluster(spec, rest) => cluster(spec, rest, following, extras),
        Arg::Ambiguous(text) => Err(ambiguity(text)),
        Arg::Positional(_) | Arg::Separator | Arg::Unknown(_) => Ok(Vec::new()),
    }
}

/// A number as Python's `float()` reads it: white space around it is ignored and a single
/// underscore may separate two digits.
fn python_float(text: &str) -> Option<f64> {
    let text = iris_core::text::trim(text);
    let chars: Vec<char> = text.chars().collect();
    let bad_underscore = chars.iter().enumerate().any(|(i, c)| {
        let digit_at = |at: Option<usize>| {
            at.and_then(|j| chars.get(j))
                .is_some_and(char::is_ascii_digit)
        };
        *c == '_' && !(digit_at(i.checked_sub(1)) && digit_at(Some(i + 1)))
    });
    if bad_underscore {
        return None;
    }
    text.replace('_', "").parse().ok()
}

/// Whether an applied option asks to stop at the help.
enum Flow {
    Continue,
    Help,
}

/// Apply one option to `options`.
fn apply(options: &mut Options, action: &Action<'_>) -> Result<Flow, String> {
    let value = action.value.unwrap_or_default();
    match action.spec.kind {
        Kind::Help => return Ok(Flow::Help),
        Kind::Quiet => options.quiet = true,
        Kind::TextOnly => options.text_only = true,
        Kind::Ping => options.ping = true,
        Kind::Target => options.target = value.to_owned(),
        Kind::Socket => options.socket = Some(value.to_owned()),
        Kind::Timeout => {
            options.timeout = python_float(value).ok_or_else(|| {
                format!(
                    "argument {}: invalid float value: '{value}'",
                    action.spec.display()
                )
            })?;
        }
    }
    Ok(Flow::Continue)
}

/// Read the command line `args` (without the program name).
pub fn parse(args: &[String]) -> Parsed {
    let mut queue: VecDeque<Arg<'_>> = classify(args).into();
    let mut options = Options::default();
    let mut extras: Vec<String> = Vec::new();
    while let Some(arg) = queue.pop_front() {
        match arg {
            Arg::Positional(word) if options.message.is_none() => {
                options.message = Some(word.to_owned())
            }
            Arg::Positional(word) | Arg::Unknown(word) => extras.push(word.to_owned()),
            Arg::Separator => {}
            Arg::Option(..) | Arg::Cluster(..) | Arg::Ambiguous(_) => {
                let actions = match actions_of(arg, &mut queue, &mut extras) {
                    Ok(actions) => actions,
                    Err(message) => return Parsed::Error(message),
                };
                for action in &actions {
                    match apply(&mut options, action) {
                        Ok(Flow::Continue) => {}
                        Ok(Flow::Help) => return Parsed::Help,
                        Err(message) => return Parsed::Error(message),
                    }
                }
            }
        }
    }
    if extras.is_empty() {
        Parsed::Run(options)
    } else {
        Parsed::Error(format!("unrecognized arguments: {}", extras.join(" ")))
    }
}

#[cfg(test)]
mod tests {
    use super::{parse, python_float, Options, Parsed};

    /// The options a command line gives, or its error.
    fn read(argv: &[&str]) -> Parsed {
        parse(&argv.iter().map(|w| (*w).to_owned()).collect::<Vec<_>>())
    }

    fn message(text: &str) -> Parsed {
        Parsed::Run(Options {
            message: Some(text.to_owned()),
            ..Options::default()
        })
    }

    fn with(f: impl FnOnce(&mut Options)) -> Parsed {
        let mut options = Options::default();
        f(&mut options);
        Parsed::Run(options)
    }

    fn error(text: &str) -> Parsed {
        Parsed::Error(text.to_owned())
    }

    /// The rows below were produced by running Python 3.14's argparse on the old client's parser.
    #[test]
    fn words_and_the_separator() {
        assert_eq!(read(&["hi"]), message("hi"));
        assert_eq!(
            read(&["hi", "there"]),
            error("unrecognized arguments: there")
        );
        assert_eq!(read(&["--", "-x"]), message("-x"));
        assert_eq!(read(&["--", "a", "b"]), error("unrecognized arguments: b"));
        assert_eq!(read(&["a", "--", "b"]), error("unrecognized arguments: b"));
        assert_eq!(read(&["--", "--"]), message("--"));
        assert_eq!(
            read(&["--", "--", "hi"]),
            error("unrecognized arguments: hi")
        );
        assert_eq!(read(&["hi", "--"]), message("hi"));
        assert_eq!(
            read(&["--", "hi", "--"]),
            error("unrecognized arguments: --")
        );
        assert_eq!(
            read(&["hi", "--", "-q"]),
            error("unrecognized arguments: -q")
        );
        assert_eq!(read(&["--"]), Parsed::Run(Options::default()));
        assert_eq!(read(&["-"]), message("-"));
        assert_eq!(read(&["-", "x"]), error("unrecognized arguments: x"));
        assert_eq!(read(&[""]), message(""));
        assert_eq!(
            read(&["-q", "--", "hi"]),
            with(|o| (o.quiet, o.message) = (true, Some("hi".into())))
        );
        assert_eq!(
            read(&["--ping", "--", "x"]),
            with(|o| (o.ping, o.message) = (true, Some("x".into())))
        );
        assert_eq!(read(&["-t", "matrix", "--", "-q"]), message("-q"));
    }

    #[test]
    fn dashes_that_are_words() {
        for word in [
            "-5",
            "-5x",
            "-.5",
            "-1e3",
            "-5 a",
            "-dash first",
            "-\u{665}",
        ] {
            assert_eq!(read(&[word]), message(word), "{word:?}");
        }
        assert_eq!(read(&["-5", "-6"]), error("unrecognized arguments: -6"));
        for word in [
            "-dash",
            "-x",
            "-p",
            "-.a",
            "-a5",
            "-Q",
            "--bogus",
            "--Quiet",
            "--text_only",
        ] {
            assert_eq!(
                read(&[word]),
                error(&format!("unrecognized arguments: {word}")),
                "{word:?}"
            );
        }
    }

    #[test]
    fn long_options_may_be_shortened_to_a_unique_prefix() {
        assert_eq!(
            read(&["--tex", "hi"]),
            with(|o| (o.text_only, o.message) = (true, Some("hi".into())))
        );
        assert_eq!(
            read(&["--text", "hi"]),
            with(|o| (o.text_only, o.message) = (true, Some("hi".into())))
        );
        assert_eq!(
            read(&["--ti", "5", "hi"]),
            with(|o| (o.timeout, o.message) = (5.0, Some("hi".into())))
        );
        assert_eq!(
            read(&["--ti=5", "hi"]),
            with(|o| (o.timeout, o.message) = (5.0, Some("hi".into())))
        );
        assert_eq!(
            read(&["--s", "x", "hi"]),
            with(|o| (o.socket, o.message) = (Some("x".into()), Some("hi".into())))
        );
        assert_eq!(read(&["--p"]), with(|o| o.ping = true));
        assert_eq!(
            read(&["--q", "hi"]),
            with(|o| (o.quiet, o.message) = (true, Some("hi".into())))
        );
        assert_eq!(read(&["--he"]), Parsed::Help);
        assert_eq!(
            read(&["--t", "hi"]),
            error("ambiguous option: --t could match --to, --timeout, --text-only")
        );
        assert_eq!(
            read(&["--=x"]),
            error("ambiguous option: --=x could match --help, --quiet, --to, --socket, --timeout, --text-only, --ping")
        );
        // `--to` is itself an option, not an abbreviation of several
        assert_eq!(read(&["--to", "matrix", "hi"]), message("hi"));
    }

    #[test]
    fn an_ambiguous_option_is_an_error_when_it_is_reached_not_before() {
        // Python 3.14 reports it in order: the help before it wins, an error before it wins over it
        assert_eq!(read(&["-h", "--t"]), Parsed::Help);
        assert_eq!(
            read(&["--t", "-h"]),
            error("ambiguous option: --t could match --to, --timeout, --text-only")
        );
        assert_eq!(
            read(&["hi", "--t=x"]),
            error("ambiguous option: --t=x could match --to, --timeout, --text-only")
        );
        // as the value of an option it is not a word, so the option has none
        assert_eq!(
            read(&["-t", "--t"]),
            error("argument -t/--to: expected one argument")
        );
        // and after the separator nothing is an option
        assert_eq!(read(&["--", "--t"]), message("--t"));
    }

    #[test]
    fn values_are_attached_with_equals_or_taken_from_the_next_word() {
        let target = |t: &str| with(|o| (o.target, o.message) = (t.to_owned(), Some("hi".into())));
        assert_eq!(read(&["--to=matrix:!r", "hi"]), target("matrix:!r"));
        assert_eq!(read(&["-t=matrix", "hi"]), target("matrix"));
        assert_eq!(read(&["-tmatrix", "hi"]), target("matrix"));
        assert_eq!(read(&["-tq", "hi"]), target("q"));
        assert_eq!(read(&["-tq=x", "hi"]), target("q=x"));
        assert_eq!(read(&["-t-q", "hi"]), target("-q"));
        assert_eq!(read(&["-t", "a", "-t", "b", "hi"]), target("b"));
        assert_eq!(
            read(&["--socket=", "hi"]),
            with(|o| (o.socket, o.message) = (Some(String::new()), Some("hi".into())))
        );
        assert_eq!(
            read(&["-t", "x", "y"]),
            with(|o| (o.target, o.message) = ("x".into(), Some("y".into())))
        );
    }

    #[test]
    fn an_option_that_needs_a_value_and_has_none_is_an_error() {
        let to = error("argument -t/--to: expected one argument");
        for argv in [
            &["-t"][..],
            &["-t", "--ping"],
            &["-t", "-q", "hi"],
            &["-t", "--", "x", "hi"],
            &["-t", "--"],
        ] {
            assert_eq!(read(argv), to, "{argv:?}");
        }
        let socket = error("argument --socket: expected one argument");
        for argv in [
            &["--socket"][..],
            &["--socket", "--ping"],
            &["--socket", "-x", "hi"],
            &["--socket", "--", "hi"],
        ] {
            assert_eq!(read(argv), socket, "{argv:?}");
        }
        assert_eq!(
            read(&["--timeout", "--", "5", "hi"]),
            error("argument --timeout: expected one argument")
        );
    }

    #[test]
    fn joined_short_options() {
        assert_eq!(
            read(&["-qt", "matrix", "hi"]),
            with(|o| (o.quiet, o.message) = (true, Some("hi".into())))
        );
        assert_eq!(
            read(&["-qtmatrix", "hi"]),
            with(|o| (o.quiet, o.message) = (true, Some("hi".into())))
        );
        assert_eq!(read(&["-qq"]), with(|o| o.quiet = true));
        assert_eq!(read(&["-qh"]), Parsed::Help);
        assert_eq!(read(&["-hq"]), Parsed::Help);
        // the value of `-t` is resolved before anything in the word is applied, so no help
        assert_eq!(
            read(&["-ht"]),
            error("argument -t/--to: expected one argument")
        );
        assert_eq!(read(&["-qx", "hi"]), error("unrecognized arguments: -x"));
        assert_eq!(
            read(&["-q-t", "hi"]),
            error("argument -q/--quiet: ignored explicit argument '-t'")
        );
    }

    #[test]
    fn a_flag_given_a_value_is_an_error() {
        assert_eq!(
            read(&["-q=1", "hi"]),
            error("argument -q/--quiet: ignored explicit argument '1'")
        );
        assert_eq!(
            read(&["--quiet=1", "hi"]),
            error("argument -q/--quiet: ignored explicit argument '1'")
        );
        assert_eq!(
            read(&["--ping=1"]),
            error("argument --ping: ignored explicit argument '1'")
        );
        assert_eq!(
            read(&["--text-only=x"]),
            error("argument --text-only: ignored explicit argument 'x'")
        );
    }

    #[test]
    fn the_help_wins_over_a_later_unknown_option_but_not_over_an_earlier_error() {
        for argv in [&["-h"][..], &["--help"], &["--bogus", "-h"], &["hi", "-h"]] {
            assert_eq!(read(argv), Parsed::Help, "{argv:?}");
        }
        assert_eq!(
            read(&["--timeout", "abc", "-h"]),
            error("argument --timeout: invalid float value: 'abc'")
        );
        assert_eq!(
            read(&["-t", "-h"]),
            error("argument -t/--to: expected one argument")
        );
    }

    #[test]
    fn the_timeout_is_read_as_python_reads_a_float() {
        let seconds = |t: &str| {
            with(|o| (o.timeout, o.message) = (python_float(t).unwrap(), Some("hi".into())))
        };
        assert_eq!(read(&["--timeout", "1_0", "hi"]), seconds("10"));
        assert_eq!(read(&["--timeout", " 5 ", "hi"]), seconds("5"));
        assert_eq!(read(&["--timeout=-1", "hi"]), seconds("-1"));
        assert_eq!(read(&["--timeout", "-1", "hi"]), seconds("-1"));
        assert_eq!(
            read(&["--timeout", "5", "--timeout", "6", "hi"]),
            seconds("6")
        );
        assert_eq!(
            read(&["--timeout", "abc", "hi"]),
            error("argument --timeout: invalid float value: 'abc'")
        );
        assert_eq!(python_float("inf"), Some(f64::INFINITY));
        assert!(python_float("nan").is_some_and(f64::is_nan));
        for good in ["1e3", ".5", "5.", "+2", "1_000.5", "0"] {
            assert!(python_float(good).is_some(), "{good}");
        }
        for bad in [
            "", "abc", "_1", "1_", "1__0", "1_.5", "0x10", "1,5", "--1", "5s",
        ] {
            assert_eq!(python_float(bad), None, "{bad}");
        }
    }

    #[test]
    fn the_options_may_come_before_or_after_the_message() {
        let all = with(|o| {
            o.quiet = true;
            o.text_only = true;
            o.ping = true;
            o.socket = Some("/s".into());
            o.message = Some("hi".into());
        });
        assert_eq!(
            read(&["-q", "--text-only", "--ping", "--socket", "/s", "hi"]),
            all
        );
        assert_eq!(
            read(&["hi", "--socket", "/s", "--ping", "--text-only", "-q"]),
            all
        );
        assert_eq!(
            read(&["--ping", "hi"]),
            with(|o| (o.ping, o.message) = (true, Some("hi".into())))
        );
    }
}
