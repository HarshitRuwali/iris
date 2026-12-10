//! The command line.
//!
//! ```text
//! iris-google auth --account NAME [--write] (--listen PORT | --paste)
//! iris-google check --account NAME
//! iris-google tools --account NAME
//! iris-google gmail search --account NAME --query Q [--max N]
//! iris-google gmail raw --account NAME --id ID [--out FILE]
//! iris-google gmail labels --account NAME
//! iris-google calendar events --account NAME --from RFC3339 --to RFC3339 [--calendar ID]
//! iris-google calendar create --account NAME --title T --start RFC3339 --end RFC3339
//!     [--description D] [--calendar ID] [--dry-run]
//! iris-google tasks lists --account NAME
//! iris-google tasks list --account NAME [--list ID] [--due-before RFC3339] [--show-completed]
//! iris-google tasks add --account NAME --title T --due RFC3339 [--notes N] [--list ID]
//!     [--timezone IANA] [--dry-run]
//! iris-google tasks done --account NAME --id ID
//! iris-google tasks undone --account NAME --id ID
//! ```
//!
//! Options may come in any order, as `--name value` or `--name=value`. A value is whatever
//! follows, even when it starts with `-` (a Gmail query often does). Giving an option twice,
//! one the command does not take, or leaving out a required one is a usage error.

/// The long options: `(name, takes a value)`. The docs check reads this table.
const OPTIONS: &[(&str, bool)] = &[
    ("--account", true),
    ("--write", false),
    ("--listen", true),
    ("--paste", false),
    ("--query", true),
    ("--max", true),
    ("--id", true),
    ("--out", true),
    ("--from", true),
    ("--to", true),
    ("--calendar", true),
    ("--title", true),
    ("--start", true),
    ("--end", true),
    ("--description", true),
    ("--list", true),
    ("--due-before", true),
    ("--show-completed", false),
    ("--due", true),
    ("--notes", true),
    ("--timezone", true),
    ("--dry-run", false),
    ("--help", false),
];

/// How `auth` receives the redirect.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum AuthMode {
    /// Listen on `127.0.0.1:PORT`.
    Listen(u16),
    /// Read the redirected URL from stdin.
    Paste,
}

/// What a command line asks for.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Command {
    /// `--help`.
    Help,
    /// Sign an account in.
    Auth {
        account: String,
        write: bool,
        mode: AuthMode,
    },
    /// Show tokens and test both servers.
    Check { account: String },
    /// Show the servers' tool lists next to the allowlist.
    Tools { account: String },
    /// Search threads.
    GmailSearch {
        account: String,
        query: String,
        max: usize,
    },
    /// Fetch a message as raw MIME.
    GmailRaw {
        account: String,
        id: String,
        out: Option<String>,
    },
    /// List labels.
    GmailLabels { account: String },
    /// List events.
    CalendarEvents {
        account: String,
        from: String,
        to: String,
        calendar: Option<String>,
    },
    /// Create an event (or show the request).
    CalendarCreate {
        account: String,
        title: String,
        start: String,
        end: String,
        description: Option<String>,
        calendar: Option<String>,
        dry_run: bool,
    },
    /// List the task lists.
    TasksLists { account: String },
    /// List tasks.
    TasksList {
        account: String,
        list: Option<String>,
        due_before: Option<String>,
        show_completed: bool,
    },
    /// Create a task (or show the request).
    TasksAdd {
        account: String,
        title: String,
        notes: Option<String>,
        due: String,
        list: Option<String>,
        time_zone: Option<String>,
        dry_run: bool,
    },
    /// Tick a task.
    TasksDone { account: String, id: String },
    /// Untick a task.
    TasksUndone { account: String, id: String },
}

/// The default of `gmail search --max`.
pub const DEFAULT_MAX: usize = 20;

/// The options given: `(name, value)`, in order.
struct Given(Vec<(String, Option<String>)>);

impl Given {
    fn flag(&self, name: &str) -> bool {
        self.0.iter().any(|(n, _)| n == name)
    }

    fn value(&self, name: &str) -> Option<String> {
        self.0
            .iter()
            .find(|(n, _)| n == name)
            .and_then(|(_, v)| v.clone())
    }

