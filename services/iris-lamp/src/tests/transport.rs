//! The BlueZ transport against a fake `busctl` and `bluetoothctl`: the exact arguments of every
//! call, the scan, the failures and their messages. No Bluetooth, no program is started except
//! in the last tests, which run harmless programs (`sh`, `sleep`) and ones that do not exist.

use super::fakes::{bluez, config_with, connected, quick, wait_for, words, FakeTools, CHAR5, DEV};
use crate::bluez::{BlueZ, Link};
use crate::error::LampError;
use crate::packet;
use crate::tables::Timing;
use crate::tools::{stop_child, Child, SystemTools, Tools};
use std::io;
use std::sync::Arc;
use std::time::{Duration, Instant};

fn refused(link: &mut BlueZ) -> LampError {
    link.connect().unwrap_err()
}

fn busctl(args: &[&str]) -> Vec<String> {
    [vec!["--system"], args.to_vec()]
        .concat()
        .iter()
        .map(ToString::to_string)
        .collect()
}

#[test]
fn a_write_is_a_write_without_response_with_the_exact_arguments() {
    let tools = FakeTools::new();
    let link = connected(&tools, quick());
    tools.mark();
    link.write(&[0x03, 255, 90, 15, 0, 0, 0]).unwrap();
    link.write(&[0x02, 100]).unwrap();
    let call = |rest: &[&str]| {
        let head = [
            "call",
            "org.bluez",
            CHAR5,
            "org.bluez.GattCharacteristic1",
            "WriteValue",
            "aya{sv}",
        ];
        busctl(&[&head[..], rest, &["1", "type", "s", "command"]].concat())
    };
    let want = [
        call(&["7", "3", "255", "90", "15", "0", "0", "0"]),
        call(&["2", "2", "100"]),
    ];
    assert_eq!(tools.calls(), want);
    tools.mark();
    let e = link.write(&[0xf0, 0]).unwrap_err();
    assert!(
        e.text.contains("refusing") && tools.calls().is_empty(),
        "a dangerous opcode never reaches busctl"
    );
    link.close();
}

#[test]
fn connect_uses_the_le_bearer_and_waits_for_the_services() {
    let tools = FakeTools::new();
    let timing = Timing {
        connect: Duration::from_secs(5),
        ..quick()
    };
    let link = connected(&tools, timing);
    let calls = tools.calls();
    assert_eq!(calls[0][..3], ["--system", "get-property", "org.bluez"]);
    let connects: Vec<_> = calls
        .iter()
        .filter(|c| c.contains(&"Connect".to_string()))
        .collect();
    let want = busctl(&[
        "--timeout=5",
        "call",
        "org.bluez",
        DEV,
        "org.bluez.Bearer.LE1",
        "Connect",
    ]);
    assert_eq!(connects, [&want]);
    assert!(
        tools.has_call(&["get-property", "ServicesResolved"]),
        "waited for the services"
    );
    assert!(
        !tools.has_call(&["bluetoothctl"]),
        "no scan: the device was known"
    );
    assert!(link.alive());
    tools.set(|c| c.resolved = false);
    tools.mark();
    let mut slow = bluez(
        &tools,
        Timing {
            connect: Duration::from_millis(200),
            ..quick()
        },
        &[],
    );
    let e = refused(&mut slow);
    assert!(
        e.text.contains("services were not read within 0.2 s") && e.code == 1,
        "{e}"
    );
    assert!(
        tools.has_call(&["Disconnect"]),
        "a half-open link is closed"
    );
}

#[test]
fn a_link_bluez_already_holds_is_used() {
    let tools = FakeTools::new();
    tools.set(|c| c.connect_error = Some("Call failed: Already Connected".into()));
    let link = connected(&tools, quick());
    assert!(link.alive());
    link.write(&packet::power(true)).unwrap();
    assert!(tools.has_call(&["WriteValue"]));
    tools.mark();
    link.close();
    assert!(tools.has_call(&["Disconnect"]), "and disconnected on close");
    tools.set(|c| c.connect_error = Some("Call failed: Software caused abort".into()));
    let e = refused(&mut bluez(&tools, quick(), &[]));
    assert!(e.text.contains("connecting to the lamp failed"), "{e}");
}

