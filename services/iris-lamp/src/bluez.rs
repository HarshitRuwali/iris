//! One link to the lamp through the system BlueZ daemon. Every step is a `busctl` call (ships
//! with systemd), and a scan is a `bluetoothctl` child (ships with BlueZ). No D-Bus library.
//!
//! [`BlueZ::connect`] finds the device (scanning when BlueZ has forgotten it), connects, waits
//! for the services and finds the write characteristic; `write` is a write without response;
//! `alive` asks BlueZ whether the link is still up, at most every `alive_check`; `close`
//! disconnects.

use crate::config::Config;
use crate::error::{log, LampError};
use crate::packet;
use crate::pyfmt::{repr, secs};
use crate::tables::Timing;
use crate::tools::{stop_child, Child, Output, Tools};
use iris_core::text::{lines, trim};
use std::sync::{Arc, Mutex, MutexGuard, PoisonError};
use std::time::Instant;

const BLUEZ: &str = "org.bluez";
const DEVICE_IFACE: &str = "org.bluez.Device1";
const BEARER_IFACE: &str = "org.bluez.Bearer.LE1";
const CHAR_IFACE: &str = "org.bluez.GattCharacteristic1";

/// What busctl prints when a method or interface is missing (an older BlueZ has no
/// org.bluez.Bearer.LE1).
const NO_METHOD: [&str; 7] = [
    "doesn't exist",
    "unknown interface",
    "unknown method",
    "unknowninterface",
    "unknownmethod",
    "no such interface",
    "no such method",
];
/// BlueZ's answer to Connect when it already holds the link (an earlier run, or another
/// program on this machine, connected and never disconnected): the link is usable.
const ALREADY_UP: [&str; 2] = ["alreadyconnected", "already connected"];
/// What busctl prints when the Bluetooth service is not there.
const SERVICE_DOWN: [&str; 9] = [
    "not provided by any",
    "serviceunknown",
    "namehasnoowner",
    "failed to connect to bus",
    "failed to connect to the bus",
    "failed to connect to system bus",
    "failed to connect to the system bus",
    "connection refused",
    "not activatable",
];
/// What busctl prints when a call timed out.
const TIMED_OUT: [&str; 4] = ["timed out", "timeout", "noreply", "did not receive a reply"];

/// Whether `text` holds one of the (lower case) `needles`, ignoring case.
fn mentions(text: &str, needles: &[&str]) -> bool {
    let text = text.to_lowercase();
    needles.iter().any(|needle| text.contains(needle))
}

/// The first non-empty line of a program's output, for an error message.
pub fn first_line(text: &str) -> String {
    lines(text)
        .into_iter()
        .map(trim)
        .find(|line| !line.is_empty())
        .unwrap_or("no output")
        .to_string()
}

/// The error for a busctl call that exited non-zero: the Bluetooth service not answering, a
/// timeout, or the line busctl printed.
fn tool_failure(done: &Output, what: &str) -> LampError {
    if mentions(&done.stderr, &SERVICE_DOWN) {
        LampError::lamp(
            "The Bluetooth service is not answering \
             (check `systemctl status bluetooth` and the Bluetooth adapter)",
        )
    } else if mentions(&done.stderr, &TIMED_OUT) {
        LampError::timeout(format!("{what} timed out: {}", first_line(&done.stderr)))
    } else {
        LampError::lamp(format!("{what} failed: {}", first_line(&done.stderr)))
    }
}

/// A link to the lamp: what the daemon and the one-shot command hold.
pub trait Link: Send + Sync {
    /// Find, connect and resolve; the error says why it did not work.
    fn connect(&mut self) -> Result<(), LampError>;
    /// A write without response of one checked packet.
    fn write(&self, packet: &[u8]) -> Result<(), LampError>;
    /// Whether the link is still up.
    fn alive(&self) -> bool;
    /// Disconnect when connected. Never fails: a link that is gone is closed.
    fn close(&self);
}

/// What changes while the link lives.
struct Live {
    /// False once BlueZ shows it has no org.bluez.Bearer.LE1.
    bearer: bool,
    /// A Connect succeeded and no Disconnect has followed.
    linked: bool,
    up: bool,
    checked: Option<Instant>,
    lost: bool,
}

