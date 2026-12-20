//! Reading what the network tools print: `tailscale ping` output, the home network's address
//! range, and `ip -s neigh show` lines.

use iris_core::text::{is_space, lines, trim};
use std::net::IpAddr;

/// The phone signal of one tick.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Signal {
    /// The phone answered the ping through a LAN address.
    Lan,
    /// The ping did not show it on the LAN but its Wi-Fi address answered.
    Neigh,
    /// The phone answered, off the LAN.
    Off,
    /// No answer.
    Unseen,
    /// The signal could not be read.
    Error,
}

impl Signal {
    /// The phone is on the home LAN.
    pub fn is_lan(self) -> bool {
        matches!(self, Signal::Lan | Signal::Neigh)
    }
}

/// An IP network such as `192.168.0.0/24`, as `ipaddress.ip_network` reads it (host bits must
/// be zero).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Cidr {
    network: IpAddr,
    prefix: u32,
}

impl Cidr {
    /// Read `text`: an address, then optionally `/prefix` (or `/netmask` for IPv4).
    pub fn parse(text: &str) -> Result<Cidr, String> {
        let (addr, rest) = text.split_once('/').unwrap_or((text, ""));
        let network: IpAddr = addr
            .parse()
            .map_err(|_| format!("{text:?} does not appear to be an IPv4 or IPv6 network"))?;
        let bits = if network.is_ipv4() { 32 } else { 128 };
        let prefix = match (
            text.contains('/'),
            rest.parse::<u32>(),
            rest.parse::<std::net::Ipv4Addr>(),
        ) {
            (false, _, _) => bits,
            (_, Ok(n), _) if n <= bits => n,
            (_, _, Ok(mask))
                if network.is_ipv4()
                    && u32::from(mask).leading_ones() + u32::from(mask).trailing_zeros() == 32 =>
            {
                u32::from(mask).leading_ones()
            }
            _ => return Err(format!("{rest:?} is not a valid netmask for {text:?}")),
        };
        let cidr = Cidr { network, prefix };
        if cidr.masked(network) != network {
            return Err(format!("{text} has host bits set"));
        }
        Ok(cidr)
    }

    fn masked(&self, addr: IpAddr) -> IpAddr {
        match addr {
            IpAddr::V4(a) => {
                let mask = u32::MAX.checked_shl(32 - self.prefix).unwrap_or(0);
                IpAddr::V4((u32::from(a) & mask).into())
            }
            IpAddr::V6(a) => {
                let mask = u128::MAX.checked_shl(128 - self.prefix).unwrap_or(0);
                IpAddr::V6((u128::from(a) & mask).into())
            }
        }
    }

    /// Whether `addr` is in this network (an address of the other IP version never is).
    pub fn contains(&self, addr: IpAddr) -> bool {
        addr.is_ipv4() == self.network.is_ipv4() && self.masked(addr) == self.network
    }
}

/// The token after ` via ` in the first `pong from ... via X in ` of each line, in order: what
/// the regex `pong from .*? via (\S+) in ` finds. A match never spans lines.
pub fn pong_paths(text: &str) -> Vec<&str> {
    let mut found = Vec::new();
    for line in text.split('\n') {
        let mut from = 0;
        while let Some(at) = line[from..].find("pong from ") {
            let body = from + at + "pong from ".len();
            match via_token(line, body) {
                Some((token, end)) => {
                    found.push(token);
                    from = end;
                }
                None => from = body,
            }
        }
    }
    found
}

/// The first ` via TOKEN in ` at or after `body` in `line`: the token and where the match ends.
fn via_token(line: &str, body: usize) -> Option<(&str, usize)> {
    let mut at = body;
    while let Some(rel) = line[at..].find(" via ") {
        let start = at + rel + " via ".len();
        let len: usize = line[start..]
            .chars()
            .take_while(|c| !is_space(*c))
            .map(char::len_utf8)
            .sum();
        if len > 0 && line[start + len..].starts_with(" in ") {
            return Some((&line[start..start + len], start + len + " in ".len()));
        }
        at += rel + 1;
    }
    None
}

/// The address of `192.168.0.9:41641` when it is in `lan`; `None` for `DERP(nyc)`, a mobile
/// address or a bad token.
pub fn path_lan_host(via: &str, lan: &Cidr) -> Option<String> {
    if via.starts_with("DERP") {
        return None;
    }
    let host = match via.strip_prefix('[') {
        Some(rest) => rest.split_once(']')?.0,
        None => via.rsplit_once(':').map_or(via, |(host, _)| host),
    };
    let addr: IpAddr = host.parse().ok()?;
    lan.contains(addr).then(|| host.to_owned())
}

