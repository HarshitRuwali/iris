//! The tests of the crate. They use fakes for `busctl`, `bluetoothctl` and the lamp link
//! (`fakes`), so nothing here opens a Bluetooth connection or touches the real state file,
//! socket or programs; the few real programs run are `sh` and `sleep`, and ones that do not exist.

mod command_line;
mod fakes;
mod plans;
mod serving;
mod state;
mod transport;
