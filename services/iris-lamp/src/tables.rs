//! The looks, the party modes, the names that mean them, and every timing and limit.
//!
//! One row each, so a look can be tuned by eye: edit the row, install again. "warm" was tuned
//! by eye on the lamp and is exact: brightness 100, then `03 ff 5a 0f 00 00 00` (255, 126, 30
//! reads too white on it and 255, 80, 8 too orange). An RGB5050 mixes unevenly at intermediate
//! values, so the other colours are first guesses, not measurements.

use std::time::Duration;

/// A look: name, brightness 0 to 100, colour.
pub type Look = (&'static str, i64, [i64; 3]);

/// A party mode: name, firmware mode id, speed 0 to 100, palette indices.
pub type Party = (&'static str, u8, i64, &'static [u8]);

pub const PRESETS: [Look; 20] = [
    ("warm", 100, [255, 90, 15]),
    ("cozy", 30, [255, 90, 15]),
    ("night", 8, [255, 70, 0]),
    ("candle", 60, [255, 90, 8]),
    ("white", 100, [255, 200, 140]),
    ("daylight", 100, [200, 220, 255]),
    ("reading", 100, [255, 235, 200]),
    ("sunset", 70, [255, 60, 20]),
    ("ocean", 80, [0, 120, 255]),
    ("forest", 70, [20, 200, 40]),
    ("rose", 80, [255, 40, 90]),
    ("lavender", 80, [150, 90, 255]),
    ("red", 100, [255, 0, 0]),
    ("green", 100, [0, 255, 0]),
    ("blue", 100, [0, 0, 255]),
    ("purple", 100, [160, 0, 255]),
    ("pink", 100, [255, 60, 140]),
    ("orange", 100, [255, 120, 0]),
    ("yellow", 100, [255, 255, 0]),
    ("cyan", 100, [0, 255, 255]),
];

/// Another name for a look, in the order `iris-lamp list` shows them.
pub const ALIASES: [(&str, &str); 6] = [
    ("default", "warm"),
    ("dim", "cozy"),
    ("cosy", "cozy"),
    ("neutral", "white"),
    ("cool", "daylight"),
    ("focus", "reading"),
];

pub const DEFAULT: &str = "warm";

/// Red, orange, yellow, green, cyan, blue, violet.
const SPECTRUM: &[u8] = &[0, 6, 3, 1, 4, 2, 5];

/// Mode ids: 1 fade (cross-fade), 2 jump (hard cut), 3 breathe, 4 flash. Brightness is always
/// [`PARTY_BRIGHTNESS`].
pub const PARTY_MODES: [Party; 5] = [
    ("party", 2, 80, SPECTRUM),
    ("disco", 4, 95, &[0, 2, 5, 4]),
    ("chill", 1, 15, &[2, 4, 5]),
    ("rainbow", 1, 40, SPECTRUM),
    ("breathe", 3, 30, &[6, 6]),
];
pub const PARTY_BRIGHTNESS: i64 = 100;

/// The lamp's microphone: effect 0 classic, 1 soft, 2 dynamic, 3 disco.
pub const MUSIC_EFFECT: i64 = 0;
/// 50 reacted too little on the real lamp (2026-11-26).
pub const MUSIC_SENSITIVITY: i64 = 90;
pub const MUSIC_MODE: &str = "music";
pub const STOP_WORDS: [&str; 4] = ["off", "stop", "end", "over"];

/// The commands [`crate::plan::plan`] accepts, in any letter case. `help` and `daemon` are
/// handled by the command line. The lamp vocabulary test holds the docs to this list.
pub const COMMANDS: [&str; 12] = [
    "on",
    "off",
    "toggle",
    "default",
    "preset",
    "brightness",
    "color",
    "colour",
    "party",
    "music",
    "list",
    "status",
];

/// "brighter" and "dimmer" move the brightness by this much.
pub const STEP: i64 = 20;

/// The look a name or alias means.
pub fn find_look(name: &str) -> Option<&'static Look> {
    PRESETS.iter().find(|look| look.0 == name)
}

/// The party mode a name means.
pub fn find_party(name: &str) -> Option<&'static Party> {
    PARTY_MODES.iter().find(|mode| mode.0 == name)
}

/// Every wait and limit. A test makes its own, so nothing sleeps for real.
#[derive(Debug, Clone, Copy)]
pub struct Timing {
    /// A connect takes up to about 25 s; give up after this (also the wait for the services).
    pub connect: Duration,
    /// A write has no response: closing straight after it loses it.
    pub settle: Duration,
    /// One busctl call (a property read, a write, the object list).
    pub call: Duration,
    /// How long a scan runs.
    pub scan: Duration,
    /// How often the device object is looked for during a scan.
    pub scan_poll: Duration,
    /// How long the scan child gets to fail (so `scan le` can fall back to `scan on`).
    pub scan_start: Duration,
    /// How long a child gets to stop.
    pub child_stop: Duration,
    /// How often the wait for the lamp's services looks.
    pub resolve_poll: Duration,
    /// BlueZ is asked whether the link is up at most this often.
    pub alive_check: Duration,
    /// Between two writes of one command.
    pub gap: Duration,
    /// Waits between reconnect attempts; the last one repeats.
    pub backoff: [Duration; 6],
    /// How often the daemon looks at the link while it is up.
    pub hold_poll: Duration,
    /// How long the CLI waits for the daemon to answer.
    pub client: Duration,
    /// How long a probe for a running daemon waits.
    pub probe: Duration,
    /// How long the daemon waits for a client before it looks at its stop flag.
    pub accept_poll: Duration,
    /// Failed connects in a row before the daemon answers "not connected" at once.
    pub down_after: u32,
    /// Commands held while the connection is being made.
    pub queue_max: usize,
    /// How old a held command may get.
    pub queue_age: Duration,
}

impl Default for Timing {
    fn default() -> Timing {
        let s = Duration::from_secs;
        Timing {
            connect: s(45),
            settle: s(1),
            call: s(10),
            scan: s(20),
            scan_poll: s(1),
            scan_start: Duration::from_millis(500),
            child_stop: s(3),
            resolve_poll: Duration::from_millis(250),
            alive_check: s(5),
            gap: Duration::from_millis(50),
            backoff: [s(2), s(4), s(8), s(15), s(30), s(60)],
            hold_poll: Duration::from_millis(500),
            client: s(10),
            probe: s(2),
            accept_poll: s(1),
            down_after: 2,
            queue_max: 16,
            queue_age: s(90),
        }
    }
}
