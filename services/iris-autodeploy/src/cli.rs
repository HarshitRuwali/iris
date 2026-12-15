//! The command line: `tick [--dry-run]`, `status`, `pause`, `resume`.

pub const USAGE: &str = "usage: iris-autodeploy <command>

Deploy origin/master when its CI is green and the voice loop is idle. The timer
iris-autodeploy.timer runs `tick` every 5 minutes; see docs/voice/autodeploy.md.

commands:
  tick [--dry-run]  one pass: check the deploy checkout, fetch, wait for CI,
                    deploy when idle, verify, post to Matrix. --dry-run
                    decides and says what it would do; it posts, writes and
                    installs nothing
  status            what is deployed, what origin/master is, what CI says,
                    the last result and any remembered failure
  pause             stop deploying (a flag file) until `resume`
  resume            lift the pause

options:
  -h, --help        show this help and exit
";

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Command {
    Tick { dry_run: bool },
    Status,
    Pause,
    Resume,
    Help,
}

/// Read the arguments (without the program name).
pub fn parse(args: &[String]) -> Result<Command, String> {
    let words: Vec<&str> = args.iter().map(String::as_str).collect();
    match words.as_slice() {
        [] => Err("a command is needed".to_owned()),
        ["-h" | "--help" | "help"] => Ok(Command::Help),
        ["tick"] => Ok(Command::Tick { dry_run: false }),
        ["tick", "--dry-run"] => Ok(Command::Tick { dry_run: true }),
        ["tick", other, ..] => Err(format!("tick takes no argument {other:?} but --dry-run")),
        ["status"] => Ok(Command::Status),
        ["pause"] => Ok(Command::Pause),
        ["resume"] => Ok(Command::Resume),
        [command, ..] => Err(format!("unknown command {command:?}")),
    }
}

#[cfg(test)]
mod tests {
    use super::{parse, Command, USAGE};

    fn p(words: &[&str]) -> Result<Command, String> {
        parse(&words.iter().map(|w| (*w).to_owned()).collect::<Vec<_>>())
    }

    #[test]
    fn every_command_parses() {
        assert_eq!(p(&["tick"]), Ok(Command::Tick { dry_run: false }));
        assert_eq!(
            p(&["tick", "--dry-run"]),
            Ok(Command::Tick { dry_run: true })
        );
        assert_eq!(p(&["status"]), Ok(Command::Status));
        assert_eq!(p(&["pause"]), Ok(Command::Pause));
        assert_eq!(p(&["resume"]), Ok(Command::Resume));
        assert_eq!(p(&["--help"]), Ok(Command::Help));
    }

    #[test]
    fn anything_else_is_refused() {
        assert!(p(&[]).is_err());
        assert!(p(&["deploy"]).is_err());
        assert!(p(&["tick", "--force"]).is_err());
        assert!(p(&["status", "extra"]).is_err());
    }

    #[test]
    fn the_help_names_every_command() {
        for word in ["tick [--dry-run]", "status", "pause", "resume", "--help"] {
            assert!(USAGE.contains(word), "{word}");
        }
    }
}
