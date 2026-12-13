//! The room log (`ROOM_DIR`): every decoded utterance, whether or not it woke Iris, kept as
//! `<ms>.wav` and `<ms>.json` so a local reader can follow the talk in the room. The pair lives
//! in `ROOM_DIR/<YYYY-MM-DD>/`, the UTC calendar date of `heard_ms`, a directory made with mode
//! 0700 when it is missing. The files are written on a thread of their own ([`RoomWriter`]),
//! never in the audio loop.
//!
//! The json comes last and whole, like the spool's: both files are written under a temp name and
//! given their real name with a hard link that never replaces an existing file, so a reader that
//! sees a json can rely on the recording it names being complete. `<ms>` is the millisecond his
//! speech ended; when a name is taken the next millisecond is used.

use crate::{NamePos, Route};
use iris_core::atomic::{link_new, publish_new_with, write_temp, WriteFile};
use std::io;
use std::os::unix::fs::DirBuilderExt;
use std::path::Path;
use std::sync::mpsc::{channel, Sender};

/// Most milliseconds tried for one utterance before giving up.
const MAX_TRIES: u64 = 1000;

const DAY_MS: u64 = 86_400_000;

/// The proleptic Gregorian date `(year, month, day)` of `days` days after 1970-01-01
/// (Howard Hinnant's `civil_from_days`, valid for every date a `u64` of milliseconds reaches).
pub fn civil_from_days(days: i64) -> (i64, u32, u32) {
    let z = days + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z.rem_euclid(146_097);
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let day = (doy - (153 * mp + 2) / 5 + 1) as u32;
    let month = if mp < 10 { mp + 3 } else { mp - 9 } as u32;
    let year = yoe + era * 400 + i64::from(month <= 2);
    (year, month, day)
}

/// The name of the day directory for unix `ms`: its UTC date as `YYYY-MM-DD`.
pub fn day_dir_name(ms: u64) -> String {
    let (y, m, d) = civil_from_days((ms / DAY_MS) as i64);
    format!("{y:04}-{m:02}-{d:02}")
}

/// The directory to log into, or `None` when nothing may be written: `ROOM_DIR` is unset, or
/// call mode is on (the audio holds the other party's voice).
pub fn target(room_dir: &Option<String>, call_on: bool) -> Option<&str> {
    room_dir.as_deref().filter(|_| !call_on)
}

/// The word the room log's `route` key carries for `route`.
pub fn route_name(route: &Route) -> &'static str {
    match route {
        Route::WakeCommand(_) => "wake",
        Route::BareWake => "bare",
        Route::FollowUp => "follow",
        Route::Heard => "heard",
        Route::Ignored => "ignored",
    }
}

/// The word the room log's `name_at` key carries: where her name stood, or empty when there is
/// no wake by name (a mid-sentence mention is told by `name_mid`, not here).
pub fn name_at_name(name_at: Option<NamePos>) -> &'static str {
    match name_at {
        Some(NamePos::Mid) | None => "",
        Some(p) => p.as_str(),
    }
}

/// `s` as a JSON string with its quotes. Rust's `{:?}` is not JSON (it writes `\u{1b}` for a
/// control character), so serde_json does the escaping.
pub fn json_str(s: &str) -> String {
    serde_json::to_string(s).unwrap_or_else(|_| "\"\"".to_string())
}

/// What the json of one logged utterance says.
#[derive(Clone, Copy, Debug)]
pub struct Entry<'a> {
    /// The transcript; trimmed when written.
    pub text: &'a str,
    /// How the utterance was routed.
    pub route: &'a Route,
    /// Where her name stood, when it woke her.
    pub name_at: Option<NamePos>,
    /// Her name stood in the middle of a sentence.
    pub name_mid: bool,
    /// Iris was speaking at some point during the capture (her own voice may be in the audio).
    pub speaking: bool,
    /// Unix ms at which his speech ended.
    pub heard_ms: u64,
    /// Length of the audio in seconds.
    pub audio_s: f32,
}

/// The one-line, newline-terminated json for `entry`, naming the recording `wav`.
pub fn room_body(entry: &Entry, wav: &str) -> String {
    format!(
        "{{\"text\":{},\"route\":\"{}\",\"name_at\":\"{}\",\"name_mid\":{},\"speaking\":{},\"heard_ms\":{},\"audio_s\":{:.1},\"wav\":{}}}\n",
        json_str(entry.text.trim()),
        route_name(entry.route),
        name_at_name(entry.name_at),
        entry.name_mid,
        entry.speaking,
        entry.heard_ms,
        entry.audio_s,
        json_str(wav),
    )
}

