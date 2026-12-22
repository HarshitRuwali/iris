//! For the tests of a Rust program that replaces a Python one: the parity harness (`parity.py`) of
//! the crate runs both on the same fixtures and compares what they print and write.

use std::path::Path;
use std::process::Command;

/// Run the harness of the crate at `manifest_dir` against `binary`; panics with what it said
/// when the two differ. Skipped when there is no `python3`.
///
/// # Panics
///
/// When the harness fails.
pub fn run(manifest_dir: &str, binary: &str) {
    let harness = Path::new(manifest_dir).join("tests").join("parity.py");
    let ran = Command::new("python3")
        .arg("-B")
        .arg(harness)
        .arg(binary)
        .output();
    let output = match ran {
        Ok(output) => output,
        Err(e) => {
            println!("skipped: python3 cannot be started ({e})");
            return;
        }
    };
    let said = String::from_utf8_lossy(&output.stdout);
    let complaint = String::from_utf8_lossy(&output.stderr);
    assert!(output.status.success(), "{said}{complaint}");
}
