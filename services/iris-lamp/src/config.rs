//! The settings from the environment.
//!
//! `IRIS_LAMP_MAC` (required, no default: the lamp's Bluetooth address, for example
//! `AA:BB:CC:00:00:01`, address type public; a command that has to reach the lamp stops with
//! "IRIS_LAMP_MAC is not set" and exit status 2 before any Bluetooth tool starts),
//! `IRIS_LAMP_HANDLE` (the value handle, default `0x0006`), `IRIS_LAMP_ADAPTER` (default
//! `hci0`), `IRIS_LAMP_SOCKET` (default `$XDG_RUNTIME_DIR/iris-lamp.sock`), `IRIS_LAMP_STATE`
//! (default `~/.local/share/iris/lamp-state.json`), `IRIS_LAMP_BUSCTL` and
//! `IRIS_LAMP_BLUETOOTHCTL` (the two programs, default `busctl` and `bluetoothctl`). An empty
//! value counts as unset.

use crate::error::LampError;
use iris_core::paths::{expand_home, runtime_dir, Env};
use iris_core::text::trim;
use std::path::{Path, PathBuf};

pub const HANDLE: &str = "0x0006";
pub const ADAPTER: &str = "hci0";

/// Every setting, read once. A path that cannot be named (no `HOME`) is an error only when a
/// command needs it, so `iris-lamp help` works anywhere.
#[derive(Debug, Clone)]
pub struct Config {
    pub mac: Option<String>,
    pub handle: String,
    pub adapter: String,
    pub busctl: String,
    pub bluetoothctl: String,
    socket: Result<PathBuf, String>,
    state: Result<PathBuf, String>,
}

impl Config {
    pub fn from_env(env: &Env) -> Config {
        let text = |name: &str, default: &str| {
            env.get(name)
                .map_or(default.to_string(), |v| v.to_string_lossy().into_owned())
        };
        let socket = match env.get("IRIS_LAMP_SOCKET") {
            Some(path) => Ok(PathBuf::from(path)),
            None => runtime_dir(env)
                .map(|dir| dir.join("iris-lamp.sock"))
                .map_err(|e| e.to_string()),
        };
        let state = expand_home(
            env.get("IRIS_LAMP_STATE")
                .unwrap_or("~/.local/share/iris/lamp-state.json".as_ref()),
            env,
        )
        .map_err(|e| e.to_string());
        Config {
            mac: env
                .get("IRIS_LAMP_MAC")
                .map(|v| trim(&v.to_string_lossy()).to_string())
                .filter(|mac| !mac.is_empty()),
            handle: text("IRIS_LAMP_HANDLE", HANDLE),
            adapter: text("IRIS_LAMP_ADAPTER", ADAPTER),
            busctl: text("IRIS_LAMP_BUSCTL", "busctl"),
            bluetoothctl: text("IRIS_LAMP_BLUETOOTHCTL", "bluetoothctl"),
            socket,
            state,
        }
    }

    /// The lamp's address; an error when it is unset or empty.
    pub fn mac(&self) -> Result<&str, LampError> {
        self.mac.as_deref().ok_or_else(|| {
            LampError::usage("IRIS_LAMP_MAC is not set (the lamp's Bluetooth address)")
        })
    }

    /// The daemon's socket.
    pub fn socket(&self) -> Result<&Path, LampError> {
        self.socket
            .as_deref()
            .map_err(|e| LampError::lamp(e.clone()))
    }

    /// The state file.
    pub fn state(&self) -> Result<&Path, LampError> {
        self.state
            .as_deref()
            .map_err(|e| LampError::lamp(e.clone()))
    }
}
