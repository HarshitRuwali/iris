//! `iris-lamp`: voice and shell control of the desk RGB floor lamp over Bluetooth LE.
//!
//! The lamp is a DoHome "VC-BLELIGHT" controller (the "Raingel" app protocol): service 0xAE30,
//! write characteristic AE01 (handle 0x0006, write WITHOUT response). No framing, no checksum,
//! no answer, one BLE connection at a time. Connecting takes up to about 25 s, so the daemon
//! keeps one connection open and the command hands it a line and returns at once; when no
//! daemon runs, the command connects by itself, writes, waits and disconnects.
//!
//! The transport is the system BlueZ daemon over D-Bus, reached by running `busctl` (systemd);
//! a scan, needed only when BlueZ has forgotten the lamp, is a `bluetoothctl` child (BlueZ).
//! See the README for the commands, the settings and the module map.

pub mod app;
pub mod bluez;
pub mod config;
pub mod daemon;
pub mod error;
pub mod packet;
pub mod plan;
pub mod pyfmt;
pub mod state;
pub mod tables;
pub mod tools;
pub mod usage;

#[cfg(test)]
mod tests;
