//! `iris-google`: Gmail and Google Calendar for Iris through Google's hosted MCP servers.
//!
//! A thin command line around the `iris-google-access` library, which holds the OAuth flow, the
//! MCP client, the tool allowlist and the scope rules. See the README for the setup and the
//! commands; `iris-google --help` has the flags and the exit status.

mod cli;
mod help;
mod run;

use iris_core::paths::Env;
use std::process::ExitCode;

fn main() -> ExitCode {
    let mut args = Vec::new();
    for arg in std::env::args_os().skip(1) {
        match arg.into_string() {
            Ok(text) => args.push(text),
            Err(_) => {
                eprintln!("iris-google: an argument is not valid UTF-8");
                return ExitCode::from(run::EXIT_USAGE);
            }
        }
    }
    let env = Env::process();
    let (stdin, stdout, stderr) = (std::io::stdin(), std::io::stdout(), std::io::stderr());
    let (mut input, mut out, mut err) = (stdin.lock(), stdout.lock(), stderr.lock());
    ExitCode::from(run::execute(&args, &env, &mut input, &mut out, &mut err))
}
