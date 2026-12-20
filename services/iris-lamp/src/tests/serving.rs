//! The daemon against a fake link: the connection queue, the refusal when the lamp is down, the
//! reconnect loop and the socket protocol, byte for byte.

use super::fakes::{lock, quick, wait_for, FakeLink, Lamps, WARM};
use crate::bluez::Link;
use crate::daemon::{client_call, Daemon};
use crate::state;
use crate::tables::Timing;
use iris_core::scratch::{names_in, Scratch};
use std::io::{Read, Write};
use std::os::unix::fs::{FileTypeExt, MetadataExt, PermissionsExt};
use std::os::unix::net::{UnixListener, UnixStream};
use std::path::Path;
use std::sync::atomic::Ordering;
use std::sync::Arc;
use std::time::Duration;

fn argv(line: &str) -> Vec<String> {
    line.split_whitespace().map(String::from).collect()
}

struct Rig {
    dir: Scratch,
    lamps: Arc<Lamps>,
    daemon: Arc<Daemon>,
}

fn rig_with(timing: Timing) -> Rig {
    let dir = Scratch::new("lamp-daemon").unwrap();
    let lamps = Lamps::new();
    let daemon = Arc::new(Daemon::new(lamps.factory(), dir.join("state.json"), timing));
    Rig { dir, lamps, daemon }
}

fn rig() -> Rig {
    rig_with(quick())
}

impl Rig {
    fn say(&self, line: &str) -> (bool, String) {
        self.daemon.handle(&argv(line)).unwrap()
    }

    /// Bring a connected link up in the daemon.
    fn up(&self) -> Arc<FakeLink> {
        let link = FakeLink::connected();
        self.daemon.adopt(Arc::new(link.clone()));
        link
    }

    fn state(&self) -> state::State {
        state::read(&self.dir.join("state.json"))
    }

    fn serve(&self, name: &str) -> (std::path::PathBuf, std::thread::JoinHandle<()>) {
        let sock = self.dir.join(name);
        let (daemon, path) = (self.daemon.clone(), sock.clone());
        let thread = std::thread::spawn(move || {
            let _ = daemon.listen(&path);
        });
        wait_for("the daemon to answer", || {
            client_call(&argv("status"), &sock, Duration::from_secs(1)).is_some()
                || thread.is_finished()
        });
        assert!(!thread.is_finished(), "the daemon stopped before it served");
        (sock, thread)
    }
}

/// A request line sent as it is; the reply line as it came.
fn raw(sock: &Path, payload: &[u8]) -> String {
    let mut conn = UnixStream::connect(sock).unwrap();
    conn.set_read_timeout(Some(Duration::from_secs(3))).unwrap();
    conn.write_all(payload).unwrap();
    conn.shutdown(std::net::Shutdown::Write).unwrap();
    let mut reply = Vec::new();
    let mut byte = [0u8; 1];
    while conn.read(&mut byte).unwrap_or(0) == 1 {
        reply.push(byte[0]);
        if byte[0] == b'\n' {
            break;
        }
    }
    String::from_utf8(reply).unwrap()
}

#[test]
fn the_daemon_writes_when_connected() {
    let r = rig();
    let link = r.up();
    assert_eq!(r.say("preset warm"), (true, "warm".to_string()));
    assert_eq!(link.written(), WARM);
    assert_eq!(
        r.state().preset.as_deref(),
        Some("warm"),
        "the state file was written"
    );
    let (ok, text) = r.say("status");
    assert!(ok && text.contains("lamp link: connected"), "{text}");
    assert!(
        text.contains("not read back") && !text.contains("reachable"),
        "{text}"
    );
    let (ok, text) = r.say("fly");
    assert!(
        !ok && text.contains("unknown command"),
        "a bad command is refused"
    );
    assert_eq!(link.written(), WARM, "a bad command writes nothing");
}

#[test]
fn commands_queue_until_connected_then_go_out_in_order() {
    let r = rig();
    assert!(r.say("preset red").0 && r.say("off").0);
    assert_eq!(r.daemon.queued(), 2, "commands wait while connecting");
    assert!(r.say("status").1.contains("lamp link: connecting"));
    let link = r.up();
    assert_eq!(link.written(), ["0101", "0264", "03ff0000000000", "0100"]);
    assert_eq!(r.daemon.queued(), 0, "the queue is empty");
}

#[test]
fn stale_and_excess_held_commands_are_dropped() {
    let r = rig();
    r.say("preset red");
    r.daemon
        .age_oldest(quick().queue_age + Duration::from_secs(5));
    r.say("preset blue");
    let link = r.up();
    let written = link.written();
    assert_eq!(written.last().unwrap(), "030000ff000000");
    assert!(!written.contains(&"03ff0000000000".to_string()), "stale");
    let r = rig();
    let max = quick().queue_max;
    for n in 0..max + 5 {
        r.say(&format!("brightness {n}"));
    }
    assert_eq!(r.daemon.queued(), max, "the queue holds {max}");
}

