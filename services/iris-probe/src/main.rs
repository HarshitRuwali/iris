//! `iris-probe`: test Iris end to end the way a person uses her, score the answers and post a
//! short scorecard. See the README for the commands and `docs/voice/probe.md` for the setup.

mod app;
mod cli;
mod eval;
mod history;
mod matrix;
mod scorecard;
mod suite;
mod voice;

use iris_core::paths::Env;
use std::process::ExitCode;

fn main() -> ExitCode {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let code = app::execute(
        &args,
        &Env::process(),
        &mut std::io::stdout().lock(),
        &mut std::io::stderr().lock(),
    );
    ExitCode::from(code)
}
