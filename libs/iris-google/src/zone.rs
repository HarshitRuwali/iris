//! Time zones from the machine's own zone files: the system zone, and the offset a zone has at
//! an instant.
//!
//! A task is saved with a date, a time of day and a zone name, so the offset in the `--due`
//! value must be the offset that zone has at that moment, or the task lands at another hour than
//! the caller wrote. This crate carries no time zone database; it reads the compiled zone files
//! (TZif, RFC 9636) that the operating system installs under `/usr/share/zoneinfo`.
//!
//! What is read: the version 2 or later block of the file (64-bit transition times), the
//! transitions and their local time types, and the footer rule for instants after the last
//! transition. A footer that has daylight saving rules is not evaluated: the offset after the
//! last transition of such a file is reported as [`ZoneError::Unverifiable`], never guessed.
//! Files that list their transitions until 2037 (the usual packaging) never reach the footer
//! for a date in the next years; a zone without daylight saving (like `Asia/Kolkata`) is a
//! fixed offset in the footer and is always checked.

use crate::error::Error;
use crate::tasks::{utc_name, valid_zone};
use crate::time::{parse_rfc3339, rfc3339_offset};
use std::fmt;
use std::path::{Path, PathBuf};

/// Where the operating system keeps its zone files.
pub const DEFAULT_ZONEINFO: &str = "/usr/share/zoneinfo";
/// The link that names the system zone.
pub const DEFAULT_LOCALTIME: &str = "/etc/localtime";

/// Why a zone's offset could not be told.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ZoneError {
    /// The name is not an IANA zone name this crate will turn into a path.
    BadName,
    /// There is no zone file of that name under the zone directory.
    Unknown,
    /// The file is not a TZif file this reader understands.
    Unreadable,
    /// The instant is after the last transition of a zone with daylight saving rules.
    Unverifiable,
}

impl fmt::Display for ZoneError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(match self {
            ZoneError::BadName => "the zone name is not an IANA name like Asia/Kolkata",
            ZoneError::Unknown => "no zone file of that name was found on this machine",
            ZoneError::Unreadable => "the zone file is not one this program can read",
            ZoneError::Unverifiable => {
                "the zone's daylight saving rule for that date is not read by this program"
            }
        })
    }
}

/// The name of the system zone: the target of the `localtime` link, with everything up to and
/// including `zoneinfo/` cut off (`/usr/share/zoneinfo/Asia/Kolkata` is `Asia/Kolkata`). `None`
/// when the path is not a link, has no `zoneinfo/` in it, or does not name a valid zone.
pub fn system_zone(localtime: &Path) -> Option<String> {
    let target = std::fs::read_link(localtime).ok()?;
    let text = target.to_str()?;
    let (_, zone) = text.rsplit_once("zoneinfo/")?;
    valid_zone(zone).then(|| zone.to_owned())
}

/// The offset from UTC, in seconds east, that `zone` has at the Unix time `unix`, from the zone
/// file under `root`.
pub fn offset_at(root: &Path, zone: &str, unix: i64) -> Result<i64, ZoneError> {
    if !valid_zone(zone) {
        return Err(ZoneError::BadName);
    }
    let path: PathBuf = root.join(zone);
    let bytes = std::fs::read(path).map_err(|_| ZoneError::Unknown)?;
    offset_in(&bytes, unix)
}

