//! The Rust judge against `iris_judge.py`, both run against one fake model on 127.0.0.1 in
//! temporary directories: see `parity_driver.py`.

use std::path::Path;
use std::process::Command;

#[test]
fn the_rust_judge_does_what_the_python_judge_does() {
    let driver = Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("tests")
        .join("parity_driver.py");
    let ran = Command::new("python3")
        .arg("-I")
        .arg(&driver)
        .arg(env!("CARGO_BIN_EXE_iris-judge"))
        .output();
    let out = match ran {
        Ok(out) => out,
        Err(e) => {
            println!("skipped: python3 cannot be started ({e})");
            return;
        }
    };
    let said = String::from_utf8_lossy(&out.stdout);
    let complaint = String::from_utf8_lossy(&out.stderr);
    println!("{said}");
    assert!(out.status.success(), "{said}\n{complaint}");
}