    fn required(&self, name: &str) -> Result<String, String> {
        self.value(name)
            .filter(|v| !v.is_empty())
            .ok_or_else(|| format!("{name} is required"))
    }
}

/// Read `words` as options. Only the names in `allowed` are accepted.
fn read_options(words: &[String], allowed: &[&str]) -> Result<Given, String> {
    let mut given: Vec<(String, Option<String>)> = Vec::new();
    let mut at = 0;
    while let Some(word) = words.get(at) {
        at += 1;
        let (name, inline) = match word.split_once('=') {
            Some((name, value)) if name.starts_with("--") => (name, Some(value.to_owned())),
            _ => (word.as_str(), None),
        };
        let Some((_, takes_value)) = OPTIONS.iter().find(|(n, _)| *n == name) else {
            return Err(format!("unknown option or argument {word:?}"));
        };
        if !allowed.contains(&name) {
            return Err(format!("{name} is not an option of this command"));
        }
        if given.iter().any(|(n, _)| n == name) {
            return Err(format!("{name} given twice"));
        }
        let value = match (takes_value, inline) {
            (true, Some(value)) => Some(value),
            (true, None) => {
                let value = words
                    .get(at)
                    .ok_or_else(|| format!("{name} needs a value"))?;
                at += 1;
                Some(value.clone())
            }
            (false, None) => None,
            (false, Some(_)) => return Err(format!("{name} takes no value")),
        };
        given.push((name.to_owned(), value));
    }
    Ok(Given(given))
}

fn max_of(given: &Given) -> Result<usize, String> {
    match given.value("--max") {
        None => Ok(DEFAULT_MAX),
        Some(text) => text
            .parse::<usize>()
            .ok()
            .filter(|n| (1..=10_000).contains(n))
            .ok_or_else(|| "--max must be a number from 1 to 10000".to_owned()),
    }
}

fn port_of(text: &str) -> Result<u16, String> {
    text.parse::<u16>()
        .ok()
        .filter(|p| *p > 0)
        .ok_or_else(|| "--listen needs a port from 1 to 65535".to_owned())
}

/// Read the options of a command. `None` when `--help` was given, which every command accepts.
fn read_or_help(rest: &[String], allowed: &[&str]) -> Result<Option<Given>, String> {
    let mut names = allowed.to_vec();
    names.push("--help");
    let given = read_options(rest, &names)?;
    Ok((!given.flag("--help")).then_some(given))
}

fn parse_auth(rest: &[String]) -> Result<Command, String> {
    let allowed = ["--account", "--write", "--listen", "--paste"];
    let Some(given) = read_or_help(rest, &allowed)? else {
        return Ok(Command::Help);
    };
    let mode = match (given.value("--listen"), given.flag("--paste")) {
        (Some(port), false) => AuthMode::Listen(port_of(&port)?),
        (None, true) => AuthMode::Paste,
        _ => return Err("give exactly one of --listen PORT and --paste".to_owned()),
    };
    Ok(Command::Auth {
        account: given.required("--account")?,
        write: given.flag("--write"),
        mode,
    })
}

/// `check` and `tools`, which take only the account.
fn parse_account_only(command: &str, rest: &[String]) -> Result<Command, String> {
    let Some(given) = read_or_help(rest, &["--account"])? else {
        return Ok(Command::Help);
    };
    let account = given.required("--account")?;
    Ok(match command {
        "check" => Command::Check { account },
        _ => Command::Tools { account },
    })
}

fn parse_gmail(args: &[String]) -> Result<Command, String> {
    let rest = args.get(1..).unwrap_or_default();
    match args.first().map(String::as_str) {
        Some("search") => parse_gmail_search(rest),
        Some("raw") => parse_gmail_raw(rest),
        Some("labels") => parse_gmail_labels(rest),
        other => Err(format!(
            "gmail has no command {:?}; see --help",
            other.unwrap_or("")
        )),
    }
}

fn parse_gmail_search(rest: &[String]) -> Result<Command, String> {
    let Some(given) = read_or_help(rest, &["--account", "--query", "--max"])? else {
        return Ok(Command::Help);
    };
    Ok(Command::GmailSearch {
        account: given.required("--account")?,
        query: given.required("--query")?,
        max: max_of(&given)?,
    })
}

