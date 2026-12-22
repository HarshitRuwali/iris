//! Where the relay under test and the sandbox's helper program are.

use std::path::PathBuf;

use iris_scenarios::relay::RelayCmd;

/// The relay, as cargo built it for this test.
const RELAY: &str = env!("CARGO_BIN_EXE_iris-relay-live");

/// The command that starts it.
pub fn relay() -> RelayCmd {
    RelayCmd {
        program: RELAY.into(),
        args: vec!["--serve".to_string()],
    }
}

/// The program the sandbox's stand-in commands run (`examples/scenario-shim.rs`).
pub fn shim() -> PathBuf {
    let shim = PathBuf::from(RELAY).with_file_name("examples/scenario-shim");
    assert!(shim.is_file(), "cargo test builds {}", shim.display());
    shim
}