/// The zone a task is saved in, with the offset of `due` checked against it.
///
/// - A zone `given` is used as it is, and the offset in `due` must be the offset that zone has
///   at that instant. A zone this machine cannot tell the offset of (no zone file, or a daylight
///   saving rule past the last listed transition) is refused: the pair cannot be shown to match.
/// - With none given, the system zone (the target of `localtime`) is used the same way. When it
///   cannot be found or its offset cannot be told, `None` comes back and the task is saved as
///   the exact UTC instant instead, which is never wrong.
///
/// `UTC` (and its aliases) needs no file: its offset is zero.
pub fn task_zone(
    due: &str,
    given: Option<&str>,
    localtime: &Path,
    zoneinfo: &Path,
) -> Result<Option<String>, Error> {
    let Some(instant) = parse_rfc3339(due.trim()) else {
        // the task's own validation names this problem
        return Ok(given.map(str::to_owned));
    };
    let written = rfc3339_offset(due.trim()).unwrap_or(0);
    let (zone, explicit) = match given {
        Some(zone) => (zone.to_owned(), true),
        None => match system_zone(localtime) {
            Some(zone) => (zone, false),
            None => return Ok(None),
        },
    };
    let real = if utc_name(&zone) {
        Ok(0)
    } else {
        offset_at(zoneinfo, &zone, instant)
    };
    match real {
        Ok(real) if real == written => Ok(Some(zone)),
        Ok(real) => Err(Error::Input(format!(
            "--due has the offset {} but {zone} is at {} then; write the time with that offset (or pick the zone it belongs to)",
            show(written),
            show(real)
        ))),
        Err(ZoneError::BadName) => Err(Error::Input(
            "the time zone must be an IANA name like Asia/Kolkata (or UTC)".to_owned(),
        )),
        Err(_) if !explicit => Ok(None),
        Err(problem) => Err(Error::Input(format!(
            "cannot check --due against {zone}: {problem}; give --due in UTC (ending in Z) with --timezone UTC"
        ))),
    }
}

/// `+05:30` for 19800 seconds.
fn show(seconds: i64) -> String {
    let sign = if seconds < 0 { '-' } else { '+' };
    let minutes = seconds.abs() / 60;
    format!("{sign}{:02}:{:02}", minutes / 60, minutes % 60)
}

fn be32(b: &[u8], at: usize) -> Option<i64> {
    Some(i64::from(i32::from_be_bytes(
        b.get(at..at + 4)?.try_into().ok()?,
    )))
}

fn be64(b: &[u8], at: usize) -> Option<i64> {
    Some(i64::from_be_bytes(b.get(at..at + 8)?.try_into().ok()?))
}

/// The six counts of a TZif header, in file order: UT indicators, standard indicators, leap
/// seconds, transitions, local time types, abbreviation bytes.
fn counts(b: &[u8], at: usize) -> Option<[usize; 6]> {
    let mut out = [0usize; 6];
    for (i, slot) in out.iter_mut().enumerate() {
        *slot = usize::try_from(be32(b, at + 20 + 4 * i)?).ok()?;
    }
    Some(out)
}

/// Where the parts of the version 2 block lie in a file.
struct Layout {
    count: usize,
    times: usize,
    indexes: usize,
    types: usize,
    footer: usize,
}

/// Find the version 2 block of a TZif file, skipping the version 1 block (32-bit times).
fn layout(b: &[u8]) -> Result<Layout, ZoneError> {
    let bad = ZoneError::Unreadable;
    if b.get(0..4) != Some(b"TZif") || b.get(4).is_none_or(|v| *v < b'2') {
        return Err(bad);
    }
    let [isut, isstd, leap, time, typ, chars] = counts(b, 0).ok_or(bad.clone())?;
    let head = 44 + time * 5 + typ * 6 + chars + leap * 8 + isstd + isut;
    if b.get(head..head + 4) != Some(b"TZif") {
        return Err(bad);
    }
    let [isut, isstd, leap, time, typ, chars] = counts(b, head).ok_or(bad.clone())?;
    if typ == 0 {
        return Err(bad);
    }
    let times = head + 44;
    let indexes = times + time * 8;
    let types = indexes + time;
    Ok(Layout {
        count: time,
        times,
        indexes,
        types,
        footer: types + typ * 6 + chars + leap * 12 + isstd + isut,
    })
}

