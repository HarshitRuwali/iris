//! The real system against stub executables and a temporary data directory: what it runs, with
//! which arguments, and what it makes of the output.

mod common;

use common::{stub, PHONE_IP, PHONE_MAC};
use iris_core::probe::Rng;
use iris_core::scratch::Scratch;
use iris_presence::config::Config;
use iris_presence::net::Signal;
use iris_presence::state;
use iris_presence::system::{RealSystem, System};
use iris_presence::tick::tick;
use std::cell::Cell;
use std::rc::Rc;
use std::time::Duration;

const LAN_PONG: &str = "pong from my-phone (100.64.0.6) via 192.168.0.14:41641 in 8ms\n";
const DERP_PONG: &str = "pong from my-phone (100.64.0.6) via DERP(nyc) in 918ms\n";
const MOBILE_PONG: &str = "pong from my-phone (100.64.0.6) via [2001:db8::1]:41641 in 189ms\n";
const RUNNING: &str = r#"{"BackendState":"Running","Self":{"Online":true}}"#;
const TABLE: &str = "\
192.168.0.9 dev wlan1 lladdr 02:00:5e:00:53:19  used 81466/10049/9989probes 4 STALE
192.168.0.11 dev wlan1  used 14737/15069/14733probes 6 FAILED
192.168.0.1 dev wlan1 lladdr 02:00:5e:00:53:11  ref 1 used 219/0/219probes 1 REACHABLE
fe80::5eff:fe00:5301 dev wlan1 lladdr 02:00:5e:00:53:11 router  ref 1 used 1/0/1probes 4 REACHABLE
";

/// A line of the neighbour table for the phone's Wi-Fi address.
fn phone_line(ip: &str, used: &str, state: &str) -> String {
    format!("{ip} dev wlan1 lladdr {PHONE_MAC}  used {used}probes 1 {state} \n")
}

struct Rig {
    dir: Scratch,
    log: String,
    sleeps: Rc<Cell<u32>>,
}

impl Rig {
    fn new() -> Rig {
        let dir = Scratch::new("presence-real").unwrap();
        let log = dir.join("calls.log").to_string_lossy().into_owned();
        Rig {
            dir,
            log,
            sleeps: Rc::new(Cell::new(0)),
        }
    }

    fn lines(&self, file: &str) -> Vec<String> {
        std::fs::read_to_string(self.dir.join(file))
            .map(|t| t.lines().map(str::to_owned).collect())
            .unwrap_or_default()
    }

    fn pings(&self) -> Vec<String> {
        self.lines("ping.log")
    }

    fn config(&self, extra: &[(&str, &str)]) -> Config {
        let record = format!("echo \"$@\" >> {}\n", self.log);
        let matrix = format!("{record}cat >> {0}; echo >> {0}\n", self.log);
        let data = self.dir.join("data").display().to_string();
        let paused = self.dir.join("cfg/corpus-paused").display().to_string();
        let tools = [
            ("lamp", "IRIS_PRESENCE_LAMP_BIN", record.as_str()),
            ("matrix", "IRIS_MATRIX_SEND", matrix.as_str()),
            ("journalctl-empty", "IRIS_PRESENCE_JOURNALCTL", "exit 0\n"),
            // never the real tailscale, ip or ping in a test
            ("tailscale-silent", "IRIS_PRESENCE_TAILSCALE", "exit 0\n"),
            ("ip-silent", "IRIS_PRESENCE_IP", "exit 1\n"),
            ("ping-silent", "IRIS_PRESENCE_PING", "exit 1\n"),
        ];
        let paths: Vec<String> = tools
            .iter()
            .map(|(name, _, body)| stub(&self.dir, name, body))
            .collect();
        let mut base = vec![
            ("IRIS_DATA_DIR", data.as_str()),
            ("IRIS_PRESENCE_PHONE", "my-phone"),
            ("CORPUS_PAUSE_FILE", paused.as_str()),
        ];
        base.extend(
            tools
                .iter()
                .zip(&paths)
                .map(|((_, key, _), path)| (*key, path.as_str())),
        );
        let env = common::settings(&base, extra);
        Config::from_env(&env, self.dir.path()).unwrap()
    }

