//! The usage and help text. The layout is argparse's at 80 columns, which is what the Python
//! client printed, so a script that shows it shows the same thing.

/// The usage lines, printed with every usage error and at the top of the help.
pub const USAGE: &str = "usage: iris-matrix-send [-h] [-q] [-t TARGET] [--socket SOCKET]
                        [--timeout TIMEOUT] [--text-only] [--ping]
                        [message]
";

/// The rest of `--help`, after the usage lines and a blank line.
const DETAILS: &str = "Post to Matrix through the running Hermes gateway (never `hermes send`).

positional arguments:
  message            the text; stdin when absent or '-'

options:
  -h, --help         show this help message and exit
  -q, --quiet        print nothing on success
  -t, --to TARGET    matrix, matrix:<room>[:<thread>], push, <platform> or
                     <platform>:<chat_id> (default matrix); channels are text
                     only and fall back to matrix
  --socket SOCKET    outbox socket (default: $HERMES_MATRIX_OUTBOX, else
                     $XDG_RUNTIME_DIR/hermes-matrix-outbox.sock)
  --timeout TIMEOUT  seconds to wait for the send (default 120)
  --text-only        post the text verbatim: MEDIA: lines upload nothing
  --ping             send nothing; exit 0 when the gateway could send right
                     now
";

/// The whole `--help` text.
pub fn help() -> String {
    format!("{USAGE}\n{DETAILS}")
}

#[cfg(test)]
mod tests {
    use super::{help, USAGE};

    #[test]
    fn the_help_names_every_flag_and_starts_with_the_usage() {
        let text = help();
        assert!(text.starts_with(USAGE));
        for flag in [
            "-h, --help",
            "-q, --quiet",
            "-t, --to TARGET",
            "--socket SOCKET",
            "--timeout TIMEOUT",
            "--text-only",
            "--ping",
        ] {
            assert!(text.contains(flag), "{flag}");
        }
        assert!(
            text.lines().all(|line| line.len() <= 80),
            "a line is wider than 80 columns"
        );
    }
}