/// Put one utterance in the day directory of `entry.heard_ms` under `root` (made with mode 0700
/// when missing, the root too): `wav` (the bytes of a WAV file) as `<ms>.wav`, then its json as
/// `<ms>.json`, for the first millisecond from `entry.heard_ms` on whose names are both free.
/// Returns that millisecond. A json that cannot be written leaves no recording behind.
pub fn place_with(root: &Path, wav: &[u8], entry: &Entry, write: WriteFile) -> io::Result<u64> {
    let dir = root.join(day_dir_name(entry.heard_ms));
    std::fs::DirBuilder::new()
        .recursive(true)
        .mode(0o700)
        .create(&dir)?;
    let dir = dir.as_path();
    let tmp = write_temp(dir, "wav", wav, write)?;
    let placed = find_ms(dir, &tmp, entry, write);
    let _ = std::fs::remove_file(&tmp);
    placed
}

/// [`place_with`] writing the files for real.
pub fn place(root: &Path, wav: &[u8], entry: &Entry) -> io::Result<u64> {
    place_with(root, wav, entry, iris_core::atomic::write_new)
}

/// The first millisecond from `entry.heard_ms` on at which the recording and the json both get
/// their names.
fn find_ms(dir: &Path, tmp: &Path, entry: &Entry, write: WriteFile) -> io::Result<u64> {
    for ms in entry.heard_ms..entry.heard_ms + MAX_TRIES {
        let wav_dest = dir.join(format!("{ms}.wav"));
        if !link_new(tmp, &wav_dest)? {
            continue;
        }
        let body = room_body(entry, &format!("{ms}.wav"));
        match publish_new_with(&dir.join(format!("{ms}.json")), body.as_bytes(), write) {
            Ok(true) => return Ok(ms),
            other => {
                let _ = std::fs::remove_file(&wav_dest);
                other?;
            }
        }
    }
    Err(io::Error::new(
        io::ErrorKind::AlreadyExists,
        "no free file name",
    ))
}

/// One utterance on its way to the writer thread: everything [`Entry`] borrows, owned.
pub struct Job {
    pub text: String,
    pub route: Route,
    pub name_at: Option<NamePos>,
    pub name_mid: bool,
    pub speaking: bool,
    pub heard_ms: u64,
    /// The utterance's audio, 16 kHz mono; turned into a WAV file on the writer thread.
    pub audio: Vec<f32>,
}

/// Writes room-log jobs into `ROOM_DIR` on a thread of its own, one after another.
pub struct RoomWriter {
    tx: Sender<Job>,
}

impl RoomWriter {
    /// Start the thread: it writes under `root`; `log` prints the event line of a failed write
    /// (the error only, never the transcript).
    pub fn start(root: String, log: fn(&str)) -> Self {
        let (tx, rx) = channel::<Job>();
        std::thread::spawn(move || {
            for job in rx {
                let entry = Entry {
                    text: &job.text,
                    route: &job.route,
                    name_at: job.name_at,
                    name_mid: job.name_mid,
                    speaking: job.speaking,
                    heard_ms: job.heard_ms,
                    audio_s: job.audio.len() as f32 / crate::SR as f32,
                };
                let wav = crate::wav_bytes(&job.audio);
                if let Err(e) = place(Path::new(&root), &wav, &entry) {
                    log(&format!("ROOM failed ({e})"));
                }
            }
        });
        RoomWriter { tx }
    }