#[test]
fn connect_falls_back_to_device1_when_bearer_is_missing() {
    let tools = FakeTools::new();
    tools.set(|c| c.bearer = false);
    let link = connected(&tools, quick());
    assert!(
        tools.has_call(&["org.bluez.Bearer.LE1", "Connect"]),
        "bearer tried first"
    );
    assert!(tools.has_call(&["--timeout=5", "call", DEV, "org.bluez.Device1", "Connect"]));
    assert!(link.alive(), "connected over Device1");
    tools.mark();
    link.close();
    let want = busctl(&[
        "--timeout=10",
        "call",
        "org.bluez",
        DEV,
        "org.bluez.Device1",
        "Disconnect",
    ]);
    assert_eq!(
        tools.calls(),
        [want],
        "the bearer is not asked again: Disconnect goes to Device1 at once"
    );
}

#[test]
fn a_scan_runs_only_when_bluez_has_forgotten_the_lamp() {
    let timing = Timing {
        scan: Duration::from_secs(20),
        ..quick()
    };
    let tools = FakeTools::new();
    connected(&tools, timing).close();
    assert!(!tools.has_call(&["bluetoothctl"]), "device known: no scan");

    let tools = FakeTools::new();
    tools.set(|c| c.device = false);
    let link = connected(&tools, timing);
    assert!(tools
        .calls()
        .contains(&words(&["bluetoothctl", "--timeout", "20", "scan", "le"])));
    assert!(!tools.has_call(&["scan", "on"]));
    assert!(
        tools.has_call(&["Connect"]),
        "connected after the scan found it"
    );
    wait_for("the scan child to be stopped", || !tools.scanning());
    link.close();

    let tools = FakeTools::new();
    tools.set(|c| {
        c.device = false;
        c.le_fails = true;
    });
    connected(&tools, timing).close();
    assert!(tools
        .calls()
        .contains(&words(&["bluetoothctl", "--timeout", "20", "scan", "on"])));
    wait_for("the scan child to be stopped", || !tools.scanning());
}

#[test]
fn the_characteristic_comes_from_the_value_handle() {
    let tools = FakeTools::new();
    let suffix =
        |handle: &str| bluez(&tools, quick(), &[("IRIS_LAMP_HANDLE", handle)]).char_suffix();
    assert_eq!(suffix("0x0006").unwrap(), "/char0005");
    assert_eq!(suffix("0x0008").unwrap(), "/char0007");
    assert_eq!(suffix("0x00ff").unwrap(), "/char00fe");
    assert_eq!(
        suffix("6").unwrap(),
        "/char0005",
        "int(text, 16) takes no prefix too"
    );
    assert_eq!(suffix(" 0X6 ").unwrap(), "/char0005");
    let mut link = bluez(&tools, quick(), &[("IRIS_LAMP_HANDLE", "0x0008")]);
    link.connect().unwrap();
    assert!(link.write(&packet::power(true)).is_ok());
    assert!(tools
        .calls()
        .last()
        .unwrap()
        .contains(&format!("{DEV}/service0004/char0007")));
    let e = refused(&mut bluez(
        &tools,
        quick(),
        &[("IRIS_LAMP_HANDLE", "0x0040")],
    ));
    assert!(
        e.text.contains("0x0040") && e.text.contains("char003f"),
        "{e}"
    );
    for bad in ["zz", "0x0000", "0x10000", "-1", "0x"] {
        assert!(suffix(bad).is_err(), "{bad}");
    }
}

#[test]
fn the_adapter_and_address_make_the_object_path() {
    let tools = FakeTools::new();
    let path = |extra: &[(&str, &str)]| bluez(&tools, quick(), extra).device_path();
    assert_eq!(path(&[]).unwrap(), DEV);
    assert_eq!(
        path(&[("IRIS_LAMP_ADAPTER", "hci1")]).unwrap(),
        DEV.replace("hci0", "hci1")
    );
    assert!(path(&[("IRIS_LAMP_MAC", "aa:bb:cc:00:00:02")])
        .unwrap()
        .ends_with("dev_AA_BB_CC_00_00_02"));
    for bad in [
        "x; rm -rf /",
        "AA:BB",
        "AA:BB:CC:00:00:0g",
        "AA:BB:CC:00:00:001",
    ] {
        assert!(path(&[("IRIS_LAMP_MAC", bad)]).is_err(), "{bad}");
    }
    assert!(path(&[("IRIS_LAMP_ADAPTER", "hci0/../x")]).is_err());
    let e = path(&[("IRIS_LAMP_MAC", "x'y")]).unwrap_err();
    assert_eq!(e.text, "IRIS_LAMP_MAC \"x'y\" is not a Bluetooth address");
    let plain = config_with(std::path::Path::new("/x"), &[]);
    assert_eq!(
        (
            plain.busctl.as_str(),
            plain.bluetoothctl.as_str(),
            plain.adapter.as_str()
        ),
        ("busctl", "bluetoothctl", "hci0")
    );
}