/// The LAN address of the first pong in `tailscale ping` output that came through it.
pub fn pong_lan_ip(text: &str, lan: &Cidr) -> Option<String> {
    pong_paths(text)
        .into_iter()
        .find_map(|via| path_lan_host(via, lan))
}

/// `tailscale ping` output as a signal: `Lan` when any one pong came through a LAN address (the
/// first pong of a run usually goes through DERP while the direct path is found), `Off` for
/// pongs from elsewhere, `Unseen` for a timeout, `Error` for anything else.
pub fn classify_ping(text: &str, lan: &Cidr) -> Signal {
    let paths = pong_paths(text);
    if paths.iter().any(|via| path_lan_host(via, lan).is_some()) {
        return Signal::Lan;
    }
    if !paths.is_empty() {
        return Signal::Off;
    }
    let lower = text.to_lowercase();
    if ["timed out", "no reply", "timeout"]
        .iter()
        .any(|word| lower.contains(word))
    {
        return Signal::Unseen;
    }
    Signal::Error
}

/// One entry of `ip -s neigh show`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Entry {
    pub ip: String,
    /// The link-layer address, lower case; `None` for an entry without one.
    pub mac: Option<String>,
    pub state: String,
    /// Seconds since the last confirmation; `None` without `-s`.
    pub confirmed: Option<u64>,
}

const NEIGH_STATES: [&str; 6] = [
    "REACHABLE",
    "STALE",
    "DELAY",
    "PROBE",
    "INCOMPLETE",
    "FAILED",
];

/// How long ago a neighbour entry may have been confirmed to count as the phone on the LAN.
pub const NEIGH_FRESH_S: u64 = 300;

fn is_word(c: char) -> bool {
    c.is_alphanumeric() || c == '_'
}

/// The byte offsets of `needle` in `line` where a word boundary precedes it (`\bneedle`).
fn after_boundary<'a>(line: &'a str, needle: &'a str) -> impl Iterator<Item = usize> + 'a {
    line.match_indices(needle)
        .map(|(at, _)| at)
        .filter(move |&at| line[..at].chars().next_back().is_none_or(|c| !is_word(c)))
}

/// `\blladdr ([0-9a-fA-F:]{17})\b`
fn find_mac(line: &str) -> Option<String> {
    after_boundary(line, "lladdr ").find_map(|at| {
        let rest = &line[at + "lladdr ".len()..];
        let mac: String = rest.chars().take(17).collect();
        let ok =
            mac.chars().count() == 17 && mac.chars().all(|c| c.is_ascii_hexdigit() || c == ':');
        let next = rest[mac.len()..].chars().next();
        let boundary = mac.chars().next_back().is_some_and(is_word) != next.is_some_and(is_word);
        (ok && boundary).then(|| mac.to_lowercase())
    })
}

/// `\bused (\d+)/(\d+)/(\d+)`: the middle number.
fn find_confirmed(line: &str) -> Option<u64> {
    after_boundary(line, "used ").find_map(|at| {
        let rest = &line[at + "used ".len()..];
        let mut numbers = Vec::new();
        let mut rest = rest;
        for part in 0..3 {
            let digits = rest.chars().take_while(char::is_ascii_digit).count();
            if digits == 0 {
                return None;
            }
            numbers.push(rest[..digits].parse::<u64>().ok());
            rest = &rest[digits..];
            if part < 2 {
                rest = rest.strip_prefix('/')?;
            }
        }
        numbers[1]
    })
}

/// The entries of `ip -s neigh show`; lines that are not neighbour entries are skipped.
pub fn parse_neigh(text: &str) -> Vec<Entry> {
    lines(text)
        .into_iter()
        .filter_map(|line| {
            let words: Vec<&str> = line.split(is_space).filter(|w| !w.is_empty()).collect();
            let state = *words.last()?;
            if words.len() < 3 || words[1] != "dev" || !NEIGH_STATES.contains(&state) {
                return None;
            }
            Some(Entry {
                ip: words[0].to_owned(),
                mac: find_mac(line),
                state: state.to_owned(),
                confirmed: find_confirmed(line),
            })
        })
        .collect()
}