    fn system_with(&self, cfg: Config) -> RealSystem {
        let mut system = RealSystem::new(cfg);
        let sleeps = Rc::clone(&self.sleeps);
        system.pause = Box::new(move |_: Duration| sleeps.set(sleeps.get() + 1));
        system
    }

    /// A system whose `tailscale` answers a ping with `ping` and a status with `status`.
    fn tailscale(&self, ping: &str, status: &str) -> RealSystem {
        let ts = stub(
            &self.dir,
            "tailscale",
            &format!(
                "case \"$1\" in ping) cat <<'X'\n{ping}X\n;; status) echo '{status}';; esac\n"
            ),
        );
        self.system_with(self.config(&[("IRIS_PRESENCE_TAILSCALE", &ts)]))
    }

    fn system(&self, extra: &[(&str, &str)]) -> RealSystem {
        self.system_with(self.config(extra))
    }

    /// A system whose `ip` prints the next frame of the table on each full listing (the last
    /// one repeats) and whose `ping` logs its argument to ping.log.
    fn neighbours(&self, frames: &[&str]) -> RealSystem {
        let route = "default via 192.168.0.1 dev wlan1\n";
        for (n, frame) in frames.iter().enumerate() {
            std::fs::write(self.dir.join(format!("neigh.{n}")), frame).unwrap();
        }
        let last = frames.len() - 1;
        let dir = self.dir.path().display();
        let body = format!(
            "D={dir}\n[ \"$1\" = \"-4\" ] && {{ printf %s '{route}'; exit 0; }}\n\
             if [ -n \"$4\" ]; then n=$(cat $D/cnt 2>/dev/null || echo 0); [ \"$n\" -gt {last} ] && n={last}; grep \"^$4 \" $D/neigh.$n; exit 0; fi\n\
             n=$(cat $D/cnt 2>/dev/null || echo 0); echo $((n+1)) > $D/cnt\n[ \"$n\" -gt {last} ] && n={last}; cat $D/neigh.$n\n"
        );
        let ip = stub(&self.dir, "ip", &body);
        let ping = stub(
            &self.dir,
            "ping",
            &format!("echo \"$@\" >> {dir}/ping.log\nexit 1\n"),
        );
        self.system(&[("IRIS_PRESENCE_IP", &ip), ("IRIS_PRESENCE_PING", &ping)])
    }
}

#[test]
fn phone_signals_and_the_lan_address_of_the_pong() {
    let rig = Rig::new();
    let mut lan = rig.tailscale(&format!("{DERP_PONG}{LAN_PONG}"), RUNNING);
    assert_eq!(lan.phone(), Signal::Lan);
    assert_eq!(lan.phone_lan_ip().as_deref(), Some(PHONE_IP));
    let mut off = rig.tailscale(&format!("{DERP_PONG}{MOBILE_PONG}"), RUNNING);
    assert_eq!((off.phone(), off.phone_lan_ip()), (Signal::Off, None));
    assert_eq!(
        rig.tailscale("ping \"my-phone\" timed out\n", RUNNING)
            .phone(),
        Signal::Unseen
    );
}

#[test]
fn unseen_while_this_box_is_offline_is_not_news_and_a_missing_tailscale_is_an_error() {
    let rig = Rig::new();
    let mut stopped = rig.tailscale(
        "ping \"my-phone\" timed out\n",
        r#"{"BackendState":"Stopped"}"#,
    );
    assert_eq!(stopped.phone(), Signal::Error);
    let mut offline = rig.tailscale(
        "ping \"my-phone\" timed out\n",
        r#"{"BackendState":"Running","Self":{"Online":false}}"#,
    );
    assert_eq!(offline.phone(), Signal::Error);
    let absent = rig.dir.join("absent").to_string_lossy().into_owned();
    assert_eq!(
        rig.system(&[("IRIS_PRESENCE_TAILSCALE", &absent)]).phone(),
        Signal::Error
    );
}