#[test]
fn alive_asks_bluez_at_most_once_per_interval() {
    let tools = FakeTools::new();
    let interval = Duration::from_millis(150);
    let link = connected(
        &tools,
        Timing {
            alive_check: interval,
            ..quick()
        },
    );
    tools.mark();
    assert!((0..50).all(|_| link.alive()), "alive while connected");
    assert!(
        tools.calls().is_empty(),
        "no busctl call inside the interval"
    );
    std::thread::sleep(interval + Duration::from_millis(20));
    assert!(link.alive(), "still connected");
    assert!((0..50).all(|_| link.alive()));
    let asked = tools
        .calls()
        .iter()
        .filter(|c| c.contains(&"Connected".to_string()))
        .count();
    assert_eq!(asked, 1, "one check per interval: {:?}", tools.calls());
    tools.set(|c| c.connected = false);
    assert!(link.alive(), "the answer is remembered between checks");
    std::thread::sleep(interval + Duration::from_millis(20));
    assert!(!link.alive(), "a dropped link is noticed");
    tools.mark();
    assert!(
        !link.alive() && tools.calls().is_empty(),
        "and not asked about again"
    );
}

#[test]
fn a_failed_write_marks_the_link_lost_at_once() {
    let tools = FakeTools::new();
    let link = connected(&tools, quick());
    assert!(link.alive());
    tools.set(|c| c.write_fails = true);
    let e = link.write(&[0x02, 100]).unwrap_err();
    assert!(e.text.contains("connection is gone") && e.code == 1, "{e}");
    assert!(
        !link.alive(),
        "the link is lost without waiting for the next check"
    );
    tools.mark();
    assert!(link.write(&[0x02, 100]).is_err());
    assert!(tools.calls().is_empty(), "a lost link makes no more calls");
}

/// A fake `busctl` with the real `bluetoothctl` spawner, which finds no such program.
struct MissingScanner(Arc<FakeTools>);

impl Tools for MissingScanner {
    fn run(&self, p: &str, a: &[String], t: Duration) -> Result<crate::tools::Output, LampError> {
        self.0.run(p, a, t)
    }

    fn spawn(&self, p: &str, a: &[String]) -> Result<Box<dyn Child>, LampError> {
        SystemTools.spawn(p, a)
    }
}

/// The message of a connect that fails, which must hold each of `wants`.
fn failed(link: &mut BlueZ, wants: &[&str]) -> String {
    let e = refused(link);
    assert!(
        wants.iter().all(|w| e.text.contains(w)),
        "{e} should hold {wants:?}"
    );
    e.text
}

/// Failures before the link is made: a program missing, the service gone, no lamp in a scan.
fn failures_before_connecting() -> Vec<String> {
    let absent = "/nonexistent-iris-lamp/absent";
    let at = std::path::Path::new("/x");
    let tools = FakeTools::new();
    let missing_busctl = config_with(at, &[("IRIS_LAMP_BUSCTL", absent)]);
    let mut link = BlueZ::new(&missing_busctl, Arc::new(SystemTools), quick()).unwrap();
    let mut messages = vec![failed(&mut link, &["absent is not installed", "busctl"])];

    tools.set(|c| c.device = false);
    let missing_ctl = config_with(at, &[("IRIS_LAMP_BLUETOOTHCTL", absent)]);
    let scanner = Arc::new(MissingScanner(tools.clone()));
    let mut link = BlueZ::new(&missing_ctl, scanner, quick()).unwrap();
    messages.push(failed(
        &mut link,
        &["absent is not installed", "ships with BlueZ"],
    ));

    tools.set(|c| {
        c.device = true;
        c.down = true;
    });
    let mut link = bluez(&tools, quick(), &[]);
    messages.push(failed(&mut link, &["Bluetooth service is not answering"]));

    tools.set(|c| {
        c.down = false;
        c.device = false;
        c.scan_finds = false;
    });
    let short = Timing {
        scan: Duration::from_millis(150),
        scan_poll: Duration::from_millis(20),
        ..quick()
    };
    let wants = ["not found in a Bluetooth scan", "switched off", "phone app"];
    messages.push(failed(&mut bluez(&tools, short, &[]), &wants));
    wait_for("the scan child to be stopped", || !tools.scanning());

    tools.set(|c| c.scan_fails = true);
    messages.push(failed(
        &mut bluez(&tools, quick(), &[]),
        &["could not start a scan"],
    ));
    messages
}