fn offset_in(b: &[u8], unix: i64) -> Result<i64, ZoneError> {
    let bad = ZoneError::Unreadable;
    let l = layout(b)?;
    let type_offset = |index: usize| be32(b, l.types + index * 6).ok_or(ZoneError::Unreadable);
    let type_of = |i: usize| {
        b.get(l.indexes + i)
            .map(|t| usize::from(*t))
            .ok_or(ZoneError::Unreadable)
    };
    // the last transition at or before `unix`
    let mut found: Option<usize> = None;
    for i in 0..l.count {
        if be64(b, l.times + i * 8).ok_or(bad.clone())? > unix {
            break;
        }
        found = Some(i);
    }
    let Some(last) = found else {
        return type_offset(0);
    };
    if last + 1 < l.count {
        return type_offset(type_of(last)?);
    }
    // after the last listed transition the footer rule decides; no footer: the last one holds
    match footer_rule(b.get(l.footer..).unwrap_or_default())? {
        Some(offset) => Ok(offset),
        None => type_offset(type_of(last)?),
    }
}

/// The fixed offset of a footer (`\nIST-5:30\n`) when it has no daylight saving part; `None`
/// when there is no footer; an error when it has daylight saving rules.
fn footer_rule(rest: &[u8]) -> Result<Option<i64>, ZoneError> {
    let text = std::str::from_utf8(rest).map_err(|_| ZoneError::Unreadable)?;
    let line = text.trim_matches('\n');
    if line.is_empty() {
        return Ok(None);
    }
    if line.contains(',') {
        return Err(ZoneError::Unverifiable);
    }
    let after_name = if let Some(quoted) = line.strip_prefix('<') {
        quoted.split_once('>').ok_or(ZoneError::Unreadable)?.1
    } else {
        line.trim_start_matches(|c: char| c.is_ascii_alphabetic())
    };
    // `IST-5:30` is five and a half hours east: POSIX writes the offset west of UTC
    let (sign, digits) = match after_name.as_bytes().first() {
        Some(b'-') => (1, &after_name[1..]),
        Some(b'+') => (-1, &after_name[1..]),
        _ => (-1, after_name),
    };
    // a name followed by a daylight saving name has letters after the offset
    if digits.chars().any(|c| c.is_ascii_alphabetic() || c == '<') {
        return Err(ZoneError::Unverifiable);
    }
    let mut parts = digits.split(':');
    let mut field = |max: i64| -> Result<i64, ZoneError> {
        match parts.next() {
            None => Ok(0),
            Some(p) => p
                .parse::<i64>()
                .ok()
                .filter(|n| (0..=max).contains(n))
                .ok_or(ZoneError::Unreadable),
        }
    };
    let (h, m, s) = (field(24)?, field(59)?, field(59)?);
    Ok(Some(sign * (h * 3600 + m * 60 + s)))
}

#[cfg(test)]
mod tests {
    use super::{footer_rule, offset_at, offset_in, system_zone, task_zone, ZoneError};
    use crate::testkit::tzif;
    use iris_core::scratch::Scratch;

    #[test]
    fn a_footer_without_daylight_saving_is_a_fixed_offset_east_when_the_sign_is_minus() {
        assert_eq!(footer_rule(b"\nIST-5:30\n"), Ok(Some(19_800)));
        assert_eq!(footer_rule(b"\nUTC0\n"), Ok(Some(0)));
        assert_eq!(footer_rule(b"\n<-03>3\n"), Ok(Some(-10_800)));
        assert_eq!(footer_rule(b"\n<+0545>-5:45\n"), Ok(Some(20_700)));
        assert_eq!(footer_rule(b"\n\n"), Ok(None));
        assert_eq!(
            footer_rule(b"\nEST5EDT,M3.2.0,M11.1.0\n"),
            Err(ZoneError::Unverifiable)
        );
        assert_eq!(footer_rule(b"\nEST5EDT\n"), Err(ZoneError::Unverifiable));
    }

