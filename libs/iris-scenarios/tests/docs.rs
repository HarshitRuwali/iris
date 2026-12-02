//! The docs of the scenarios must not drift from the command: every option they show with
//! `iris-scenarios` is one the parser takes, every variable they name is read, and the times
//! they quote are the constants in the code.

use std::fs;
use std::path::PathBuf;

use iris_scenarios::cli::FLAGS;
use iris_scenarios::scenario::{DEFAULT_SETTLE_MS, MAX_SLEEP_MS};

fn read(path: PathBuf) -> String {
    fs::read_to_string(&path).unwrap_or_else(|e| panic!("{}: {e}", path.display()))
}

fn docs() -> Vec<(String, String)> {
    let crate_dir = PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let repo = iris_scenarios::cli::repo_root();
    vec![
        ("README.md".to_string(), read(crate_dir.join("README.md"))),
        (
            "docs/voice/development.md".to_string(),
            read(repo.join("docs").join("voice").join("development.md")),
        ),
    ]
}

#[test]
fn every_option_the_docs_show_with_the_command_is_one_the_parser_takes() {
    for (name, text) in docs() {
        for line in text.lines().filter(|l| l.contains("iris-scenarios")) {
            for word in line.split(|c: char| c.is_whitespace() || c == '`' || c == '\'') {
                if word.starts_with("--") && !word.starts_with("--locked") {
                    let flag =
                        word.trim_end_matches(|c: char| !c.is_ascii_alphanumeric() && c != '-');
                    assert!(
                        FLAGS.contains(&flag),
                        "{name} shows {flag}, which the parser does not take: {line}"
                    );
                }
            }
        }
    }
}

#[test]
fn every_variable_the_docs_name_is_read_by_the_code() {
    let crate_dir = PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let code = [
        read(crate_dir.join("src").join("cli.rs")),
        read(crate_dir.join("tests").join("scenarios.rs")),
    ]
    .join("\n");
    for (name, text) in docs() {
        for word in
            text.split(|c: char| !(c.is_ascii_uppercase() || c == '_' || c.is_ascii_digit()))
        {
            let ours = word.starts_with("IRIS_SCENARIOS_") || word == "IRIS_RELAY_CMD";
            if ours && word.len() > 12 {
                assert!(
                    code.contains(word),
                    "{name} names {word}, which no code reads"
                );
            }
        }
    }
}

#[test]
fn the_times_the_docs_quote_are_the_constants() {
    let (_, development) = docs().remove(1);
    for (what, ms) in [("sleep", MAX_SLEEP_MS), ("settle time", DEFAULT_SETTLE_MS)] {
        assert!(
            development.contains(&format!("{ms} ms")),
            "docs/voice/development.md does not quote the {what} of {ms} ms"
        );
    }
}
