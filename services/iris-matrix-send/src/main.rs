//! `iris-matrix-send`: post a message to Matrix through the running Hermes gateway.
//!
//! A drop-in for the Python client it replaces: the same options, the same text on stdout and
//! stderr, the same exit status. The protocol and the failures are in the `iris-matrix` library;
//! this is the command line around it. See the README for the options.

mod cli;
mod help;
mod run;

use iris_core::paths::Env;
use std::process::ExitCode;

fn main() -> ExitCode {
    let args: Vec<_> = std::env::args_os().skip(1).collect();
    let code = run::execute(
        &args,
        &Env::process(),
        &mut std::io::stdin().lock(),
        &mut std::io::stdout().lock(),
        &mut std::io::stderr().lock(),
    );
    ExitCode::from(code)
}