#[test]
fn the_neighbour_mac_is_read_for_one_address_and_never_the_gateways() {
    let rig = Rig::new();
    let mut system = rig.neighbours(&[&format!(
        "{TABLE}{}",
        phone_line(PHONE_IP, "5/5/5", "REACHABLE")
    )]);
    assert_eq!(system.neighbour_mac(PHONE_IP).as_deref(), Some(PHONE_MAC));
    assert_eq!(system.neighbour_mac("192.168.0.11"), None); // FAILED: no address
    assert_eq!(system.neighbour_mac("192.168.0.77"), None); // not in the table
                                                            // a proxy-ARP router answers for every address: its MAC would keep him home for good
    let proxied =
        "192.168.0.14 dev wlan1 lladdr 02:00:5e:00:53:11  used 5/5/5probes 1 REACHABLE \n";
    let rig = Rig::new();
    let mut system = rig.neighbours(&[&format!("{TABLE}{proxied}")]);
    assert_eq!(
        (
            system.neighbour_mac(PHONE_IP),
            system.neighbour_mac("192.168.0.1")
        ),
        (None, None)
    );
}

#[test]
fn a_mac_found_at_a_new_address_is_pinged_and_confirmed() {
    let rig = Rig::new();
    let gone = "192.168.0.14 dev wlan1  used 9/9/9probes 3 FAILED \n";
    let mut system = rig.neighbours(&[&format!(
        "{TABLE}{gone}{}",
        phone_line("192.168.0.31", "90/280/90", "STALE")
    )]);
    assert_eq!(
        system.mac_on_lan(PHONE_MAC, Some(PHONE_IP)),
        Some(("192.168.0.31".into(), "STALE".into()))
    );
    assert_eq!(
        rig.pings(),
        ["-c 1 -W 1 192.168.0.14", "-c 1 -W 1 192.168.0.31"]
    ); // the learned and the new
}

#[test]
fn a_failed_or_an_old_stale_entry_is_not_the_phone() {
    let rig = Rig::new();
    let failed = "192.168.0.14 dev wlan1  used 9/9/9probes 3 FAILED \n";
    assert_eq!(
        rig.neighbours(&[&format!("{TABLE}{failed}")])
            .mac_on_lan(PHONE_MAC, Some(PHONE_IP)),
        None
    );
    assert_eq!(rig.pings(), ["-c 1 -W 1 192.168.0.14"]); // once
    let old = Rig::new();
    let stale = phone_line(PHONE_IP, "9/9000/9", "STALE");
    assert_eq!(
        old.neighbours(&[&format!("{TABLE}{stale}")])
            .mac_on_lan(PHONE_MAC, Some(PHONE_IP)),
        None
    );
}

#[test]
fn an_entry_still_probing_is_waited_for_and_one_that_never_ends_is_not_proof() {
    let rig = Rig::new();
    let mid = phone_line(PHONE_IP, "1/9000/1", "DELAY");
    let done = phone_line(PHONE_IP, "1/0/1", "REACHABLE");
    let mut system = rig.neighbours(&[&mid, &mid, &done]);
    assert_eq!(
        system.mac_on_lan(PHONE_MAC, Some(PHONE_IP)),
        Some((PHONE_IP.into(), "REACHABLE".into()))
    );
    assert!(rig.sleeps.get() >= 1);
    let stuck = Rig::new();
    let mut system = stuck.neighbours(&[&phone_line(PHONE_IP, "1/9000/1", "PROBE")]);
    assert_eq!(system.mac_on_lan(PHONE_MAC, Some(PHONE_IP)), None);
    assert_eq!(stuck.sleeps.get(), 10);
}

#[test]
fn the_learned_address_and_the_table_address_are_pinged_once_and_never_an_ipv6_one() {
    let rig = Rig::new();
    let same = phone_line(PHONE_IP, "1/0/1", "REACHABLE");
    rig.neighbours(&[&same])
        .mac_on_lan(PHONE_MAC, Some(PHONE_IP));
    assert_eq!(rig.pings(), ["-c 1 -W 1 192.168.0.14"]);
    let v6 = Rig::new();
    let found = v6
        .neighbours(&[&phone_line("fe80::1", "1/100/1", "STALE")])
        .mac_on_lan(PHONE_MAC, None);
    assert_eq!(found, Some(("fe80::1".into(), "STALE".into()))); // evidence, but never pinged
    assert_eq!(v6.pings(), Vec::<String>::new());
    let none = Rig::new();
    assert_eq!(none.neighbours(&[TABLE]).mac_on_lan(PHONE_MAC, None), None);
    assert_eq!(none.pings(), Vec::<String>::new());
}