pub struct BlueZ {
    mac: String,
    handle: String,
    adapter: String,
    busctl: String,
    bluetoothctl: String,
    tools: Arc<dyn Tools>,
    timing: Timing,
    device: String,
    char_path: String,
    live: Mutex<Live>,
}

fn strings(parts: &[&str]) -> Vec<String> {
    parts.iter().map(ToString::to_string).collect()
}

impl BlueZ {
    /// A link for the lamp `config` names; the error says the address is not set.
    pub fn new(config: &Config, tools: Arc<dyn Tools>, timing: Timing) -> Result<BlueZ, LampError> {
        Ok(BlueZ {
            mac: config.mac()?.to_string(),
            handle: config.handle.clone(),
            adapter: config.adapter.clone(),
            busctl: config.busctl.clone(),
            bluetoothctl: config.bluetoothctl.clone(),
            tools,
            timing,
            device: String::new(),
            char_path: String::new(),
            live: Mutex::new(Live {
                bearer: true,
                linked: false,
                up: false,
                checked: None,
                lost: false,
            }),
        })
    }

    fn live(&self) -> MutexGuard<'_, Live> {
        self.live.lock().unwrap_or_else(PoisonError::into_inner)
    }

    fn run_busctl(
        &self,
        args: Vec<String>,
        timeout: std::time::Duration,
    ) -> Result<Output, LampError> {
        let all = [strings(&["--system"]), args].concat();
        self.tools.run(&self.busctl, &all, timeout)
    }

    /// The D-Bus object path BlueZ gives the lamp: `/org/bluez/hci0/dev_AA_BB_...`.
    pub fn device_path(&self) -> Result<String, LampError> {
        if !is_mac(&self.mac) {
            return Err(LampError::lamp(format!(
                "IRIS_LAMP_MAC {} is not a Bluetooth address",
                repr(&self.mac)
            )));
        }
        let word = |c: char| c.is_ascii_alphanumeric() || c == '_';
        if self.adapter.is_empty() || !self.adapter.chars().all(word) {
            return Err(LampError::lamp(format!(
                "IRIS_LAMP_ADAPTER {} is not an adapter",
                repr(&self.adapter)
            )));
        }
        let mac = self.mac.to_uppercase().replace(':', "_");
        Ok(format!("/org/bluez/{}/dev_{mac}", self.adapter))
    }

    /// The object name of the write characteristic: BlueZ names it after the handle of its
    /// declaration, which is one below the value handle the setting holds.
    pub fn char_suffix(&self) -> Result<String, LampError> {
        match parse_hex(&self.handle) {
            Some(value) if (1..=0xFFFF).contains(&value) => Ok(format!("/char{:04x}", value - 1)),
            _ => Err(LampError::lamp(format!(
                "IRIS_LAMP_HANDLE {} is not a handle",
                repr(&self.handle)
            ))),
        }
    }

    /// The result of reading a Device1 property.
    fn get_property(&self, name: &str) -> Result<Output, LampError> {
        let args = strings(&["get-property", BLUEZ, &self.device, DEVICE_IFACE, name]);
        self.run_busctl(args, self.timing.call)
    }

    /// Whether BlueZ has the device object; an error when BlueZ does not answer.
    fn device_known(&self) -> Result<bool, LampError> {
        let done = self.get_property("Address")?;
        if done.code == 0 {
            return Ok(true);
        }
        if mentions(&done.stderr, &SERVICE_DOWN) {
            return Err(tool_failure(&done, "reading the lamp"));
        }
        Ok(false)
    }

    /// A `bluetoothctl` child that scans; it ends by itself after the scan time.
    fn spawn_scan(&self, mode: &str) -> Result<Box<dyn Child>, LampError> {
        let args = strings(&["--timeout", &secs(self.timing.scan), "scan", mode]);
        self.tools.spawn(&self.bluetoothctl, &args)
    }

    /// The scan child: `scan le`, or `scan on` when that exits with an error at once.
    fn start_scan(&self) -> Result<Box<dyn Child>, LampError> {
        for mode in ["le", "on"] {
            let mut child = self.spawn_scan(mode)?;
            match child.wait(self.timing.scan_start) {
                None | Some(0) => return Ok(child),
                Some(_) => {}
            }
        }
        Err(LampError::lamp(format!(
            "{} could not start a scan (is the Bluetooth adapter on?)",
            self.bluetoothctl
        )))
    }

    /// Scan until BlueZ knows the lamp. A scan lives as long as the client that started it, so
    /// the child is kept running while the device object is polled.
    fn scan(&self) -> Result<(), LampError> {
        log("the lamp is not known to Bluetooth, scanning for it");
        let mut child = self.start_scan()?;
        let found = self.poll_for_device(child.as_mut());
        stop_child(child.as_mut(), self.timing.child_stop);
        if found? {
            return Ok(());
        }
        Err(LampError::lamp(
            "The lamp was not found in a Bluetooth scan: it may be switched off at the \
             wall or connected to a phone app (it takes one connection at a time)",
        ))
    }

    fn poll_for_device(&self, child: &mut dyn Child) -> Result<bool, LampError> {
        let deadline = Instant::now() + self.timing.scan;
        loop {
            if self.device_known()? {
                return Ok(true);
            }
            if child.poll().is_some() || Instant::now() >= deadline {
                return Ok(false);
            }
            std::thread::sleep(self.timing.scan_poll);
        }
    }

    /// Connect or Disconnect over org.bluez.Bearer.LE1 (the lamp also advertises a classic
    /// service, which makes Device1.Connect fail), or over Device1 when this BlueZ has no
    /// bearer interface.
    fn call_link(&self, method: &str, timeout: std::time::Duration) -> Result<Output, LampError> {
        let timeout_arg = format!("--timeout={}", secs(timeout));
        let wait = timeout + self.timing.call;
        let call = |iface: &str| {
            let args = strings(&[&timeout_arg, "call", BLUEZ, &self.device, iface, method]);
            self.run_busctl(args, wait)
        };
        if self.live().bearer {
            let done = call(BEARER_IFACE)?;
            if done.code == 0 || !mentions(&done.stderr, &NO_METHOD) {
                return Ok(done);
            }
            self.live().bearer = false;
        }
        call(DEVICE_IFACE)
    }

    /// Wait until BlueZ has read the lamp's services.
    fn wait_resolved(&self) -> Result<(), LampError> {
        let deadline = Instant::now() + self.timing.connect;
        while Instant::now() < deadline {
            let done = self.get_property("ServicesResolved")?;
            if done.code != 0 {
                return Err(tool_failure(&done, "reading the lamp's services"));
            }
            if trim(&done.stdout) == "b true" {
                return Ok(());
            }
            std::thread::sleep(self.timing.resolve_poll);
        }
        Err(LampError::timeout(format!(
            "The lamp connected but its services were not read within {} s",
            secs(self.timing.connect)
        )))
    }

    /// The object path of the write characteristic, from BlueZ's object tree.
    fn find_char(&self) -> Result<String, LampError> {
        let suffix = self.char_suffix()?;
        let args = strings(&["tree", "--list", BLUEZ]);
        let done = self.run_busctl(args, self.timing.call)?;
        if done.code != 0 {
            return Err(tool_failure(&done, "listing the Bluetooth objects"));
        }
        let under = format!("{}/", self.device);
        let found = lines(&done.stdout)
            .into_iter()
            .map(trim)
            .find(|path| path.starts_with(&under) && path.ends_with(&suffix));
        found.map(str::to_string).ok_or_else(|| {
            LampError::lamp(format!(
                "The lamp has no characteristic for handle {} (looked for {} under {}); \
                 check IRIS_LAMP_HANDLE",
                self.handle,
                &suffix[1..],
                self.device
            ))
        })
    }

    fn open_link(&mut self) -> Result<(), LampError> {
        if !self.device_known()? {
            self.scan()?;
        }
        let refused = || {
            LampError::lamp(format!(
                "The lamp did not accept the connection within {} s",
                secs(self.timing.connect)
            ))
        };
        let done = match self.call_link("Connect", self.timing.connect) {
            Err(e) if e.is_timeout() => return Err(refused()),
            other => other?,
        };
        if done.code != 0 && !mentions(&done.stderr, &ALREADY_UP) {
            let err = tool_failure(&done, "connecting to the lamp");
            return Err(if err.is_timeout() { refused() } else { err });
        }
        self.live().linked = true;
        self.wait_resolved()?;
        self.char_path = self.find_char()?;
        Ok(())
    }
}

