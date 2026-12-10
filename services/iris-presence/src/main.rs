//! `iris-presence`: the command line around the library. See the crate documentation.

use iris_presence::commands::run_with;
use iris_presence::config::{load_env_file, Config};
use iris_presence::system::RealSystem;
use std::collections::HashMap;
use std::path::PathBuf;
use std::process::ExitCode;

/// The home directory: `HOME`, else the one the system names for this user.
#[allow(deprecated)]
fn home_dir() -> PathBuf {
    std::env::var_os("HOME")
        .filter(|h| !h.is_empty())
        .map(PathBuf::from)
        .or_else(std::env::home_dir)
        .unwrap_or_else(|| PathBuf::from("/"))
}

fn main() -> ExitCode {
    let args: Vec<String> = std::env::args_os()
        .skip(1)
        .map(|a| a.to_string_lossy().into_owned())
        .collect();
    let mut env: HashMap<String, String> = std::env::vars_os()
        .map(|(k, v)| {
            (
                k.to_string_lossy().into_owned(),
                v.to_string_lossy().into_owned(),
            )
        })
        .collect();
    let home = home_dir();
    load_env_file(&home.join(".config/iris/env"), &mut env);
    let cfg = match Config::from_env(&env, &home) {
        Ok(cfg) => cfg,
        Err(err) => {
            eprintln!("iris-presence: {err}");
            return ExitCode::from(1);
        }
    };
    let mut system = RealSystem::new(cfg.clone());
    let code = run_with(
        &args,
        &cfg,
        &mut system,
        &mut std::io::stdout().lock(),
        &mut std::io::stderr().lock(),
    );
    ExitCode::from(u8::try_from(code).unwrap_or(1))
}
