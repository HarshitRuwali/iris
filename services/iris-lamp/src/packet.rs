//! The bytes written to the lamp: a DoHome "VC-BLELIGHT" controller (the "Raingel" app
//! protocol), service 0xAE30, write characteristic AE01 (handle 0x0006, write WITHOUT
//! response). No framing, no checksum, no answer, one BLE connection at a time.
//!
//! Packets (github.com/agustinprod/vclights `vclight/protocol.py` and `docs/protocol.md`, MIT;
//! github.com/justinnas/raingel-py `controller.py`; github.com/Seventh-Void/raingel-led-hass):
//!
//! ```text
//! 01 01 / 01 00                       power on / off
//! 02 BB                               brightness, 0 to 100 (0xFF turned this lamp pink)
//! 03 RR GG BB 00 00 00                static colour; it also cancels a running mode
//! 07 MM SS BB CC P0 P1 P2 P3          firmware mode MM at speed SS (0 to 100) and brightness BB
//!                                     (0 to 100); CC colours from the 8 colour palette
//!                                     (0 red, 1 green, 2 blue, 3 yellow, 4 cyan, 5 violet,
//!                                     6 orange, 7 white), two indices per byte, a nibble each;
//!                                     a palette of one colour is ignored, so repeat the index
//! 04 EE SS                            the lamp's microphone: effect EE 0 to 3, sensitivity SS
//!                                     0 to 100 (raingel-py `device_mic`; vclights names the
//!                                     two bytes the other way round and was not followed)
//! ```
//!
//! The protocol lists 18 firmware modes for addressable strips (1 fade, 2 jump, 3 breathe,
//! 4 flash, 5 meteor ... 11 rainbow ... 18 alternate) and only the first four for a plain RGB
//! controller. This lamp is RGB5050 and its device group is not read, so the party modes use
//! ids 1 to 4 only, which both families share. The speed byte is assumed to run slow to fast.
//!
//! Never sent: opcodes F0, FE and FF (a factory reset on this chip family). [`check`] refuses
//! every opcode not listed in [`OPCODES`], so a table typo cannot send one.

use crate::error::LampError;

pub const OPCODES: [u8; 5] = [0x01, 0x02, 0x03, 0x04, 0x07];
pub const DANGEROUS: [u8; 3] = [0xF0, 0xFE, 0xFF];

/// `value` limited to `low..=high`.
pub fn clamp(value: i64, low: i64, high: i64) -> i64 {
    value.clamp(low, high)
}

/// `value` limited to `low..=high`, as the byte it is.
fn byte(value: i64, low: i64, high: i64) -> u8 {
    u8::try_from(clamp(value, low, high)).unwrap_or(0)
}

/// The packet, or an error when its opcode is not one this program may send.
pub fn check(packet: &[u8]) -> Result<Vec<u8>, LampError> {
    match packet.first() {
        Some(op) if !DANGEROUS.contains(op) && OPCODES.contains(op) => Ok(packet.to_vec()),
        first => Err(LampError::lamp(format!(
            "refusing to send opcode {}",
            first.map_or("(none)".to_string(), |op| format!("{op:02x}"))
        ))),
    }
}

pub fn power(on: bool) -> Vec<u8> {
    vec![0x01, u8::from(on)]
}

pub fn brightness(level: i64) -> Vec<u8> {
    vec![0x02, byte(level, 0, 100)]
}

pub fn color(rgb: [i64; 3]) -> Vec<u8> {
    let [r, g, b] = rgb.map(|v| byte(v, 0, 255));
    vec![0x03, r, g, b, 0, 0, 0]
}

/// The count, then the indices two to a byte, padded to four bytes (vclights `palette()`); a
/// single colour is repeated by the caller.
pub fn palette(indices: &[u8]) -> Vec<u8> {
    let mut nibbles = indices.to_vec();
    nibbles.resize(8, 0);
    let count = u8::try_from(indices.len()).unwrap_or(0);
    let packed = nibbles.chunks(2).map(|pair| (pair[0] << 4) | pair[1]);
    std::iter::once(count).chain(packed).collect()
}

pub fn mode(mode_id: u8, speed: i64, level: i64, indices: &[u8]) -> Vec<u8> {
    let head = [
        0x07,
        mode_id & 0x1F,
        byte(speed, 0, 100),
        byte(level, 0, 100),
    ];
    [&head[..], &palette(indices)].concat()
}

pub fn mic(effect: i64, sensitivity: i64) -> Vec<u8> {
    vec![0x04, byte(effect, 0, 3), byte(sensitivity, 0, 100)]
}