fn parse_gmail_raw(rest: &[String]) -> Result<Command, String> {
    let Some(given) = read_or_help(rest, &["--account", "--id", "--out"])? else {
        return Ok(Command::Help);
    };
    Ok(Command::GmailRaw {
        account: given.required("--account")?,
        id: given.required("--id")?,
        out: given.value("--out"),
    })
}

fn parse_gmail_labels(rest: &[String]) -> Result<Command, String> {
    let Some(given) = read_or_help(rest, &["--account"])? else {
        return Ok(Command::Help);
    };
    Ok(Command::GmailLabels {
        account: given.required("--account")?,
    })
}

fn parse_calendar(args: &[String]) -> Result<Command, String> {
    let rest = args.get(1..).unwrap_or_default();
    match args.first().map(String::as_str) {
        Some("events") => parse_calendar_events(rest),
        Some("create") => parse_calendar_create(rest),
        other => Err(format!(
            "calendar has no command {:?}; see --help",
            other.unwrap_or("")
        )),
    }
}

fn parse_calendar_events(rest: &[String]) -> Result<Command, String> {
    let allowed = ["--account", "--from", "--to", "--calendar"];
    let Some(given) = read_or_help(rest, &allowed)? else {
        return Ok(Command::Help);
    };
    Ok(Command::CalendarEvents {
        account: given.required("--account")?,
        from: given.required("--from")?,
        to: given.required("--to")?,
        calendar: given.value("--calendar"),
    })
}

fn parse_calendar_create(rest: &[String]) -> Result<Command, String> {
    let allowed = [
        "--account",
        "--title",
        "--start",
        "--end",
        "--description",
        "--calendar",
        "--dry-run",
    ];
    let Some(given) = read_or_help(rest, &allowed)? else {
        return Ok(Command::Help);
    };
    Ok(Command::CalendarCreate {
        account: given.required("--account")?,
        title: given.required("--title")?,
        start: given.required("--start")?,
        end: given.required("--end")?,
        description: given.value("--description"),
        calendar: given.value("--calendar"),
        dry_run: given.flag("--dry-run"),
    })
}

fn parse_tasks(args: &[String]) -> Result<Command, String> {
    let rest = args.get(1..).unwrap_or_default();
    match args.first().map(String::as_str) {
        Some("lists") => parse_tasks_lists(rest),
        Some("list") => parse_tasks_list(rest),
        Some("add") => parse_tasks_add(rest),
        Some(word @ ("done" | "undone")) => parse_tasks_tick(word, rest),
        other => Err(format!(
            "tasks has no command {:?}; see --help",
            other.unwrap_or("")
        )),
    }
}

fn parse_tasks_lists(rest: &[String]) -> Result<Command, String> {
    let Some(given) = read_or_help(rest, &["--account"])? else {
        return Ok(Command::Help);
    };
    Ok(Command::TasksLists {
        account: given.required("--account")?,
    })
}

fn parse_tasks_list(rest: &[String]) -> Result<Command, String> {
    let allowed = ["--account", "--list", "--due-before", "--show-completed"];
    let Some(given) = read_or_help(rest, &allowed)? else {
        return Ok(Command::Help);
    };
    Ok(Command::TasksList {
        account: given.required("--account")?,
        list: given.value("--list"),
        due_before: given.value("--due-before"),
        show_completed: given.flag("--show-completed"),
    })
}

fn parse_tasks_add(rest: &[String]) -> Result<Command, String> {
    let allowed = [
        "--account",
        "--title",
        "--due",
        "--notes",
        "--list",
        "--timezone",
        "--dry-run",
    ];
    let Some(given) = read_or_help(rest, &allowed)? else {
        return Ok(Command::Help);
    };
    Ok(Command::TasksAdd {
        account: given.required("--account")?,
        title: given.required("--title")?,
        notes: given.value("--notes"),
        due: given.required("--due")?,
        list: given.value("--list"),
        time_zone: given.value("--timezone"),
        dry_run: given.flag("--dry-run"),
    })
}

