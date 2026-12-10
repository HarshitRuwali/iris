//! `iris-autodeploy`: deploy Iris when a merge to `master` has passed CI and the voice loop is
//! idle. A systemd timer runs `iris-autodeploy tick` every five minutes; the gates, the
//! rollback and the reasons are in docs/voice/autodeploy.md.

mod check;
mod ci;
mod cli;
mod decide;
mod deployed;
mod gitinfo;
mod host;
mod installer;
mod lock;
mod redact;
mod state;
mod system;
mod tick;
#[cfg(test)]
mod tick_tests;

use cli::Command;
use iris_core::paths::{self, Env};
use std::path::PathBuf;
use std::process::ExitCode;
use tick::{Config, Paths};

/// The files of the deployer, from the environment.
fn config(env: &Env, dry_run: bool) -> Result<Config, String> {
    let data = paths::data_dir(env).map_err(|e| e.to_string())?;
    let hermes_home = paths::hermes_home(env).map_err(|e| e.to_string())?;
    let paths = Paths {
        state: data.join("autodeploy").join("state.json"),
        paused: data.join("autodeploy").join("paused"),
        deployed: data.join("deployed.json"),
    };
    Ok(Config::new(paths, hermes_home, dry_run))
}

/// The lock file: in the runtime directory, else beside the state.
fn lock_path(env: &Env) -> Result<PathBuf, String> {
    match paths::runtime_dir(env) {
        Ok(dir) => Ok(dir.join("iris-autodeploy.lock")),
        Err(_) => Ok(paths::data_dir(env)
            .map_err(|e| e.to_string())?
            .join("autodeploy")
            .join("lock")),
    }
}

/// `tick`: take the lock, then run one pass.
fn run_tick(env: Env, dry_run: bool) -> Result<(), String> {
    let cfg = config(&env, dry_run)?;
    let lock =
        lock::acquire(&lock_path(&env)?).map_err(|e| format!("cannot take the lock: {e}"))?;
    if lock.is_none() {
        println!("another tick is running; nothing to do");
        return Ok(());
    }
    let host = system::System::from_env(env)?;
    println!("{}", tick::tick(&host, &cfg)?);
    Ok(())
}

fn run(command: Command) -> Result<(), String> {
    let env = Env::process();
    match command {
        Command::Help => print!("{}", cli::USAGE),
        Command::Pause => {
            state::pause(&config(&env, false)?.paths.paused)?;
            println!("paused: ticks deploy nothing until `iris-autodeploy resume`");
        }
        Command::Resume => {
            state::resume(&config(&env, false)?.paths.paused)?;
            println!("resumed");
        }
        Command::Status => {
            let cfg = config(&env, false)?;
            let host = system::System::from_env(env)?;
            print!("{}", tick::status(&host, &cfg)?);
        }
        Command::Tick { dry_run } => return run_tick(env, dry_run),
    }
    Ok(())
}

fn main() -> ExitCode {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let command = match cli::parse(&args) {
        Ok(command) => command,
        Err(e) => {
            eprint!("{}", cli::USAGE);
            eprintln!("iris-autodeploy: {e}");
            return ExitCode::from(2);
        }
    };
    match run(command) {
        Ok(()) => ExitCode::SUCCESS,
        Err(e) => {
            eprintln!("iris-autodeploy: {e}");
            ExitCode::from(1)
        }
    }
}