#[test]
fn a_lamp_that_is_down_refuses_at_once_and_says_why() {
    let r = rig();
    r.daemon.set_failures(Timing::default().down_after, None);
    let before = r.state();
    assert_eq!(
        r.say("preset red"),
        (false, "The lamp didn't answer".to_string())
    );
    assert_eq!(r.state().preset, before.preset, "state unchanged");
    assert!(!r.dir.join("state.json").exists(), "nothing was written");
    let (ok, text) = r.say("status");
    assert!(ok && text.contains("lamp link: down"), "{text}");
    let first = text.lines().next().unwrap();
    assert!(
        first.contains("NOT reachable") && !first.contains("not read back"),
        "{first}"
    );
    assert!(
        text.contains("not reachable: The lamp didn't answer (2 tries in a row)"),
        "{text}"
    );
    r.daemon.set_failures(2, Some("busctl is not installed"));
    assert!(r
        .say("status")
        .1
        .contains("not reachable: busctl is not installed"));
    let (ok, text) = r.say("list");
    assert!(ok && text.contains("looks:"), "list still works");
}

#[test]
fn a_dropped_link_holds_the_command_for_the_reconnect() {
    let r = rig();
    let link = r.up();
    link.close();
    assert!(r.say("preset pink").0);
    assert_eq!(r.daemon.queued(), 1, "held for the reconnect");
    let fresh = r.up();
    assert_eq!(fresh.written().last().unwrap(), "03ff3c8c000000");
}

#[test]
fn the_default_waits_and_limits_are_the_documented_ones() {
    let t = Timing::default();
    let secs: Vec<u64> = t.backoff.iter().map(Duration::as_secs).collect();
    assert_eq!(secs, [2, 4, 8, 15, 30, 60]);
    assert_eq!(
        (t.down_after, t.queue_max, t.queue_age.as_secs()),
        (2, 16, 90)
    );
    assert_eq!(
        (t.connect.as_secs(), t.call.as_secs(), t.scan.as_secs()),
        (45, 10, 20)
    );
    assert_eq!(
        (
            t.settle.as_secs(),
            t.alive_check.as_secs(),
            t.client.as_secs()
        ),
        (1, 5, 10)
    );
    assert_eq!(
        (
            t.gap.as_millis(),
            t.resolve_poll.as_millis(),
            t.scan_start.as_millis()
        ),
        (50, 250, 500)
    );
}

#[test]
fn the_connection_loop_reconnects_with_backoff_and_a_good_connect_resets_the_count() {
    let r = rig();
    r.lamps.fail.store(true, Ordering::SeqCst);
    let daemon = r.daemon.clone();
    let looped = std::thread::spawn(move || daemon.keep_connected());
    wait_for("seven attempts", || lock(&r.lamps.times).len() >= 7);
    let times = lock(&r.lamps.times).clone();
    let backoff = quick().backoff;
    for (n, pair) in times.windows(2).take(7).enumerate() {
        let waited = pair[1] - pair[0];
        assert!(
            waited >= backoff[n.min(5)],
            "wait {n} was {waited:?}: each step waits its own time, the last repeats"
        );
    }
    assert!(r.daemon.failures() >= 6);
    r.lamps.fail.store(false, Ordering::SeqCst);
    wait_for("a connection", || {
        r.daemon.failures() == 0 && r.lamps.made().last().is_some_and(|l| l.alive())
    });
    r.daemon.shutdown();
    looped.join().unwrap();
    assert!(
        !r.lamps.made().last().unwrap().alive(),
        "the link is closed on the way out"
    );
}