/// Failures of the connect itself, each with its own wording; the last one also checks that a
/// failed connect disconnects.
fn failures_while_connecting() -> Vec<String> {
    let tools = FakeTools::new();
    let one_s = Timing {
        connect: Duration::from_secs(1),
        ..quick()
    };
    tools.set(|c| c.connect_hang = true);
    let hang = failed(
        &mut bluez(&tools, one_s, &[]),
        &["did not accept the connection within 1 s"],
    );
    tools.set(|c| {
        c.connect_hang = false;
        c.connect_error = Some("Call failed: Method call timed out".into());
    });
    let slow = failed(
        &mut bluez(&tools, quick(), &[]),
        &["did not accept the connection"],
    );
    tools.set(|c| c.connect_error = Some("Call failed: Operation already in progress".into()));
    let busy = failed(
        &mut bluez(&tools, quick(), &[]),
        &["connecting to the lamp failed: Call failed: Operation"],
    );
    tools.set(|c| {
        c.connect_error = None;
        c.tree = words(&["/", DEV, &format!("{DEV}/service0004/char0007")]);
    });
    let no_char = failed(
        &mut bluez(&tools, quick(), &[]),
        &["handle 0x0006", "char0005"],
    );
    assert!(
        tools.has_call(&["Disconnect"]),
        "a failed connect still disconnects"
    );
    vec![hang, slow, busy, no_char]
}

#[test]
fn each_failure_has_its_own_message() {
    let messages = [failures_before_connecting(), failures_while_connecting()].concat();
    let mut distinct = messages.clone();
    distinct.sort();
    distinct.dedup();
    assert_eq!(
        distinct.len(),
        messages.len(),
        "each failure reads differently: {messages:?}"
    );
    assert_eq!(messages.len(), 9);
    assert!(
        !messages.iter().any(|m| m.contains("didn't answer")),
        "the old catch-all is gone"
    );
}

#[test]
fn close_disconnects_and_never_fails() {
    let tools = FakeTools::new();
    bluez(&tools, quick(), &[]).close();
    assert!(
        tools.calls().is_empty(),
        "a link that never connected makes no call"
    );
    let link = connected(&tools, quick());
    tools.mark();
    link.close();
    assert!(tools.has_call(&["call", DEV, "org.bluez.Bearer.LE1", "Disconnect"]));
    assert!(!link.alive(), "closed");
    tools.mark();
    link.close();
    assert!(tools.calls().is_empty(), "a second close does nothing");
    assert!(link.write(&[0x02, 100]).is_err());
    let link = connected(&tools, quick());
    tools.set(|c| c.down = true);
    link.close();
    assert!(
        !link.alive(),
        "the Bluetooth service is gone: still returns"
    );
}

#[test]
fn the_address_is_required_before_any_program_runs() {
    let tools = FakeTools::new();
    for value in ["", "  "] {
        let config = config_with(std::path::Path::new("/x"), &[("IRIS_LAMP_MAC", value)]);
        let e = BlueZ::new(&config, tools.clone(), quick()).err().unwrap();
        assert!(
            e.text.starts_with("IRIS_LAMP_MAC is not set") && e.code == 2,
            "{e}"
        );
    }
    assert!(tools.calls().is_empty());
}

// ---- the real programs: harmless ones, and ones that do not exist -------------------------

fn sh(script: &str) -> Vec<String> {
    words(&["-c", script])
}

#[test]
fn a_real_program_is_run_without_a_shell_and_its_output_is_captured() {
    let out = SystemTools
        .run(
            "sh",
            &sh("echo out; echo err >&2; exit 3"),
            Duration::from_secs(5),
        )
        .unwrap();
    assert_eq!(
        (out.code, out.stdout.as_str(), out.stderr.as_str()),
        (3, "out\n", "err\n")
    );
    let big = SystemTools
        .run(
            "sh",
            &sh("head -c 300000 /dev/zero | tr '\\0' x"),
            Duration::from_secs(5),
        )
        .unwrap();
    assert_eq!(
        big.stdout.len(),
        300_000,
        "a program that fills the pipe does not block"
    );
}

#[test]
fn a_program_that_does_not_finish_is_stopped_and_named() {
    let start = Instant::now();
    let e = SystemTools
        .run("sleep", &words(&["30"]), Duration::from_millis(100))
        .unwrap_err();
    assert!(e.is_timeout() && e.code == 1, "{e}");
    assert_eq!(e.text, "sleep did not finish within 0.1 s");
    assert!(start.elapsed() < Duration::from_secs(5));
}