#[test]
fn at_most_two_pings_and_never_an_ipv6_one() {
    let rig = Rig::new();
    let many: String = [20, 21, 22]
        .iter()
        .map(|n| phone_line(&format!("192.168.0.{n}"), "1/2000/1", "STALE"))
        .collect::<String>()
        + &phone_line("fe80::1", "1/2000/1", "STALE");
    rig.neighbours(&[&many])
        .mac_on_lan(PHONE_MAC, Some(PHONE_IP));
    assert_eq!(rig.pings().len(), 2);
    assert!(!rig.pings().join(" ").contains(':'));
}

#[test]
fn a_missing_ip_command_is_no_evidence_not_a_crash() {
    let rig = Rig::new();
    let absent = rig.dir.join("absent").to_string_lossy().into_owned();
    let mut system = rig.system(&[("IRIS_PRESENCE_IP", &absent)]);
    assert_eq!(
        (
            system.mac_on_lan(PHONE_MAC, Some(PHONE_IP)),
            system.neighbour_mac(PHONE_IP)
        ),
        (None, None)
    );
}

#[test]
fn a_whole_tick_with_the_real_system() {
    let rig = Rig::new();
    let mut system = rig.neighbours(&[&phone_line("192.168.0.31", "1/0/1", "REACHABLE")]);
    let cfg = rig.config(&[]);
    let mut st = state::State::new();
    st.insert("phone_lan_mac".into(), PHONE_MAC.into());
    st.insert("phone_lan_ip".into(), PHONE_IP.into());
    st.insert("state".into(), "home".into());
    state::write(&cfg, &st).unwrap();
    let done = tick(&cfg, &mut system, false, false).unwrap();
    assert_eq!(done["state"], "home");
    assert_eq!(done["phone_lan_ip"], "192.168.0.31");
    assert!(done["reason"].as_str().unwrap().contains("Wi-Fi address"));
}

/// A journalctl that prints `journal` through the -g pattern it is given, as the real one does
/// (PCRE, matched per line).
fn journal_stub(rig: &Rig, journal: &str) -> String {
    stub(&rig.dir, "journalctl", &format!("while [ $# -gt 0 ]; do [ \"$1\" = -g ] && pat=\"$2\"; shift; done\ngrep -P \"$pat\" <<'X'\n{journal}X\n"))
}

#[test]
fn the_voice_is_the_newest_of_the_corpus_and_the_journal() {
    let rig = Rig::new();
    let journal = "1795756085.773780 box bash[1]: t=268.0 SHADOW name wake kws=yes\n1795756213.887396 box python3[2]: 10:40:13 local pause (54 ms)\nnot a stamp line\n";
    let jc = stub(&rig.dir, "journalctl", &format!("cat <<'X'\n{journal}X\n"));
    let mut system = rig.system(&[("IRIS_PRESENCE_JOURNALCTL", &jc)]);
    assert_eq!(system.last_command(), Some(1_795_756_213.887_396));
    let index = rig.dir.join("data/corpus/index.jsonl");
    std::fs::create_dir_all(index.parent().unwrap()).unwrap();
    std::fs::write(&index, "{\"ms\": 1795722725657}\n").unwrap();
    assert_eq!(system.last_voice(), Some(1_795_756_213.887_396)); // the command is newer
    std::fs::write(&index, "{\"ms\": 1795799999000}\n").unwrap();
    assert_eq!(system.last_voice(), Some(1_795_799_999.0)); // now the voice is newer
    let broken = stub(&rig.dir, "journalctl2", "exit 1\n");
    assert_eq!(
        rig.system(&[("IRIS_PRESENCE_JOURNALCTL", &broken)])
            .last_command(),
        None
    );
}

#[test]
fn the_corpus_index_is_read_from_its_newest_line_and_junk_is_skipped() {
    let rig = Rig::new();
    let mut system = rig.system(&[]);
    assert_eq!(system.last_voice(), None);
    let index = rig.dir.join("data/corpus/index.jsonl");
    std::fs::create_dir_all(index.parent().unwrap()).unwrap();
    std::fs::write(
        &index,
        "{\"ms\": 1000}\n{\"ms\": 1795722725657, \"s\": 4.2}\n{broken\n",
    )
    .unwrap();
    assert_eq!(system.last_voice(), Some(1_795_722_725.657));
    assert!(rig.system(&[]).last_corpus().is_some());
}