/// `tasks done` and `tasks undone`, which take the account and a task id.
fn parse_tasks_tick(word: &str, rest: &[String]) -> Result<Command, String> {
    let Some(given) = read_or_help(rest, &["--account", "--id"])? else {
        return Ok(Command::Help);
    };
    let account = given.required("--account")?;
    let id = given.required("--id")?;
    Ok(if word == "done" {
        Command::TasksDone { account, id }
    } else {
        Command::TasksUndone { account, id }
    })
}

/// Read a command line (without the program name). `Err` is a usage error.
pub fn parse(args: &[String]) -> Result<Command, String> {
    let first = args.first().map(String::as_str).unwrap_or("--help");
    let rest = args.get(1..).unwrap_or_default();
    match first {
        "--help" | "-h" | "help" => Ok(Command::Help),
        "auth" => parse_auth(rest),
        "check" | "tools" => parse_account_only(first, rest),
        "gmail" => parse_gmail(rest),
        "calendar" => parse_calendar(rest),
        "tasks" => parse_tasks(rest),
        other => Err(format!("unknown command {other:?}; see --help")),
    }
}

#[cfg(test)]
mod tests {
    use super::{parse, AuthMode, Command, DEFAULT_MAX};

    fn words(line: &str) -> Vec<String> {
        line.split(' ')
            .filter(|w| !w.is_empty())
            .map(str::to_owned)
            .collect()
    }

    fn ok(line: &str) -> Command {
        parse(&words(line)).unwrap_or_else(|e| panic!("{line}: {e}"))
    }

    fn err(line: &str) -> String {
        parse(&words(line)).unwrap_err()
    }

    #[test]
    fn auth_takes_listen_or_paste_and_an_optional_write() {
        assert_eq!(
            ok("auth --account personal --listen 8765"),
            Command::Auth {
                account: "personal".into(),
                write: false,
                mode: AuthMode::Listen(8765)
            }
        );
        assert_eq!(
            ok("auth --write --paste --account=work"),
            Command::Auth {
                account: "work".into(),
                write: true,
                mode: AuthMode::Paste
            }
        );
        assert!(err("auth --account a").contains("exactly one"));
        assert!(err("auth --account a --paste --listen 1").contains("exactly one"));
        assert!(err("auth --account a --listen 0").contains("port"));
        assert!(err("auth --account a --listen http").contains("port"));
        assert!(err("auth --paste").contains("--account is required"));
    }

    #[test]
    fn gmail_commands() {
        assert_eq!(
            ok("gmail search --account personal --query in:inbox"),
            Command::GmailSearch {
                account: "personal".into(),
                query: "in:inbox".into(),
                max: DEFAULT_MAX
            }
        );
        assert_eq!(
            ok("gmail search --max 5 --account p --query -in:sent"),
            Command::GmailSearch {
                account: "p".into(),
                query: "-in:sent".into(),
                max: 5
            },
        );
        assert_eq!(
            ok("gmail raw --account p --id 18f1 --out /tmp/x.eml"),
            Command::GmailRaw {
                account: "p".into(),
                id: "18f1".into(),
                out: Some("/tmp/x.eml".into())
            }
        );
        assert_eq!(
            ok("gmail labels --account p"),
            Command::GmailLabels {
                account: "p".into()
            }
        );
        assert!(err("gmail search --account p --query q --max 0").contains("--max"));
        assert!(err("gmail search --account p --query q --max many").contains("--max"));
        assert!(err("gmail search --account p").contains("--query is required"));
        assert!(err("gmail nothing --account p").contains("no command"));
        assert!(err("gmail").contains("no command"));
    }