/// Six pairs of hex digits separated by colons.
fn is_mac(text: &str) -> bool {
    let parts: Vec<&str> = text.split(':').collect();
    parts.len() == 6
        && parts
            .iter()
            .all(|p| p.len() == 2 && p.bytes().all(|b| b.is_ascii_hexdigit()))
}

/// Python's `int(text, 16)`: optional sign and `0x`, surrounding space allowed; none when it is
/// not a number. A negative or huge value is returned as 0 or `u64::MAX`.
fn parse_hex(text: &str) -> Option<u64> {
    let text = trim(text);
    let (negative, text) = match text.strip_prefix('-') {
        Some(rest) => (true, rest),
        None => (false, text.strip_prefix('+').unwrap_or(text)),
    };
    let digits = text
        .strip_prefix("0x")
        .or_else(|| text.strip_prefix("0X"))
        .unwrap_or(text);
    if digits.is_empty() || !digits.bytes().all(|b| b.is_ascii_hexdigit()) {
        return None;
    }
    let value = u64::from_str_radix(digits, 16).unwrap_or(u64::MAX);
    Some(if negative { 0 } else { value })
}

impl Link for BlueZ {
    fn connect(&mut self) -> Result<(), LampError> {
        self.device = self.device_path()?;
        if let Err(e) = self.open_link() {
            self.close();
            return Err(e);
        }
        let mut live = self.live();
        live.up = true;
        live.checked = Some(Instant::now());
        Ok(())
    }