/// The IPv4 addresses to ping so the kernel asks for the phone again: the learned one, then the
/// ones where the table shows its MAC, without repeats (IPv6 entries are not pinged).
pub fn refresh_targets(ip: Option<&str>, found: &[Entry]) -> Vec<String> {
    let mut targets: Vec<String> = Vec::new();
    for addr in ip.into_iter().chain(found.iter().map(|e| e.ip.as_str())) {
        if !addr.is_empty() && !addr.contains(':') && !targets.iter().any(|t| t == addr) {
            targets.push(addr.to_owned());
        }
    }
    targets
}

/// Whether an entry proves the device is there: it was confirmed (REACHABLE), or it is STALE
/// but was confirmed within [`NEIGH_FRESH_S`]. DELAY and PROBE mean a check that has not
/// finished; FAILED and INCOMPLETE mean nobody answered.
pub fn answered(entry: &Entry) -> bool {
    entry.state == "REACHABLE"
        || (entry.state == "STALE" && entry.confirmed.is_some_and(|c| c <= NEIGH_FRESH_S))
}

/// The trimmed first line of a command's output, empty when there is none.
pub fn first_line(out: &str) -> &str {
    lines(trim(out)).first().copied().unwrap_or("")
}

#[cfg(test)]
mod tests {
    use super::*;

    const LAN_PONG: &str = "pong from my-phone (100.64.0.6) via 192.168.0.14:41641 in 8ms\n";
    const DERP_PONG: &str = "pong from my-phone (100.64.0.6) via DERP(nyc) in 918ms\n";
    const MOBILE_PONG: &str = "pong from my-phone (100.64.0.6) via [2001:db8::1]:41641 in 189ms\n";
    const PHONE_MAC: &str = "e2:00:5e:00:53:61";
    const TABLE: &str = "\
192.168.0.9 dev wlan1 lladdr 02:00:5e:00:53:09  used 81466/10049/9989probes 4 STALE
192.168.0.11 dev wlan1  used 14737/15069/14733probes 6 FAILED
192.168.0.1 dev wlan1 lladdr 02:00:5e:00:53:01  ref 1 used 219/0/219probes 1 REACHABLE
fe80::5eff:fe00:5301 dev wlan1 lladdr 02:00:5e:00:53:01 router  ref 1 used 1/0/1probes 4 REACHABLE
";

    fn lan() -> Cidr {
        Cidr::parse("192.168.0.0/24").unwrap()
    }

    fn entry(state: &str, confirmed: Option<u64>) -> Entry {
        Entry {
            ip: "192.168.0.14".into(),
            mac: Some(PHONE_MAC.into()),
            state: state.into(),
            confirmed,
        }
    }

    #[test]
    fn the_ping_classifier_table() {
        let rows = [
            (
                "home: DERP first, then the LAN path",
                format!("{DERP_PONG}{LAN_PONG}"),
                Signal::Lan,
            ),
            ("home: LAN only", LAN_PONG.to_owned(), Signal::Lan),
            ("away: DERP", DERP_PONG.to_owned(), Signal::Off),
            (
                "away: DERP then a mobile IPv6 address",
                format!("{DERP_PONG}{MOBILE_PONG}"),
                Signal::Off,
            ),
            (
                "another network's private address is not the LAN",
                "pong from x (100.1.1.1) via 192.168.1.5:41641 in 4ms\n".to_owned(),
                Signal::Off,
            ),
            (
                "no answer",
                "ping \"my-phone\" timed out\n".to_owned(),
                Signal::Unseen,
            ),
            (
                "lookup failure",
                "error looking up IP of \"my-phone\": no such host\n".to_owned(),
                Signal::Error,
            ),
            ("empty output", String::new(), Signal::Error),
        ];
        for (name, text, want) in rows {
            assert_eq!(classify_ping(&text, &lan()), want, "{name}");
        }
    }

    #[test]
    fn a_pong_is_read_per_line_and_only_when_it_is_whole() {
        assert_eq!(
            pong_paths(&format!("{DERP_PONG}{LAN_PONG}")),
            ["DERP(nyc)", "192.168.0.14:41641"]
        );
        assert_eq!(pong_paths("pong from x via y"), Vec::<&str>::new());
        assert_eq!(pong_paths("pong from a via b\n in c"), Vec::<&str>::new());
        assert_eq!(
            pong_paths("pong from a via b notin pong from c via d in 4ms"),
            ["d"]
        );
    }

