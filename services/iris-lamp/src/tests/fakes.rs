//! Fakes for the tests: a `busctl` and a `bluetoothctl` that answer from a setting and log
//! their arguments, and a lamp link that records what is written to it. Nothing here starts a
//! program or opens a Bluetooth connection.

use crate::bluez::Link;
use crate::config::Config;
use crate::daemon::LinkFactory;
use crate::error::LampError;
use crate::packet;
use crate::tables::Timing;
use crate::tools::{Child, Output, Tools};
use iris_core::paths::Env;
use std::io;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex, MutexGuard, PoisonError};
use std::time::Duration;

pub const MAC: &str = "AA:BB:CC:00:00:01";
pub const DEV: &str = "/org/bluez/hci0/dev_AA_BB_CC_00_00_01";
pub const CHAR5: &str = "/org/bluez/hci0/dev_AA_BB_CC_00_00_01/service0004/char0005";
pub const WARM: [&str; 3] = ["0101", "0264", "03ff5a0f000000"];

pub fn lock<T>(m: &Mutex<T>) -> MutexGuard<'_, T> {
    m.lock().unwrap_or_else(PoisonError::into_inner)
}

/// Wait up to five seconds for `cond`; the test fails when it never holds.
pub fn wait_for(what: &str, cond: impl Fn() -> bool) {
    let end = std::time::Instant::now() + Duration::from_secs(5);
    while std::time::Instant::now() < end {
        if cond() {
            return;
        }
        std::thread::sleep(Duration::from_millis(2));
    }
    panic!("timed out waiting for {what}");
}

pub fn words(parts: &[&str]) -> Vec<String> {
    parts.iter().map(ToString::to_string).collect()
}

pub fn hex(packets: &[Vec<u8>]) -> Vec<String> {
    packets
        .iter()
        .map(|p| p.iter().map(|b| format!("{b:02x}")).collect())
        .collect()
}

/// Waits short enough for a test, with the real limits where a test checks them.
pub fn quick() -> Timing {
    let ms = Duration::from_millis;
    Timing {
        connect: Duration::from_secs(5),
        settle: ms(0),
        gap: ms(0),
        scan: Duration::from_secs(1),
        scan_poll: ms(10),
        scan_start: ms(30),
        child_stop: ms(300),
        resolve_poll: ms(5),
        alive_check: Duration::from_secs(60),
        backoff: [ms(5), ms(10), ms(15), ms(20), ms(25), ms(30)],
        hold_poll: ms(5),
        accept_poll: ms(10),
        client: Duration::from_secs(2),
        probe: Duration::from_secs(1),
        ..Timing::default()
    }
}

/// A config for the lamp `MAC`, with state and socket in `dir`.
pub fn config(dir: &std::path::Path) -> Config {
    config_with(dir, &[])
}

/// [`config`] with some settings replaced (an empty value is an unset one).
pub fn config_with(dir: &std::path::Path, extra: &[(&str, &str)]) -> Config {
    let own = |name: &str, path: &str| (name.to_string(), dir.join(path).display().to_string());
    let base = [
        ("IRIS_LAMP_MAC".to_string(), MAC.to_string()),
        own("IRIS_LAMP_STATE", "state.json"),
        own("IRIS_LAMP_SOCKET", "d.sock"),
        ("IRIS_LAMP_BUSCTL".to_string(), "busctl".to_string()),
        (
            "IRIS_LAMP_BLUETOOTHCTL".to_string(),
            "bluetoothctl".to_string(),
        ),
    ];
    let more = extra.iter().map(|(k, v)| (k.to_string(), v.to_string()));
    Config::from_env(&Env::from_pairs(base.into_iter().chain(more), Some(1000)))
}

/// A link to the fake lamp, not yet connected, with the settings `extra` changes.
pub fn bluez(
    tools: &Arc<FakeTools>,
    timing: Timing,
    extra: &[(&str, &str)],
) -> crate::bluez::BlueZ {
    let config = config_with(std::path::Path::new("/nonexistent"), extra);
    crate::bluez::BlueZ::new(&config, tools.clone(), timing).unwrap()
}

/// A link to the fake lamp that is connected.
pub fn connected(tools: &Arc<FakeTools>, timing: Timing) -> crate::bluez::BlueZ {
    let mut link = bluez(tools, timing, &[]);
    link.connect().unwrap();
    link
}

