//! The last commanded state (the lamp cannot report), kept in a JSON file so the next command
//! knows what "on" and "brighter" mean. The file is `IRIS_LAMP_STATE` (default
//! `~/.local/share/iris/lamp-state.json`), written atomically with mode 0600, and its layout is
//! the one the Python program wrote: the keys in this order, two-space indent, one list item
//! to a line.

use crate::error::log;
use crate::pyfmt::{json_string, os_error_name};
use crate::tables::{find_look, DEFAULT};
use iris_core::atomic;
use iris_pyjson::truthy;
use serde_json::Value;
use std::io;
use std::path::Path;

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct State {
    pub power: bool,
    /// The running firmware mode (a party mode or "music"), none for a static look.
    pub mode: Option<String>,
    pub brightness: i64,
    pub color: [i64; 3],
    /// The look the colour came from, none for a raw colour.
    pub preset: Option<String>,
    pub updated: Option<String>,
}

impl State {
    /// The state of a lamp that was never commanded: off, on the default look.
    pub fn fresh() -> State {
        let (name, level, color) = find_look(DEFAULT).copied().unwrap_or(("warm", 100, [0; 3]));
        State {
            power: false,
            mode: None,
            brightness: level,
            color,
            preset: Some(name.to_string()),
            updated: None,
        }
    }

    /// The mode that is running; an empty one counts as none.
    pub fn running(&self) -> Option<&str> {
        self.mode.as_deref().filter(|m| !m.is_empty())
    }

    /// The look, an empty one counting as none.
    pub fn look(&self) -> Option<&str> {
        self.preset.as_deref().filter(|p| !p.is_empty())
    }

    /// Replace each field the saved object holds, ignoring a value of the wrong type.
    fn merge(&mut self, saved: &serde_json::Map<String, Value>) {
        if let Some(v) = saved.get("power") {
            self.power = truthy(v);
        }
        if let Some(v) = saved.get("mode") {
            self.mode = v.as_str().map(str::to_string);
        }
        if let Some(n) = saved.get("brightness").and_then(number) {
            self.brightness = n;
        }
        if let Some(rgb) = saved.get("color").and_then(rgb) {
            self.color = rgb;
        }
        if let Some(v) = saved.get("preset") {
            self.preset = v.as_str().map(str::to_string);
        }
        if let Some(v) = saved.get("updated") {
            self.updated = v.as_str().map(str::to_string);
        }
    }

    /// The file's text.
    fn to_json(&self) -> String {
        let text = |value: &Option<String>| value.as_deref().map_or("null".into(), json_string);
        let [r, g, b] = self.color;
        format!(
            "{{\n  \"power\": {},\n  \"mode\": {},\n  \"brightness\": {},\n  \"color\": [\n    {r},\n    {g},\n    {b}\n  ],\n  \"preset\": {},\n  \"updated\": {}\n}}\n",
            self.power,
            text(&self.mode),
            self.brightness,
            text(&self.preset),
            text(&self.updated),
        )
    }

    /// The colour as Python prints a list: `[255, 90, 15]`.
    pub fn color_text(&self) -> String {
        let [r, g, b] = self.color;
        format!("[{r}, {g}, {b}]")
    }
}

/// A JSON number as the integer Python's `int()` would make of it.
fn number(value: &Value) -> Option<i64> {
    value
        .as_i64()
        .or_else(|| value.as_f64().map(|f| f.trunc() as i64))
}

fn rgb(value: &Value) -> Option<[i64; 3]> {
    match value.as_array()?.as_slice() {
        [r, g, b] => Some([number(r)?, number(g)?, number(b)?]),
        _ => None,
    }
}

/// The last commanded state; the default one when the file is missing or unreadable.
pub fn read(path: &Path) -> State {
    let mut state = State::fresh();
    let read = std::fs::read(path).map_err(|e| (os_error_name(&e), e.kind()));
    let bytes = match read {
        Ok(bytes) => bytes,
        Err((_, io::ErrorKind::NotFound)) => return state,
        Err((name, _)) => {
            log(&format!(
                "state not read ({name}), starting from the default"
            ));
            return state;
        }
    };
    let parsed = String::from_utf8(bytes)
        .map_err(|_| "UnicodeDecodeError")
        .and_then(|text| serde_json::from_str::<Value>(&text).map_err(|_| "JSONDecodeError"));
    match parsed {
        Ok(Value::Object(saved)) => state.merge(&saved),
        Ok(_) => {}
        Err(name) => log(&format!(
            "state not read ({name}), starting from the default"
        )),
    }
    state
}

/// Write the state atomically, readable by this user only, stamped with the time.
pub fn write(state: &State, path: &Path) -> io::Result<()> {
    if let Some(parent) = path.parent() {
        std::fs::create_dir_all(parent)?;
    }
    let stamped = State {
        updated: Some(now_stamp()),
        ..state.clone()
    };
    atomic::write_private(path, stamped.to_json().as_bytes())
}

/// The local time as `2026-12-10T09:30:00+0530`, which is `time.strftime` with
/// `%Y-%m-%dT%H:%M:%S%z`.
fn now_stamp() -> String {
    let mut buf = [0u8; 64];
    // SAFETY: `tm` is zeroed and filled by localtime_r, and strftime writes at most
    // `buf.len()` bytes and returns how many.
    let len = unsafe {
        let now = libc::time(std::ptr::null_mut());
        let mut tm: libc::tm = std::mem::zeroed();
        libc::localtime_r(&now, &mut tm);
        libc::strftime(
            buf.as_mut_ptr().cast(),
            buf.len(),
            c"%Y-%m-%dT%H:%M:%S%z".as_ptr(),
            &tm,
        )
    };
    String::from_utf8_lossy(&buf[..len]).into_owned()
}