    #[test]
    fn calendar_commands() {
        assert_eq!(
            ok("calendar events --account p --from 2026-12-05T00:00:00Z --to 2026-12-06T00:00:00Z --calendar c@x"),
            Command::CalendarEvents {
                account: "p".into(),
                from: "2026-12-05T00:00:00Z".into(),
                to: "2026-12-06T00:00:00Z".into(),
                calendar: Some("c@x".into()),
            }
        );
        let create = ok("calendar create --account p --title Dentist --start 2026-12-05T10:00:00Z --end 2026-12-05T11:00:00Z --dry-run");
        assert_eq!(
            create,
            Command::CalendarCreate {
                account: "p".into(),
                title: "Dentist".into(),
                start: "2026-12-05T10:00:00Z".into(),
                end: "2026-12-05T11:00:00Z".into(),
                description: None,
                calendar: None,
                dry_run: true,
            }
        );
        assert!(
            err("calendar create --account p --title T --start s").contains("--end is required")
        );
    }

    #[test]
    fn tasks_commands() {
        assert_eq!(
            ok("tasks lists --account p"),
            Command::TasksLists {
                account: "p".into()
            }
        );
        assert_eq!(
            ok("tasks list --account p"),
            Command::TasksList {
                account: "p".into(),
                list: None,
                due_before: None,
                show_completed: false,
            }
        );
        assert_eq!(
            ok("tasks list --account p --list L1 --due-before 2026-12-12T23:00:00+05:30 --show-completed"),
            Command::TasksList {
                account: "p".into(),
                list: Some("L1".into()),
                due_before: Some("2026-12-12T23:00:00+05:30".into()),
                show_completed: true,
            }
        );
        assert_eq!(
            ok("tasks add --account p --title Call --due 2026-12-12T13:00:00+05:30 --dry-run"),
            Command::TasksAdd {
                account: "p".into(),
                title: "Call".into(),
                notes: None,
                due: "2026-12-12T13:00:00+05:30".into(),
                list: None,
                time_zone: None,
                dry_run: true,
            }
        );
        assert_eq!(
            ok("tasks add --account p --title Call --due d --notes n --list L --timezone Asia/Kolkata"),
            Command::TasksAdd {
                account: "p".into(),
                title: "Call".into(),
                notes: Some("n".into()),
                due: "d".into(),
                list: Some("L".into()),
                time_zone: Some("Asia/Kolkata".into()),
                dry_run: false,
            }
        );
        assert_eq!(
            ok("tasks done --account p --id t1"),
            Command::TasksDone {
                account: "p".into(),
                id: "t1".into()
            }
        );
        assert_eq!(
            ok("tasks undone --id t1 --account p"),
            Command::TasksUndone {
                account: "p".into(),
                id: "t1".into()
            }
        );
        assert!(err("tasks add --account p --title T").contains("--due is required"));
        assert!(err("tasks add --account p --due d").contains("--title is required"));
        assert!(err("tasks done --account p").contains("--id is required"));
        assert!(err("tasks lists --account p --list L").contains("not an option"));
        assert!(err("tasks list --account p --dry-run").contains("not an option"));
        assert!(err("tasks done --account p --id t --show-completed").contains("not an option"));
        assert!(err("tasks delete --account p --id t").contains("no command"));
        assert!(err("tasks").contains("no command"));
        assert!(
            err("calendar events --account p --from f --to t --due x").contains("not an option")
        );
    }

    #[test]
    fn check_tools_and_help() {
        assert_eq!(
            ok("check --account p"),
            Command::Check {
                account: "p".into()
            }
        );
        assert_eq!(
            ok("tools --account p"),
            Command::Tools {
                account: "p".into()
            }
        );
        for line in [
            "",
            "--help",
            "-h",
            "help",
            "check --help",
            "gmail search --help",
            "tasks add --help",
            "tasks list --help",
            "tasks done --help",
            "auth --help",
        ] {
            assert_eq!(ok(line), Command::Help, "{line:?}");
        }
    }

    #[test]
    fn mistakes_are_usage_errors() {
        assert!(err("frobnicate").contains("unknown command"));
        assert!(err("check --account p --account q").contains("twice"));
        assert!(err("check --account").contains("needs a value"));
        assert!(err("check --account p --write").contains("not an option of this command"));
        assert!(err("check --account p --bogus").contains("unknown option"));
        assert!(err("check --account p extra").contains("unknown option or argument"));
        assert!(
            err("calendar create --account p --dry-run=yes --title t --start s --end e")
                .contains("takes no value")
        );
        assert!(err("check --account=").contains("--account is required"));
    }
}