    fn write(&self, data: &[u8]) -> Result<(), LampError> {
        let data = packet::check(data)?;
        {
            let live = self.live();
            if live.lost || !live.up {
                return Err(LampError::lamp("the lamp connection is gone"));
            }
        }
        let mut args = strings(&[
            "call",
            BLUEZ,
            &self.char_path,
            CHAR_IFACE,
            "WriteValue",
            "aya{sv}",
        ]);
        args.push(data.len().to_string());
        args.extend(data.iter().map(ToString::to_string));
        args.extend(strings(&["1", "type", "s", "command"]));
        let result = self.run_busctl(args, self.timing.call);
        let failure = match result {
            Err(e) => e,
            Ok(done) if done.code == 0 => return Ok(()),
            Ok(done) => LampError::lamp(format!(
                "the lamp connection is gone ({})",
                first_line(&done.stderr)
            )),
        };
        self.live().lost = true;
        Err(failure)
    }

    fn alive(&self) -> bool {
        {
            let mut live = self.live();
            if !live.up || live.lost {
                return false;
            }
            let now = Instant::now();
            let due = live
                .checked
                .is_none_or(|at| now.duration_since(at) >= self.timing.alive_check);
            if !due {
                return true;
            }
            live.checked = Some(now);
        }
        if !self.still_connected() {
            self.live().lost = true;
        }
        !self.live().lost
    }

    fn close(&self) {
        {
            let mut live = self.live();
            live.lost = true;
            live.up = false;
            if !live.linked {
                return;
            }
            live.linked = false;
        }
        match self.call_link("Disconnect", self.timing.call) {
            Err(e) => log(&format!("disconnect not sent: {e}")),
            Ok(done) if done.code != 0 => {
                log(&format!("disconnect failed: {}", first_line(&done.stderr)));
            }
            Ok(_) => {}
        }
    }
}

impl BlueZ {
    /// Ask BlueZ whether the link is up; any failure to ask counts as down.
    fn still_connected(&self) -> bool {
        match self.get_property("Connected") {
            Err(e) => {
                log(&format!("link check failed: {e}"));
                false
            }
            Ok(done) => done.code == 0 && trim(&done.stdout) == "b true",
        }
    }
}