/// A link that records its writes.
#[derive(Default)]
pub struct FakeLink {
    pub writes: Mutex<Vec<String>>,
    up: AtomicBool,
    broken: Arc<AtomicBool>,
}

impl FakeLink {
    /// A link that is already connected.
    pub fn connected() -> Arc<FakeLink> {
        let link = FakeLink::default();
        link.up.store(true, Ordering::SeqCst);
        Arc::new(link)
    }

    pub fn written(&self) -> Vec<String> {
        lock(&self.writes).clone()
    }
}

impl Link for Arc<FakeLink> {
    fn connect(&mut self) -> Result<(), LampError> {
        if self.broken.load(Ordering::SeqCst) {
            return Err(LampError::lamp("The lamp didn't answer"));
        }
        self.up.store(true, Ordering::SeqCst);
        Ok(())
    }

    fn write(&self, data: &[u8]) -> Result<(), LampError> {
        if !self.up.load(Ordering::SeqCst) {
            return Err(LampError::lamp("the lamp connection is gone"));
        }
        lock(&self.writes).push(hex(&[packet::check(data)?])[0].clone());
        Ok(())
    }

    fn alive(&self) -> bool {
        self.up.load(Ordering::SeqCst)
    }

    fn close(&self) {
        self.up.store(false, Ordering::SeqCst);
    }
}

/// The lamps a factory handed out, and whether the next connect fails.
#[derive(Default)]
pub struct Lamps {
    pub made: Mutex<Vec<Arc<FakeLink>>>,
    /// When each link was asked for.
    pub times: Mutex<Vec<std::time::Instant>>,
    pub fail: Arc<AtomicBool>,
}

impl Lamps {
    pub fn new() -> Arc<Lamps> {
        Arc::new(Lamps::default())
    }

    /// A factory whose links connect unless `fail` is set.
    pub fn factory(self: &Arc<Self>) -> LinkFactory {
        let me = self.clone();
        Arc::new(move || {
            let link = Arc::new(FakeLink {
                broken: me.fail.clone(),
                ..FakeLink::default()
            });
            lock(&me.made).push(link.clone());
            lock(&me.times).push(std::time::Instant::now());
            Ok(Box::new(link))
        })
    }

    pub fn made(&self) -> Vec<Arc<FakeLink>> {
        lock(&self.made).clone()
    }
}

/// What the fake `busctl` and `bluetoothctl` do.
#[derive(Clone)]
pub struct Cfg {
    pub device: bool,
    pub scan_finds: bool,
    pub bearer: bool,
    pub resolved: bool,
    pub connected: bool,
    pub tree: Vec<String>,
    pub down: bool,
    pub connect_error: Option<String>,
    pub connect_hang: bool,
    pub write_fails: bool,
    pub le_fails: bool,
    pub scan_fails: bool,
}

impl Default for Cfg {
    fn default() -> Cfg {
        let service = format!("{DEV}/service0004");
        Cfg {
            device: true,
            scan_finds: true,
            bearer: true,
            resolved: true,
            connected: true,
            tree: [
                "/",
                "/org/bluez",
                "/org/bluez/hci0/dev_11_22_33_44_55_66/service0004/char0005",
                DEV,
                &service,
                CHAR5,
                &format!("{service}/char0007"),
            ]
            .map(String::from)
            .to_vec(),
            down: false,
            connect_error: None,
            connect_hang: false,
            write_fails: false,
            le_fails: false,
            scan_fails: false,
        }
    }
}

/// The two programs, faked. Every call is logged: `busctl`'s arguments as they are, and a scan
/// as `["bluetoothctl", ...]`.
#[derive(Default)]
pub struct FakeTools {
    cfg: Mutex<Cfg>,
    log: Mutex<Vec<Vec<String>>>,
    scanning: Arc<AtomicBool>,
}

fn answer(code: i32, stdout: &str, stderr: &str) -> Result<Output, LampError> {
    Ok(Output {
        code,
        stdout: format!("{stdout}\n"),
        stderr: if stderr.is_empty() {
            String::new()
        } else {
            format!("{stderr}\n")
        },
    })
}

fn fail(text: &str) -> Result<Output, LampError> {
    answer(1, "", text)
}

fn flag(on: bool) -> Result<Output, LampError> {
    answer(0, if on { "b true" } else { "b false" }, "")
}

