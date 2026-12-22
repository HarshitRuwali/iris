//! The Rust program against the Python one: `parity.py` runs both on the same fixtures.

#[test]
fn the_rust_program_does_what_the_python_one_does() {
    iris_core::parity::run(
        env!("CARGO_MANIFEST_DIR"),
        env!("CARGO_BIN_EXE_iris-memory"),
    );
}