#[test]
fn a_request_the_gate_scored_as_his_is_verified() {
    let rig = Rig::new();
    let journal = "1795756085.773780 box python3[2]: 10:40:13 local pause (54 ms)\n\
        1795756090.100000 box python3[2]: voiceprint: wake score -0.04 busy room: dropped, not his voice reason=busy\n\
        1795756095.200000 box python3[2]: voiceprint: follow score 0.31 busy room: his voice reason=after-drop\n\
        1795756099.300000 box python3[2]: voiceprint: wake score -0.10 busy room: dropped, not his voice reason=owner\n";
    let jc = journal_stub(&rig, journal);
    let mut system = rig.system(&[("IRIS_PRESENCE_JOURNALCTL", &jc)]);
    assert_eq!(system.last_verified_voice(), Some(1_795_756_095.2));
    let index = rig.dir.join("data/corpus/index.jsonl");
    std::fs::create_dir_all(index.parent().unwrap()).unwrap();
    std::fs::write(&index, "{\"ms\": 1795799999000}\n").unwrap();
    assert_eq!(system.last_verified_voice(), Some(1_795_799_999.0));
}

#[test]
fn a_gate_score_below_the_voice_mark_is_not_verified() {
    let rig = Rig::new();
    let line = |score: &str| {
        format!("1795756095.200000 box python3[2]: voiceprint: wake score {score} busy room: his voice reason=owner\n")
    };
    for (score, expected) in [("0.29", None), ("0.30", Some(1_795_756_095.2))] {
        let jc = journal_stub(&rig, &line(score));
        let mut system = rig.system(&[("IRIS_PRESENCE_JOURNALCTL", &jc)]);
        assert_eq!(system.last_verified_voice(), expected, "{score}");
    }
    let jc = journal_stub(&rig, &line("0.20"));
    let mut low = rig.system(&[
        ("IRIS_PRESENCE_JOURNALCTL", &jc),
        ("IRIS_PRESENCE_VOICE_MIN", "0.15"),
    ]);
    assert_eq!(low.last_verified_voice(), Some(1_795_756_095.2));
}

#[test]
fn an_unscored_command_is_not_verified() {
    let rig = Rig::new();
    let journal = "1795756085.773780 box python3[2]: 10:40:13 local pause (54 ms)\n1795756088.500000 box python3[2]: 10:40:13 session (23 chars)\n";
    let jc = journal_stub(&rig, journal);
    let mut system = rig.system(&[("IRIS_PRESENCE_JOURNALCTL", &jc)]);
    assert_eq!(system.last_verified_voice(), None);
    assert_eq!(system.last_voice(), Some(1_795_756_088.5));
}

#[test]
fn a_name_wake_the_relay_dropped_is_not_his_voice_a_session_it_accepted_is() {
    let dropped = "1795756085.773780 box bash[1]: t=268.0 SHADOW name wake kws=yes\n\
                   1795756090.100000 box python3[2]: voiceprint: wake score -0.04 busy room: dropped, not his voice reason=busy\n";
    let rig = Rig::new();
    assert_eq!(
        rig.system(&[("IRIS_PRESENCE_JOURNALCTL", &journal_stub(&rig, dropped))])
            .last_command(),
        None
    );
    let accepted = "1795756085.773780 box bash[1]: t=268.0 SHADOW name wake kws=yes\n1795756088.500000 box python3[2]: 10:40:13 session (23 chars)\n";
    let rig = Rig::new();
    assert_eq!(
        rig.system(&[("IRIS_PRESENCE_JOURNALCTL", &journal_stub(&rig, accepted))])
            .last_command(),
        Some(1_795_756_088.5)
    );
}

#[test]
fn the_journal_query_asks_only_for_the_relay_and_its_accepted_lines() {
    let rig = Rig::new();
    let jc = stub(
        &rig.dir,
        "journalctl",
        &format!("echo \"$@\" > {}\n", rig.log),
    );
    rig.system(&[("IRIS_PRESENCE_JOURNALCTL", &jc)])
        .last_command();
    let argv = rig.lines("calls.log").join(" ");
    assert!(
        argv.starts_with("--user -u iris-voice-relay --since -12h -o short-unix --no-pager -g "),
        "{argv}"
    );
    assert!(!argv.contains("iris-listen") && !argv.contains("SHADOW"));
}

