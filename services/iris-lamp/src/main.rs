//! `iris-lamp`: the command and daemon for the desk lamp. See the library for how it works and
//! the README for the commands.

use iris_core::paths::Env;
use iris_lamp::app::{run, App};
use iris_lamp::config::Config;
use std::io::Write;
use std::process::ExitCode;

fn main() -> ExitCode {
    let args: Vec<String> = std::env::args_os()
        .skip(1)
        .map(|arg| arg.to_string_lossy().into_owned())
        .collect();
    let app = App::system(Config::from_env(&Env::process()));
    let (code, text) = run(&args, &app);
    if !text.is_empty() {
        let _ = if code == 0 {
            writeln!(std::io::stdout().lock(), "{text}")
        } else {
            writeln!(std::io::stderr().lock(), "{text}")
        };
    }
    ExitCode::from(code)
}
