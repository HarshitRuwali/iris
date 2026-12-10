//! The usage and help text. Flags and syntax only; the setup steps are in the README.

/// The usage lines, printed with every usage error and at the top of the help.
pub const USAGE: &str = "usage: iris-google auth --account NAME [--write] (--listen PORT | --paste)
       iris-google check --account NAME
       iris-google tools --account NAME
       iris-google gmail search --account NAME --query Q [--max N]
       iris-google gmail raw --account NAME --id ID [--out FILE]
       iris-google gmail labels --account NAME
       iris-google calendar events --account NAME --from RFC3339 --to RFC3339
                   [--calendar ID]
       iris-google calendar create --account NAME --title T --start RFC3339
                   --end RFC3339 [--description D] [--calendar ID] [--dry-run]
       iris-google tasks lists --account NAME
       iris-google tasks list --account NAME [--list ID] [--due-by DATE]
                   [--show-completed]
       iris-google tasks add --account NAME --title T --due RFC3339 [--notes N]
                   [--list ID] [--timezone IANA] [--dry-run]
       iris-google tasks done --account NAME --id ID
       iris-google tasks undone --account NAME --id ID
";

const DETAILS: &str = "Read Gmail, Google Calendar and Google Tasks, create calendar events and
tasks, and tick tasks, through Google's hosted MCP servers. Output is one JSON
object per line on stdout, each with \"account\"; diagnostics go to stderr.

commands:
  auth       sign an account in; --write signs in the separate write token
             (calendar.events and tasks). --listen PORT waits for the redirect
             on 127.0.0.1:PORT, --paste reads the redirected URL from stdin
  check      the scopes of each token, then list_labels, list_calendars and
             list_task_lists (counts only; a Tasks failure is a warning)
  tools      each server's tool list next to this program's allowlist
  gmail      search | raw | labels (read token)
  calendar   events (read token) | create (write token)
  tasks      lists | list (read token) | add | done | undone (write token)

options:
  --account NAME   the account (a short lower-case word: personal, work)
  --query Q        a Gmail search query
  --max N          most threads to return (default 20)
  --id ID          a Gmail message id
  --out FILE       write the MIME bytes to FILE (mode 0600), not to stdout
  --from, --to     RFC 3339 times with an offset: 2026-12-05T00:00:00+05:30
  --calendar ID    a calendar id (create supports only the primary calendar)
  --title, --start, --end, --description   the event
  --list ID        a task list id (tasks add: the default list; tasks list:
                   every list)
  --due-by DATE    tasks scheduled on or before DATE, inclusive (YYYY-MM-DD)
  --show-completed also list ticked tasks
  --due T          when the task is due, RFC 3339 with an offset
  --notes N        the task's notes
  --timezone IANA  the task's zone; --due's offset must be its offset then
                   (default: this machine's zone, else UTC)
  --dry-run        print the request that create or add would send; call
                   nothing
  -h, --help       show this help

environment:
  IRIS_GOOGLE_DIR  credential directory (default ~/.config/iris-google)
  IRIS_GOOGLE_AUTH_URL, IRIS_GOOGLE_TOKEN_URL, IRIS_GOOGLE_GMAIL_URL,
  IRIS_GOOGLE_CALENDAR_URL, IRIS_GOOGLE_TASKS_URL
                   endpoint overrides: https to a Google host, or http to
                   127.0.0.1
  IRIS_GOOGLE_LOCALTIME, IRIS_GOOGLE_ZONEINFO
                   the link naming this machine's zone (default
                   /etc/localtime) and the zone files (default
                   /usr/share/zoneinfo)

exit status:
  0 done    1 failed    2 usage    3 not set up (a file or a scope is missing)
  4 refused by a safety rule    5 an approval or policy stands in the way
  6 Google answered with an HTTP or OAuth error
";

/// The whole `--help` text.
pub fn help() -> String {
    [USAGE, DETAILS].join("\n")
}

#[cfg(test)]
mod tests {
    use super::{help, USAGE};

    #[test]
    fn the_help_starts_with_the_usage_and_names_every_command_and_option() {
        let text = help();
        assert!(text.starts_with(USAGE));
        for word in [
            "auth",
            "check",
            "tools",
            "gmail",
            "calendar",
            "tasks",
            "lists",
            "add",
            "done",
            "undone",
            "--account",
            "--write",
            "--listen",
            "--paste",
            "--query",
            "--max",
            "--id",
            "--out",
            "--from",
            "--to",
            "--calendar",
            "--title",
            "--start",
            "--end",
            "--description",
            "--list",
            "--due-by",
            "--show-completed",
            "--due",
            "--notes",
            "--timezone",
            "--dry-run",
            "IRIS_GOOGLE_DIR",
        ] {
            assert!(text.contains(word), "{word}");
        }
        assert!(
            text.lines().all(|line| line.len() <= 80),
            "a line is wider than 80 columns"
        );
    }
}