    /// Hand one utterance over; it is written after everything sent before it.
    pub fn send(&self, job: Job) {
        let _ = self.tx.send(job);
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use iris_core::atomic::write_new;

    fn dir(name: &str) -> std::path::PathBuf {
        let d = std::env::temp_dir().join(format!("iris-room-{name}-{}", std::process::id()));
        std::fs::remove_dir_all(&d).ok();
        std::fs::create_dir_all(&d).unwrap();
        d
    }

    fn entry<'a>(text: &'a str, route: &'a Route, heard_ms: u64) -> Entry<'a> {
        Entry {
            text,
            route,
            name_at: None,
            name_mid: false,
            speaking: false,
            heard_ms,
            audio_s: 1.84,
        }
    }

    fn names(d: &Path) -> Vec<String> {
        let mut v: Vec<String> = std::fs::read_dir(d)
            .unwrap()
            .map(|e| e.unwrap().file_name().to_string_lossy().to_string())
            .collect();
        v.sort();
        v
    }

    /// The `YYYY-MM-DD` of a date's first millisecond, for the tests below.
    fn day_of(days: i64) -> String {
        day_dir_name((days * DAY_MS as i64) as u64)
    }

    #[test]
    fn the_day_dir_is_the_utc_date_of_the_millisecond() {
        assert_eq!(day_dir_name(0), "1970-01-01");
        assert_eq!(day_dir_name(DAY_MS - 1), "1970-01-01");
        assert_eq!(day_dir_name(DAY_MS), "1970-01-02");
        assert_eq!(day_of(10_957), "2000-01-01");
        // 2000 is a leap year (divisible by 400), 1900 and 2100 are not
        assert_eq!(day_of(11_016), "2000-02-29");
        assert_eq!(day_of(11_017), "2000-03-01");
        assert_eq!(day_of(15_034), "2011-03-01");
        assert_eq!(day_of(16_495), "2015-03-01");
        assert_eq!(day_of(47_541), "2100-03-01");
        assert_eq!(day_of(19_782), "2024-02-29");
        assert_eq!(day_of(19_783), "2024-03-01");
        // 2026-12-31 and the millisecond before the year turns
        assert_eq!(day_of(20_818), "2026-12-31");
        assert_eq!(day_dir_name(21_915 * DAY_MS - 1), "2029-12-31");
        let new_year = 20_819 * DAY_MS;
        assert_eq!(day_dir_name(new_year - 1), "2026-12-31");
        assert_eq!(day_dir_name(new_year), "2027-01-01");
        // an ordinary mid-month, last-millisecond case
        assert_eq!(day_dir_name(1_700_000_000_000), "2023-11-14");
        assert_eq!(day_dir_name(1_700_006_399_999), "2023-11-14");
        assert_eq!(day_dir_name(1_700_006_400_000), "2023-11-15");
    }

    #[test]
    fn civil_from_days_walks_every_month_length() {
        let lens = [31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31];
        let mut days = 19_723; // 2024-01-01 is day 19723 (2024 is a leap year)
        assert_eq!(civil_from_days(days), (2024, 1, 1));
        for (m, len) in lens.iter().enumerate() {
            let len = if m == 1 { 29 } else { *len };
            for d in 1..=len {
                assert_eq!(civil_from_days(days), (2024, m as u32 + 1, d), "day {days}");
                days += 1;
            }
        }
        assert_eq!(civil_from_days(days), (2025, 1, 1));
        assert_eq!(civil_from_days(-1), (1969, 12, 31));
    }

    #[test]
    fn nothing_is_logged_in_call_mode_or_without_a_directory() {
        let dir = Some("/r".to_string());
        assert_eq!(target(&dir, false), Some("/r"));
        assert_eq!(target(&dir, true), None);
        assert_eq!(target(&None, false), None);
    }

    #[test]
    fn every_route_has_its_word() {
        assert_eq!(route_name(&Route::WakeCommand("play".into())), "wake");
        assert_eq!(route_name(&Route::BareWake), "bare");
        assert_eq!(route_name(&Route::FollowUp), "follow");
        assert_eq!(route_name(&Route::Heard), "heard");
        assert_eq!(route_name(&Route::Ignored), "ignored");
    }

    #[test]
    fn name_at_words_and_mid_is_empty() {
        assert_eq!(name_at_name(Some(NamePos::Alone)), "alone");
        assert_eq!(name_at_name(Some(NamePos::First)), "first");
        assert_eq!(name_at_name(Some(NamePos::Last)), "last");
        assert_eq!(name_at_name(Some(NamePos::Mid)), "");
        assert_eq!(name_at_name(None), "");
    }

    #[test]
    fn body_has_the_keys_in_order() {
        let route = Route::Ignored;
        let e = Entry {
            name_mid: true,
            ..entry("  did you ask iris  ", &route, 1234)
        };
        assert_eq!(
            room_body(&e, "1234.wav"),
            "{\"text\":\"did you ask iris\",\"route\":\"ignored\",\"name_at\":\"\",\"name_mid\":true,\"speaking\":false,\"heard_ms\":1234,\"audio_s\":1.8,\"wav\":\"1234.wav\"}\n"
        );
        let route = Route::BareWake;
        let e = Entry {
            speaking: true,
            name_at: Some(NamePos::Alone),
            ..entry("", &route, 5)
        };
        assert_eq!(
            room_body(&e, "5.wav"),
            "{\"text\":\"\",\"route\":\"bare\",\"name_at\":\"alone\",\"name_mid\":false,\"speaking\":true,\"heard_ms\":5,\"audio_s\":1.8,\"wav\":\"5.wav\"}\n"
        );
    }

    #[test]
    fn json_str_escapes_what_debug_formatting_gets_wrong() {
        let nasty = "a\"b\\c\nd\te\u{1b}f\u{7f}g'h \u{e9}\u{2028}";
        let json = json_str(nasty);
        assert_eq!(
            json,
            "\"a\\\"b\\\\c\\nd\\te\\u001bf\u{7f}g'h \u{e9}\u{2028}\""
        );
        assert!(!json.contains("\\u{"));
        assert_eq!(json_str("plain"), "\"plain\"");
    }

    #[test]
    fn places_wav_then_json_in_the_day_dir_and_names_the_published_wav() {
        let d = dir("place");
        let route = Route::FollowUp;
        let ms = place(&d, b"RIFF", &entry("hello", &route, 1000)).unwrap();
        assert_eq!(ms, 1000);
        let day = d.join("1970-01-01");
        assert_eq!(names(&d), ["1970-01-01"]);
        assert_eq!(names(&day), ["1000.json", "1000.wav"]);
        assert_eq!(std::fs::read(day.join("1000.wav")).unwrap(), b"RIFF");
        let json = std::fs::read_to_string(day.join("1000.json")).unwrap();
        assert!(json.ends_with("\"wav\":\"1000.wav\"}\n"), "{json}");
        assert!(json.contains("\"speaking\":false"), "{json}");
        std::fs::remove_dir_all(&d).unwrap();
    }

    #[test]
    fn a_missing_root_and_day_dir_are_made_private() {
        use std::os::unix::fs::PermissionsExt;
        let d = dir("private");
        let root = d.join("room");
        let route = Route::Ignored;
        let ms = 1_700_000_000_000;
        place(&root, b"RIFF", &entry("x", &route, ms)).unwrap();
        let day = root.join("2023-11-14");
        assert!(day.join(format!("{ms}.json")).exists());
        for p in [&root, &day] {
            let mode = std::fs::metadata(p).unwrap().permissions().mode() & 0o777;
            assert_eq!(mode, 0o700, "{p:?}");
        }
        std::fs::remove_dir_all(&d).unwrap();
    }

    #[test]
    fn a_taken_name_moves_on_and_never_replaces() {
        let d = dir("taken");
        let day = d.join("1970-01-01");
        std::fs::create_dir_all(&day).unwrap();
        std::fs::write(day.join("7.json"), "mine").unwrap();
        std::fs::write(day.join("8.wav"), "mine too").unwrap();
        let route = Route::Ignored;
        let ms = place(&d, b"RIFF", &entry("x", &route, 7)).unwrap();
        assert_eq!(ms, 9);
        assert_eq!(std::fs::read_to_string(day.join("7.json")).unwrap(), "mine");
        assert_eq!(
            std::fs::read_to_string(day.join("8.wav")).unwrap(),
            "mine too"
        );
        let json = std::fs::read_to_string(day.join("9.json")).unwrap();
        assert!(json.contains("\"wav\":\"9.wav\""), "{json}");
        assert_eq!(names(&day), ["7.json", "8.wav", "9.json", "9.wav"]);
        std::fs::remove_dir_all(&d).unwrap();
    }

    #[test]
    fn the_writer_thread_places_a_job_with_its_speaking_flag() {
        let d = dir("writer");
        let w = RoomWriter::start(d.to_string_lossy().to_string(), |_| {});
        w.send(Job {
            text: "hi".into(),
            route: Route::Heard,
            name_at: None,
            name_mid: false,
            speaking: true,
            heard_ms: 42,
            audio: vec![0.0; crate::SR as usize],
        });
        let json = d.join("1970-01-01/42.json");
        for _ in 0..200 {
            if json.exists() {
                break;
            }
            std::thread::sleep(std::time::Duration::from_millis(10));
        }
        let body = std::fs::read_to_string(&json).unwrap();
        assert!(
            body.contains("\"speaking\":true,\"heard_ms\":42,\"audio_s\":1.0"),
            "{body}"
        );
        assert!(d.join("1970-01-01/42.wav").exists());
        std::fs::remove_dir_all(&d).unwrap();
    }

    /// A writer whose json temp file cannot be written (a full disk), the wav still can.
    fn json_fails(path: &Path, bytes: &[u8]) -> io::Result<()> {
        if path.to_string_lossy().contains(".json") {
            return Err(io::Error::other("disk full"));
        }
        write_new(path, bytes)
    }

    #[test]
    fn a_json_that_fails_leaves_nothing_behind() {
        let d = dir("fails");
        let route = Route::Ignored;
        let r = place_with(&d, b"RIFF", &entry("x", &route, 50), json_fails);
        assert!(r.is_err());
        assert!(names(&d.join("1970-01-01")).is_empty());
        std::fs::remove_dir_all(&d).unwrap();
    }
}