#[test]
fn a_child_left_holding_the_pipes_does_not_outlast_the_limit() {
    let start = Instant::now();
    let e = SystemTools
        .run(
            "sh",
            &sh("sleep 5 & echo started"),
            Duration::from_millis(300),
        )
        .unwrap_err();
    assert!(e.is_timeout() && e.code == 1, "{e}");
    assert_eq!(e.text, "sh did not finish within 0.3 s");
    assert!(
        start.elapsed() < Duration::from_secs(3),
        "{:?}",
        start.elapsed()
    );
}

#[test]
fn a_program_that_cannot_start_is_named_with_the_reason() {
    let e = SystemTools
        .run("/nonexistent-iris-lamp/busctl", &[], Duration::from_secs(1))
        .unwrap_err();
    assert_eq!(e.text, "/nonexistent-iris-lamp/busctl is not installed, and iris-lamp needs it to reach the lamp (busctl ships with systemd, bluetoothctl with BlueZ)");
    let e = SystemTools
        .spawn("/nonexistent-iris-lamp/bluetoothctl", &[])
        .err()
        .unwrap();
    assert_eq!(e.text, "/nonexistent-iris-lamp/bluetoothctl is not installed, and iris-lamp needs it to find the lamp (it ships with BlueZ)");
    let e = SystemTools
        .run("/tmp", &[], Duration::from_secs(1))
        .unwrap_err();
    assert_eq!(e.text, "/tmp could not run (Permission denied)");
    assert_eq!(e.code, 1);
}

#[test]
fn a_real_child_is_stopped_and_reaped() {
    let mut child = SystemTools.spawn("sleep", &words(&["30"])).unwrap();
    assert_eq!(child.poll(), None);
    assert_eq!(child.wait(Duration::from_millis(20)), None);
    stop_child(child.as_mut(), Duration::from_secs(3));
    assert!(child.poll().is_some(), "reaped");
}

// ---- stop_child on every way a child ignores or dies on a signal ----------------------------

#[derive(Clone, Copy, Debug)]
enum Outcome {
    Dies,
    Ignored,
    Gone,
    Denied,
}

/// A child whose reaction to each signal is set.
struct Scripted {
    script: [Outcome; 2],
    sent: Vec<&'static str>,
    waits: Vec<Duration>,
    alive: bool,
}

impl Scripted {
    fn signal(&mut self, name: &'static str, at: usize) -> io::Result<()> {
        self.sent.push(name);
        match self.script[at] {
            Outcome::Gone | Outcome::Dies => self.alive = false,
            Outcome::Denied => return Err(io::ErrorKind::PermissionDenied.into()),
            Outcome::Ignored => {}
        }
        Ok(())
    }
}

impl Child for Scripted {
    fn program(&self) -> &str {
        "bluetoothctl"
    }

    fn poll(&mut self) -> Option<i32> {
        (!self.alive).then_some(0)
    }

    fn wait(&mut self, timeout: Duration) -> Option<i32> {
        self.waits.push(timeout);
        self.poll()
    }

    fn terminate(&mut self) -> io::Result<()> {
        self.signal("terminate", 0)
    }

    fn kill(&mut self) -> io::Result<()> {
        self.signal("kill", 1)
    }
}

#[test]
fn stop_child_escalates_term_kill_waits_after_each_and_never_hangs() {
    use Outcome::*;
    let patience = Duration::from_millis(7);
    for term in [Dies, Ignored, Gone, Denied] {
        for kill in [Dies, Ignored, Gone, Denied] {
            let mut child = Scripted {
                script: [term, kill],
                sent: vec![],
                waits: vec![],
                alive: true,
            };
            stop_child(&mut child, patience);
            let case = format!("{term:?}/{kill:?}: {:?}", child.sent);
            assert!(
                child.waits.iter().all(|w| *w == patience),
                "an unbounded wait: {case}"
            );
            match term {
                Dies | Gone => assert!(
                    child.sent == ["terminate"] && child.waits.len() == 1 && !child.alive,
                    "{case}"
                ),
                Denied => assert!(
                    child.sent == ["terminate"] && child.waits.is_empty(),
                    "kept going after denial: {case}"
                ),
                Ignored => {
                    assert_eq!(
                        child.sent[..2],
                        ["terminate", "kill"],
                        "kill follows an ignored terminate: {case}"
                    );
                    if matches!(kill, Dies | Gone) {
                        assert!(
                            child.waits.len() == 2 && !child.alive,
                            "no wait after kill: {case}"
                        );
                    }
                }
            }
        }
    }
}