impl FakeTools {
    pub fn new() -> Arc<FakeTools> {
        Arc::new(FakeTools::default())
    }

    pub fn set(&self, change: impl FnOnce(&mut Cfg)) {
        change(&mut lock(&self.cfg));
    }

    pub fn calls(&self) -> Vec<Vec<String>> {
        lock(&self.log).clone()
    }

    pub fn busctl_calls(&self) -> Vec<Vec<String>> {
        self.calls()
            .into_iter()
            .filter(|c| c[0] != "bluetoothctl")
            .collect()
    }

    /// Forget what was logged so far.
    pub fn mark(&self) {
        lock(&self.log).clear();
    }

    pub fn scanning(&self) -> bool {
        self.scanning.load(Ordering::SeqCst)
    }

    /// Whether a logged call holds all the words, in order.
    pub fn has_call(&self, words: &[&str]) -> bool {
        self.calls().iter().any(|call| {
            let mut it = call.iter();
            words.iter().all(|w| it.any(|a| a == w))
        })
    }

    fn call(cfg: &Cfg, args: &[&str]) -> Result<Output, LampError> {
        let (iface, method) = (args[3], args[4]);
        let missing = format!(
            "Method \"{method}\" with signature \"\" on interface \"{iface}\" doesn't exist"
        );
        let error = cfg.connect_error.as_deref().filter(|_| method == "Connect");
        if iface == "org.bluez.Bearer.LE1" && !cfg.bearer {
            fail(&missing)
        } else if let Some(text) = error {
            fail(text)
        } else if method == "Connect" && cfg.connect_hang {
            Err(LampError::timeout("busctl did not finish within 1.5 s"))
        } else if method == "WriteValue" && cfg.write_fails {
            fail("Call failed: Not connected")
        } else {
            answer(0, "", "")
        }
    }
}

impl Tools for FakeTools {
    fn run(
        &self,
        _program: &str,
        args: &[String],
        _timeout: Duration,
    ) -> Result<Output, LampError> {
        lock(&self.log).push(args.to_vec());
        let cfg = lock(&self.cfg).clone();
        if cfg.down {
            return fail("Failed to connect to bus: No such file or directory");
        }
        let plain: Vec<&str> = args[1..]
            .iter()
            .map(String::as_str)
            .filter(|a| !a.starts_with("--timeout"))
            .collect();
        match plain[0] {
            "tree" => answer(0, &cfg.tree.join("\n"), ""),
            "get-property" => match plain[4] {
                "Address" if cfg.device || (self.scanning() && cfg.scan_finds) => {
                    answer(0, &format!("s \"{MAC}\""), "")
                }
                "Address" => fail("Failed to get property Address: Unknown object"),
                "ServicesResolved" => flag(cfg.resolved),
                _ => flag(cfg.connected),
            },
            _ => Self::call(&cfg, &plain),
        }
    }

    fn spawn(&self, program: &str, args: &[String]) -> Result<Box<dyn Child>, LampError> {
        lock(&self.log).push([vec!["bluetoothctl".to_string()], args.to_vec()].concat());
        let cfg = lock(&self.cfg).clone();
        let exits = cfg.scan_fails || (args.ends_with(&words(&["scan", "le"])) && cfg.le_fails);
        if !exits {
            self.scanning.store(true, Ordering::SeqCst);
        }
        Ok(Box::new(FakeScan {
            program: program.to_string(),
            scanning: self.scanning.clone(),
            exited: exits.then_some(1),
        }))
    }
}

/// A scan that runs until it is stopped (or has exited at once).
pub struct FakeScan {
    pub program: String,
    pub scanning: Arc<AtomicBool>,
    pub exited: Option<i32>,
}

impl Child for FakeScan {
    fn program(&self) -> &str {
        &self.program
    }

    fn poll(&mut self) -> Option<i32> {
        self.exited
    }

    fn wait(&mut self, timeout: Duration) -> Option<i32> {
        if self.exited.is_none() {
            std::thread::sleep(timeout);
        }
        self.exited
    }

    fn terminate(&mut self) -> io::Result<()> {
        self.scanning.store(false, Ordering::SeqCst);
        self.exited = Some(0);
        Ok(())
    }

    fn kill(&mut self) -> io::Result<()> {
        self.terminate()
    }
}