#[test]
fn the_lamp_reports_whether_it_worked() {
    let rig = Rig::new();
    let ok = stub(&rig.dir, "lamp-ok", "exit 0\n");
    let bad = stub(&rig.dir, "lamp-bad", "echo trouble; exit 3\n");
    assert!(rig
        .system(&[("IRIS_PRESENCE_LAMP_BIN", &ok)])
        .lamp(&["preset", "default"]));
    let mut failing = rig.system(&[("IRIS_PRESENCE_LAMP_BIN", &bad)]);
    assert!(!failing.lamp(&["preset", "default"]));
}

#[test]
fn the_lamp_status_is_read_from_the_first_line() {
    let on = "echo 'on, warm, brightness 60 (last command, not read back)'; echo 'lamp link: connected'\n";
    let off = "echo 'off, warm, brightness 60 (last command, not read back)'\n";
    let down = "echo 'on, warm, brightness 60 (last command; the lamp is NOT reachable, so it may not show this)'\n";
    let rows = [
        (on, Some(true)),
        (off, Some(false)),
        (down, None),
        ("exit 1\n", None),
        ("exit 0\n", None),
        ("echo nonsense\n", None),
    ];
    for (n, (body, want)) in rows.into_iter().enumerate() {
        let rig = Rig::new();
        let lamp = stub(&rig.dir, &format!("lamp-status{n}"), body);
        assert_eq!(
            rig.system(&[("IRIS_PRESENCE_LAMP_BIN", &lamp)])
                .lamp_status(),
            want,
            "{body}"
        );
    }
}

#[test]
fn the_lamp_and_matrix_commands_and_the_text_on_stdin() {
    let rig = Rig::new();
    let mut system = rig.system(&[]);
    system.lamp(&["preset", "default"]);
    system.matrix("hello"); // no room file: the home room
    let room = rig.dir.join("data/voice-notes-room");
    std::fs::create_dir_all(rig.dir.join("data")).unwrap();
    std::fs::write(&room, "!abc:example.org\n").unwrap();
    system.matrix("hello again");
    system.matrix("--help me, I am a dash line");
    assert_eq!(
        rig.lines("calls.log"),
        [
            "preset default",
            "-q --timeout 30 --to matrix --text-only -",
            "hello",
            "-q --timeout 30 --to matrix:!abc:example.org --text-only -",
            "hello again",
            "-q --timeout 30 --to matrix:!abc:example.org --text-only -",
            "--help me, I am a dash line",
        ]
    );
}

#[test]
fn announce_goes_through_a_temporary_name_and_never_replaces_another_writers_file() {
    let rig = Rig::new();
    let mut system = rig.system(&[]);
    system.announce("Welcome back.");
    let spool = rig.dir.join("data/voice-spool");
    let files: Vec<String> = std::fs::read_dir(&spool)
        .unwrap()
        .map(|e| e.unwrap().file_name().to_string_lossy().into_owned())
        .collect();
    assert_eq!(files.len(), 1);
    assert!(files[0].ends_with(".json") && !files[0].starts_with('.'));
    assert_eq!(
        std::fs::read_to_string(spool.join(&files[0])).unwrap(),
        "{\"announce\": \"Welcome back.\"}"
    );
}

#[test]
fn the_corpus_pause_file_is_made_and_removed() {
    let rig = Rig::new();
    let mut system = rig.system(&[]);
    assert!(!system.corpus_paused());
    system.set_corpus_pause(true);
    assert!(system.corpus_paused());
    system.set_corpus_pause(false);
    assert!(!system.corpus_paused());
    system.set_corpus_pause(false); // removing it again is not an error
}

// ---- the voice signal for every index and journal --------------------------------------------

const JUNK: [&str; 6] = [
    "not a stamp line",
    "",
    "  9999999999.5 indented stamp",
    "x 9999999999.5 mid-line stamp",
    "12345 no fraction",
    "-- Boot 0a1b --",
];
const MESSAGES: [&str; 4] = [
    "box python3[2]: 10:40:12 session (23 chars)",
    "box python3[2]: 10:40:13 local pause (54 ms)",
    "box python3[2]: said hello",
    "box iris-listen[3]: heard noise",
];