    #[test]
    fn the_offset_follows_the_transitions_and_then_the_footer() {
        // type 0 is the offset before the first transition; the kolkata-like file ends in a footer
        let file = tzif(&[(0, 1), (1_000, 2)], &[16_000, 19_800, 23_400], "IST-5:30");
        assert_eq!(offset_in(&file, -5), Ok(16_000));
        assert_eq!(offset_in(&file, 0), Ok(19_800));
        assert_eq!(offset_in(&file, 999), Ok(19_800));
        // the last transition: the footer rule, not the type, decides
        assert_eq!(offset_in(&file, 1_000), Ok(19_800));
        assert_eq!(offset_in(&file, 9_999_999_999), Ok(19_800));
        let dst = tzif(&[(0, 1)], &[0, -18_000], "EST5EDT,M3.2.0,M11.1.0");
        assert_eq!(offset_in(&dst, 10), Err(ZoneError::Unverifiable));
        let listed = tzif(&[(0, 1), (100, 0), (200, 1)], &[0, 3_600], "");
        assert_eq!(offset_in(&listed, 150), Ok(0));
        assert_eq!(
            offset_in(&listed, 5_000),
            Ok(3_600),
            "no footer: the last holds"
        );
    }

    #[test]
    fn what_is_not_a_tzif_file_is_unreadable() {
        for bytes in [
            &b""[..],
            b"TZif",
            b"TZif1",
            b"not a zone file at all, long enough",
        ] {
            assert_eq!(offset_in(bytes, 0), Err(ZoneError::Unreadable), "{bytes:?}");
        }
        let mut cut = tzif(&[(0, 0)], &[0], "UTC0");
        cut.truncate(60);
        assert_eq!(offset_in(&cut, 0), Err(ZoneError::Unreadable));
    }

    #[test]
    fn a_zone_is_read_from_the_directory_and_a_name_cannot_leave_it() {
        let dir = Scratch::new("iris-google-zone").unwrap();
        std::fs::create_dir_all(dir.join("Asia")).unwrap();
        std::fs::write(
            dir.join("Asia/Kolkata"),
            tzif(&[(0, 0)], &[19_800], "IST-5:30"),
        )
        .unwrap();
        std::fs::write(dir.join("secret"), b"x").unwrap();
        assert_eq!(offset_at(dir.path(), "Asia/Kolkata", 5), Ok(19_800));
        assert_eq!(
            offset_at(dir.path(), "Asia/Nowhere", 5),
            Err(ZoneError::Unknown)
        );
        for name in [
            "../secret",
            "/etc/passwd",
            "Asia//Kolkata",
            "Asia/",
            "secret",
            "",
        ] {
            assert_eq!(
                offset_at(dir.path(), name, 5),
                Err(ZoneError::BadName),
                "{name}"
            );
        }
    }

    #[test]
    fn the_system_zone_is_the_target_of_the_link() {
        let dir = Scratch::new("iris-google-localtime").unwrap();
        let link = dir.join("localtime");
        std::os::unix::fs::symlink("/usr/share/zoneinfo/Asia/Kolkata", &link).unwrap();
        assert_eq!(system_zone(&link).as_deref(), Some("Asia/Kolkata"));
        let other = dir.join("other");
        std::os::unix::fs::symlink("../usr/share/zoneinfo/Etc/UTC", &other).unwrap();
        assert_eq!(system_zone(&other).as_deref(), Some("Etc/UTC"));
        let plain = dir.join("plain");
        std::fs::write(&plain, b"x").unwrap();
        assert_eq!(system_zone(&plain), None, "a copied file names no zone");
        let elsewhere = dir.join("elsewhere");
        std::os::unix::fs::symlink("/tmp/Asia/Kolkata", &elsewhere).unwrap();
        assert_eq!(system_zone(&elsewhere), None);
        assert_eq!(system_zone(&dir.join("missing")), None);
    }

