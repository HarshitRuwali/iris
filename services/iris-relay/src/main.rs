//! `iris-relay`: watches the voice relay. See the crate documentation and the README.

use iris_intents::{LearnedAliases, Matcher};
use iris_relay::cli::{self, Command, USAGE};
use iris_relay::decide::Engine;
use iris_relay::settings::{process_env, Settings};
use iris_relay::{compare, shadow};
use std::io::{self, Read, Write};
use std::process::ExitCode;

/// Exit code for a problem with the arguments.
const USAGE_EXIT: u8 = 2;
/// Exit code for a failure while running.
const FAILED_EXIT: u8 = 1;

fn main() -> ExitCode {
    let args: Vec<String> = std::env::args_os()
        .skip(1)
        .map(|a| a.to_string_lossy().into_owned())
        .collect();
    match cli::parse(&args) {
        Ok(Command::Help) => {
            print!("{USAGE}");
            ExitCode::SUCCESS
        }
        Ok(Command::Shadow(shadow_args)) => run_shadow(&shadow_args),
        Ok(Command::Compare(compare_args)) => run_compare(&compare_args),
        Err(why) => {
            eprintln!("iris-relay: {}\n\n{USAGE}", why.0);
            ExitCode::from(USAGE_EXIT)
        }
    }
}

fn run_shadow(args: &cli::ShadowArgs) -> ExitCode {
    let env = match process_env(args.env_file.as_deref()) {
        Ok(env) => env,
        Err(e) => {
            eprintln!("iris-relay: {e}");
            return ExitCode::from(FAILED_EXIT);
        }
    };
    let settings = match Settings::from_env(&env) {
        Ok(settings) => settings,
        Err(e) => {
            eprintln!("iris-relay: {e}");
            return ExitCode::from(FAILED_EXIT);
        }
    };
    let learned = LearnedAliases::standard(&env)
        .with_note(|note| iris_core::log::line(&format!("shadow: notice {note}")));
    let engine = Engine::new(settings, Matcher::builtin(learned));
    let options = shadow::Options {
        once: args.once,
        from: args.from,
        interval: args.interval,
    };
    let stdout = io::stdout();
    match shadow::run(&engine, &options, &mut stdout.lock()) {
        Ok(_) => ExitCode::SUCCESS,
        Err(_) => ExitCode::from(FAILED_EXIT),
    }
}

/// The text of `source`: a file, or standard input for `-`. `None` when it cannot be read.
fn read_source(source: &str) -> Option<String> {
    let mut bytes = Vec::new();
    let read = if source == "-" {
        io::stdin().lock().read_to_end(&mut bytes).map(|_| ())
    } else {
        std::fs::File::open(source).and_then(|mut f| f.read_to_end(&mut bytes).map(|_| ()))
    };
    match read {
        Ok(()) => Some(String::from_utf8_lossy(&bytes).into_owned()),
        Err(e) => {
            eprintln!("iris-relay: cannot read {source}: {}", e.kind());
            None
        }
    }
}

fn run_compare(args: &cli::CompareArgs) -> ExitCode {
    let journal_source = args.journal.as_deref().unwrap_or("-");
    let Some(journal) = read_source(journal_source) else {
        return ExitCode::from(FAILED_EXIT);
    };
    let lines = match args.lines.as_deref() {
        Some(source) => match read_source(source) {
            Some(text) => text,
            None => return ExitCode::from(FAILED_EXIT),
        },
        None => String::new(),
    };
    let report = compare::compare(&lines, &journal, args.only_differ);
    let mut stdout = io::stdout().lock();
    if stdout.write_all(report.as_bytes()).is_err() {
        return ExitCode::from(FAILED_EXIT);
    }
    ExitCode::SUCCESS
}