/// One generated case: the journal lines, the journal's exit (`None` for a command that does
/// not exist) and the collector's index lines (`None` for no file).
struct Case {
    journal: Vec<String>,
    code: Option<u32>,
    index: Option<Vec<String>>,
}

fn pick<'a>(rng: &mut Rng, items: &[&'a str]) -> &'a str {
    items[rng.below(items.len())]
}

fn generate(rng: &mut Rng) -> Case {
    let mut stamps: Vec<u64> = (0..rng.below(6))
        .map(|_| 1_790_000_000_000_000 + rng.next_u64() % 10_000_000_000_000_000)
        .collect();
    stamps.sort_unstable();
    let mut journal = Vec::new();
    for micros in stamps {
        journal.push(format!(
            "{}.{:06} {}",
            micros / 1_000_000,
            micros % 1_000_000,
            pick(rng, &MESSAGES)
        ));
        if rng.chance(40) {
            journal.push(pick(rng, &JUNK).to_owned());
        }
    }
    let mut ms: Vec<u64> = (0..rng.below(5))
        .map(|_| 1_000_000_000_000 + rng.next_u64() % 1_000_000_000_000)
        .collect();
    ms.sort_unstable();
    let mut index = Vec::new();
    for value in ms {
        index.push(format!("{{\"ms\": {value}, \"s\": 4.2}}"));
        if rng.chance(20) {
            index.push(pick(rng, &["{broken", "[]", "{\"x\": 1}", ""]).to_owned());
        }
    }
    let code = [Some(0), Some(0), Some(0), Some(1), None][rng.below(5)];
    Case {
        journal,
        code,
        index: (!rng.chance(10)).then_some(index),
    }
}

/// The newest time of every source that hears him, worked out without the program.
fn expected(case: &Case) -> Option<f64> {
    let mut times = Vec::new();
    if case.code == Some(0) {
        for line in &case.journal {
            let stamp = line.split_once(' ').map(|(a, _)| a).unwrap_or("");
            if stamp.split_once('.').is_some_and(|(a, b)| {
                !a.is_empty()
                    && !b.is_empty()
                    && (a.to_owned() + b).bytes().all(|c| c.is_ascii_digit())
            }) {
                times.push(stamp.parse::<f64>().unwrap());
            }
        }
    }
    let newest = case.index.iter().flatten().rev().find_map(|line| {
        let ms = line.strip_prefix("{\"ms\": ")?.split_once(',')?.0;
        Some(ms.parse::<f64>().ok()? / 1000.0)
    });
    times.extend(newest);
    times.into_iter().max_by(f64::total_cmp)
}

#[test]
fn the_voice_signal_is_the_newest_of_every_source_for_generated_cases() {
    let mut rng = Rng::new(20_261_204);
    for case_number in 0..300 {
        let case = generate(&mut rng);
        let rig = Rig::new();
        let body = format!(
            "echo \"$@\" > {}\ncat <<'X'\n{}\nX\nexit {}\n",
            rig.log,
            case.journal.join("\n"),
            case.code.unwrap_or(0)
        );
        let jc = if case.code.is_some() {
            stub(&rig.dir, "journalctl", &body)
        } else {
            rig.dir.join("absent").to_string_lossy().into_owned()
        };
        let index = rig.dir.join("index.jsonl");
        if let Some(lines) = &case.index {
            std::fs::write(&index, lines.join("\n") + "\n").unwrap();
        }
        let mut system = rig.system(&[
            ("IRIS_PRESENCE_JOURNALCTL", &jc),
            ("IRIS_PRESENCE_CORPUS_INDEX", &index.to_string_lossy()),
        ]);
        let got = system.last_voice();
        let want = expected(&case);
        let same = match (got, want) {
            (Some(a), Some(b)) => (a - b).abs() < 1e-3,
            (a, b) => a == b,
        };
        assert!(
            same,
            "case {case_number}: got {got:?}, the newest source is {want:?}: {:?} {:?} {:?}",
            case.journal, case.code, case.index
        );
    }
}