#[test]
fn the_socket_speaks_one_json_line_each_way() {
    let r = rig();
    let link = r.up();
    let (sock, thread) = r.serve("d.sock");
    assert_eq!(
        std::fs::metadata(&sock).unwrap().permissions().mode() & 0o777,
        0o600
    );
    let call = |line: &str| client_call(&argv(line), &sock, Duration::from_secs(3)).unwrap();
    assert_eq!(call("preset cozy"), (true, "cozy".to_string()));
    assert_eq!(link.written(), ["0101", "021e", "03ff5a0f000000"]);
    let (ok, text) = call("party disco");
    assert!(
        ok && text == "disco mode" && link.written().last().unwrap().starts_with("07045f64"),
        "{text}"
    );
    let (ok, text) = call("bogus");
    assert!(
        !ok && text.contains("unknown command"),
        "bad command over the socket"
    );
    let (ok, text) = call("status");
    assert!(
        ok && text.contains("disco") && text.contains("connected"),
        "{text}"
    );
    assert_eq!(
        raw(&sock, b"{\"argv\": [\"preset\", \"warm\"]}\n"),
        "{\"ok\": true, \"text\": \"warm\"}\n"
    );
    assert_eq!(
        raw(&sock, b"{\"argv\":[\"PRESET\",\"Cozy\"]}"),
        "{\"ok\": true, \"text\": \"cozy\"}\n",
        "no newline needed"
    );
    let bad = "{\"ok\": false, \"text\": \"bad request\"}\n";
    for payload in [
        &b"{\"argv\": \"on\"}\n"[..],
        b"not json\n",
        b"{}\n",
        b"[]\n",
        b"{\"argv\": [1]}\n",
        b"\xff\n",
        b"\n",
    ] {
        assert_eq!(
            raw(&sock, payload),
            bad,
            "{}",
            String::from_utf8_lossy(payload)
        );
    }
    let wide = raw(&sock, b"{\"argv\": [\"preset\", \"w\\u00e4rm\"]}\n");
    assert_eq!(wide, "{\"ok\": false, \"text\": \"unknown preset 'w\\u00e4rm'; iris-lamp list shows the names\"}\n");
    let empty = raw(&sock, b"{\"argv\": []}\n");
    assert!(
        empty.starts_with("{\"ok\": false, \"text\": \"iris-lamp: voice and shell control"),
        "{empty}"
    );
    let hidden = r
        .dir
        .names()
        .into_iter()
        .filter(|n| n.starts_with('.'))
        .count();
    assert_eq!(hidden, 0, "no temporary socket name is left");
    let second = Arc::new(Daemon::new(
        r.lamps.factory(),
        r.dir.join("other.json"),
        quick(),
    ));
    let e = second.listen(&sock).unwrap_err();
    assert_eq!(e.text, "another iris-lamp daemon is running");
    r.daemon.stop.set();
    thread.join().unwrap();
    assert!(!sock.exists(), "the socket is removed on stop");
}

/// Leave a socket file at `path` that nobody listens on. A test on another thread that starts a
/// program can hold a copy of the listening descriptor between its fork and exec, so the file is
/// only stale once a connect is refused.
fn stale_socket(path: &Path) {
    drop(UnixListener::bind(path).unwrap());
    wait_for("the dropped socket to refuse", || {
        UnixStream::connect(path).is_err()
    });
}

#[test]
fn a_stale_socket_file_is_replaced() {
    let r = rig();
    let sock = r.dir.join("stale.sock");
    stale_socket(&sock);
    assert!(sock.exists(), "a file nobody listens on");
    let (sock, thread) = r.serve("stale.sock");
    assert!(client_call(&argv("list"), &sock, Duration::from_secs(1)).is_some());
    r.daemon.stop.set();
    thread.join().unwrap();
}

/// One start state of the path, one fault, one name: the path names a socket only once it
/// listens, and a failure leaves the directory as it was.
fn bind_case_on_disk(start: &str, fault: &str, name: &str) {
    let r = rig();
    let home = if fault == "long" {
        r.dir.join("d".repeat(120))
    } else {
        r.dir.path().to_path_buf()
    };
    std::fs::create_dir_all(&home).unwrap();
    let path = home.join(name);
    match start {
        "stale" => stale_socket(&path),
        "file" => std::fs::write(&path, "left behind").unwrap(),
        "dir" => std::fs::create_dir(&path).unwrap(),
        _ => {}
    }
    let inode = |p: &Path| p.symlink_metadata().ok().map(|m| m.ino());
    let (before, names) = (inode(&path), names_in(&home));
    let case = format!("{start}/{fault}/{name}");
    match r.daemon.bind(&path) {
        Ok(listener) => {
            assert_eq!(fault, "ok", "{case}: a fault must fail");
            let meta = std::fs::symlink_metadata(&path).unwrap();
            assert!(
                meta.file_type().is_socket() && meta.permissions().mode() & 0o777 == 0o600,
                "{case}"
            );
            let mut want = names.clone();
            want.push(name.to_string());
            want.sort();
            want.dedup();
            assert_eq!(names_in(&home), want, "{case}: a temporary name is left");
            assert!(
                UnixStream::connect(&path).is_ok(),
                "{case}: the published path accepts"
            );
            drop(listener);
        }
        Err(e) => {
            assert_ne!(fault, "ok", "{case}: no fault must not fail: {}", e.text);
            assert_eq!(names_in(&home), names, "{case}: a failed bind left files");
            assert_eq!(inode(&path), before, "{case}: the path changed");
        }
    }
}

#[test]
fn the_socket_path_names_a_socket_only_once_it_listens_and_failures_leave_nothing() {
    for name in ["lamp.sock", "a b.sock", "-x.sock"] {
        for start in ["none", "stale", "file"] {
            bind_case_on_disk(start, "ok", name);
        }
        for start in ["none", "file"] {
            bind_case_on_disk(start, "long", name);
        }
        bind_case_on_disk("dir", "rename", name);
    }
}