    /// A zone directory with `Asia/Kolkata` (fixed +05:30), `Europe/Paris` (a transition list that
    /// ends in a daylight saving footer) and `Etc/UTC`, and a `localtime` link to `link_to`.
    fn machine(link_to: &str) -> Scratch {
        let dir = Scratch::new("iris-google-machine").unwrap();
        for (name, file) in [
            ("Asia/Kolkata", tzif(&[(0, 0)], &[19_800], "IST-5:30")),
            (
                "Europe/Paris",
                tzif(&[(0, 0)], &[3_600], "CET-1CEST,M3.5.0,M10.5.0/3"),
            ),
            ("Etc/UTC", tzif(&[(0, 0)], &[0], "UTC0")),
        ] {
            let path = dir.join("zoneinfo").join(name);
            std::fs::create_dir_all(path.parent().unwrap()).unwrap();
            std::fs::write(path, file).unwrap();
        }
        std::os::unix::fs::symlink(dir.join("zoneinfo").join(link_to), dir.join("localtime"))
            .unwrap();
        dir
    }

    #[test]
    fn a_task_takes_the_system_zone_and_a_given_zone_must_match_the_offset() {
        let dir = machine("Asia/Kolkata");
        let (link, info) = (dir.join("localtime"), dir.join("zoneinfo"));
        let zone = |due: &str, given: Option<&str>| task_zone(due, given, &link, &info);
        let ist = "2026-12-12T13:00:00+05:30";
        assert_eq!(zone(ist, None).unwrap().as_deref(), Some("Asia/Kolkata"));
        assert_eq!(
            zone(ist, Some("Asia/Kolkata")).unwrap().as_deref(),
            Some("Asia/Kolkata")
        );
        // Z with the zone of +05:30: the task would land at 13:00 Kolkata, not 13:00 UTC
        for due in ["2026-12-12T13:00:00Z", "2026-12-12T13:00:00+05:00"] {
            let refused = zone(due, None).unwrap_err().to_string();
            assert!(refused.contains("+05:30"), "{refused}");
            assert!(zone(due, Some("Asia/Kolkata")).is_err(), "{due}");
        }
        // a different zone than the system's, with its own offset: fine
        assert_eq!(
            zone("2026-12-12T13:00:00Z", Some("UTC"))
                .unwrap()
                .as_deref(),
            Some("UTC")
        );
        assert!(zone(ist, Some("UTC")).is_err());
        assert_eq!(
            zone("2026-12-12T13:00:00Z", Some("Etc/UTC"))
                .unwrap()
                .as_deref(),
            Some("Etc/UTC")
        );
        // a zone this machine cannot tell the offset of is refused, never trusted
        assert!(zone(ist, Some("America/Nowhere"))
            .unwrap_err()
            .to_string()
            .contains("cannot check"));
        assert!(zone("2026-12-12T13:00:00+01:00", Some("Europe/Paris")).is_err());
        assert!(zone(ist, Some("../x")).is_err());
    }

    #[test]
    fn without_a_system_zone_the_instant_is_saved_in_utc() {
        let dir = machine("Asia/Kolkata");
        let info = dir.join("zoneinfo");
        let due = "2026-12-12T13:00:00+05:30";
        // no link, a link to a copy, and a link whose zone has no readable file
        assert_eq!(
            task_zone(due, None, &dir.join("missing"), &info).unwrap(),
            None
        );
        let odd = machine("Europe/Paris");
        assert_eq!(
            task_zone(due, None, &odd.join("localtime"), &odd.join("zoneinfo")).unwrap(),
            None,
            "a footer with daylight saving rules is not guessed"
        );
        std::fs::remove_file(info.join("Asia/Kolkata")).unwrap();
        assert_eq!(
            task_zone(due, None, &dir.join("localtime"), &info).unwrap(),
            None
        );
    }
}