    #[test]
    fn pong_lan_ip_takes_the_lan_path_only() {
        let lan = lan();
        assert_eq!(
            pong_lan_ip(&format!("{DERP_PONG}{LAN_PONG}"), &lan).as_deref(),
            Some("192.168.0.14")
        );
        assert_eq!(
            pong_lan_ip(&format!("{DERP_PONG}{MOBILE_PONG}"), &lan),
            None
        );
        assert_eq!(pong_lan_ip("", &lan), None);
    }

    #[test]
    fn a_network_is_read_as_python_reads_it() {
        assert!(Cidr::parse("192.168.0.0/24")
            .unwrap()
            .contains("192.168.0.9".parse().unwrap()));
        assert!(!Cidr::parse("192.168.0.0/24")
            .unwrap()
            .contains("192.168.1.9".parse().unwrap()));
        assert!(Cidr::parse("192.168.0.0/255.255.255.0").is_ok());
        assert!(Cidr::parse("10.1.2.3")
            .unwrap()
            .contains("10.1.2.3".parse().unwrap()));
        assert!(Cidr::parse("fd00::/8")
            .unwrap()
            .contains("fd12::1".parse().unwrap()));
        assert!(!Cidr::parse("fd00::/8")
            .unwrap()
            .contains("10.0.0.1".parse().unwrap()));
        for bad in [
            "192.168.0.1/24",
            "nonsense",
            "10.0.0.0/33",
            "10.0.0.0/255.0.255.0",
        ] {
            assert!(Cidr::parse(bad).is_err(), "{bad}");
        }
    }

    #[test]
    fn real_ip_s_neigh_lines_are_parsed() {
        let got: Vec<_> = parse_neigh(&format!("{TABLE}garbage line\n"))
            .into_iter()
            .map(|e| (e.ip, e.mac, e.state, e.confirmed))
            .collect();
        let row = |ip: &str, mac: Option<&str>, state: &str, c| {
            (
                ip.to_owned(),
                mac.map(str::to_owned),
                state.to_owned(),
                Some(c),
            )
        };
        assert_eq!(
            got,
            [
                row("192.168.0.9", Some("02:00:5e:00:53:09"), "STALE", 10049),
                row("192.168.0.11", None, "FAILED", 15069),
                row("192.168.0.1", Some("02:00:5e:00:53:01"), "REACHABLE", 0),
                row(
                    "fe80::5eff:fe00:5301",
                    Some("02:00:5e:00:53:01"),
                    "REACHABLE",
                    0
                ),
            ]
        );
    }

    #[test]
    fn without_s_there_is_no_confirmation_time() {
        let got = parse_neigh("192.168.0.1 dev wlan1 lladdr 02:00:5e:00:53:01 REACHABLE \n");
        assert_eq!(got[0].confirmed, None);
    }

    #[test]
    fn an_upper_case_mac_is_lower_cased_and_a_short_one_is_no_mac() {
        let got = parse_neigh("192.168.0.2 dev w lladdr AA:BB:CC:DD:EE:FF REACHABLE\n192.168.0.3 dev w lladdr aa:bb:cc REACHABLE\n");
        assert_eq!(got[0].mac.as_deref(), Some("aa:bb:cc:dd:ee:ff"));
        assert_eq!(got[1].mac, None);
    }

    #[test]
    fn answered_by_state_and_age() {
        let rows = [
            ("REACHABLE", Some(0), true),
            ("STALE", Some(300), true),
            ("STALE", Some(301), false),
            ("STALE", None, false),
            ("DELAY", Some(0), false),
            ("PROBE", Some(0), false),
            ("FAILED", Some(0), false),
            ("INCOMPLETE", Some(0), false),
        ];
        for (state, confirmed, want) in rows {
            assert_eq!(
                answered(&entry(state, confirmed)),
                want,
                "{state} {confirmed:?}"
            );
        }
    }

    #[test]
    fn refresh_targets_are_the_learned_address_then_the_table_without_repeats_or_ipv6() {
        let found = [
            entry("STALE", Some(1)),
            Entry {
                ip: "192.168.0.31".into(),
                ..entry("STALE", Some(1))
            },
            Entry {
                ip: "fe80::1".into(),
                ..entry("STALE", Some(1))
            },
        ];
        assert_eq!(
            refresh_targets(Some("192.168.0.14"), &found),
            ["192.168.0.14", "192.168.0.31"]
        );
        assert_eq!(refresh_targets(None, &found[2..]), Vec::<String>::new());
    }
}
