//! Times: the current Unix time, and RFC 3339 timestamps read without a date library.
//!
//! Events are compared by the instant they start, so `2026-12-05T10:00:00+05:30` and
//! `2026-12-05T04:30:00Z` are the same. Only what that needs is here: a strict parser to Unix
//! seconds (fractions of a second are dropped).

use std::time::{SystemTime, UNIX_EPOCH};

/// The current Unix time in seconds.
pub fn now_unix() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0)
}

/// Days from 1970-01-01 to the given civil date (proleptic Gregorian), after Howard Hinnant.
fn days_from_civil(year: i64, month: i64, day: i64) -> i64 {
    let y = if month <= 2 { year - 1 } else { year };
    let era = y.div_euclid(400);
    let yoe = y - era * 400;
    let shifted = if month > 2 { month - 3 } else { month + 9 };
    let doy = (153 * shifted + 2) / 5 + day - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    era * 146_097 + doe - 719_468
}

fn is_leap(year: i64) -> bool {
    (year % 4 == 0 && year % 100 != 0) || year % 400 == 0
}

fn days_in_month(year: i64, month: i64) -> i64 {
    match month {
        1 | 3 | 5 | 7 | 8 | 10 | 12 => 31,
        4 | 6 | 9 | 11 => 30,
        _ if is_leap(year) => 29,
        _ => 28,
    }
}

/// `digits` as a number when it is exactly `len` ASCII digits.
fn number(digits: &[u8], len: usize) -> Option<i64> {
    if digits.len() != len || !digits.iter().all(u8::is_ascii_digit) {
        return None;
    }
    digits
        .iter()
        .try_fold(0i64, |acc, d| Some(acc * 10 + i64::from(d - b'0')))
}

/// `(year, month, day)` of the first ten bytes, `YYYY-MM-DD`, when they are a real date.
fn parse_date(b: &[u8]) -> Option<(i64, i64, i64)> {
    let year = number(b.get(0..4)?, 4)?;
    let month = number(b.get(5..7)?, 2)?;
    let day = number(b.get(8..10)?, 2)?;
    let dashes = b.get(4) == Some(&b'-') && b.get(7) == Some(&b'-');
    let real = (1..=12).contains(&month) && (1..=days_in_month(year, month)).contains(&day);
    (dashes && real).then_some((year, month, day))
}

/// The seconds since midnight of `HH:MM:SS` (a leap second, 60, is accepted).
fn parse_clock(b: &[u8]) -> Option<i64> {
    let hour = number(b.get(0..2)?, 2)?;
    let minute = number(b.get(3..5)?, 2)?;
    let second = number(b.get(6..8)?, 2)?;
    let colons = b.get(2) == Some(&b':') && b.get(5) == Some(&b':');
    let real = hour <= 23 && minute <= 59 && second <= 60;
    (colons && real).then_some(hour * 3600 + minute * 60 + second)
}

/// What follows the clock once an optional fraction of a second (`.` and at least one digit) is
/// skipped.
fn skip_fraction(rest: &[u8]) -> Option<&[u8]> {
    match rest.split_first() {
        Some((b'.', digits)) => {
            let count = digits.iter().take_while(|c| c.is_ascii_digit()).count();
            digits.get(count..).filter(|_| count > 0)
        }
        _ => Some(rest),
    }
}

/// The seconds east of UTC that `Z`, `+HH:MM` or `-HH:MM` stands for.
fn parse_offset(rest: &[u8]) -> Option<i64> {
    match rest {
        [b'Z' | b'z'] => Some(0),
        [sign @ (b'+' | b'-'), h1, h2, b':', m1, m2] => {
            let hours = number(&[*h1, *h2], 2)?;
            let minutes = number(&[*m1, *m2], 2)?;
            if hours > 23 || minutes > 59 {
                return None;
            }
            let total = hours * 3600 + minutes * 60;
            Some(if *sign == b'-' { -total } else { total })
        }
        _ => None,
    }
}

/// The Unix seconds of an RFC 3339 timestamp (`2026-12-05T10:00:00+05:30`, `...Z`, with an
/// optional fraction). `None` when it is not one: a date alone, a missing offset, a month 13.
pub fn parse_rfc3339(text: &str) -> Option<i64> {
    let b = text.as_bytes();
    if b.len() < 20 || !text.is_ascii() {
        return None;
    }
    let (year, month, day) = parse_date(b)?;
    if !matches!(b.get(10), Some(b'T' | b't')) {
        return None;
    }
    let seconds = parse_clock(b.get(11..19)?)?;
    let offset = parse_offset(skip_fraction(b.get(19..)?)?)?;
    Some(days_from_civil(year, month, day) * 86_400 + seconds - offset)
}

/// Whether `text` is exactly a real calendar date, `YYYY-MM-DD`.
pub fn is_date(text: &str) -> bool {
    text.len() == 10 && parse_date(text.as_bytes()).is_some()
}

/// The offset of an RFC 3339 value in seconds east of UTC (`19800` for `...+05:30`); `None`
/// when the value is not RFC 3339 with an offset.
pub fn rfc3339_offset(text: &str) -> Option<i64> {
    let instant = parse_rfc3339(text)?;
    let b = text.as_bytes();
    let (year, month, day) = parse_date(b)?;
    let wall = days_from_civil(year, month, day) * 86_400 + parse_clock(b.get(11..19)?)?;
    Some(wall - instant)
}

/// The date and the time of day of a Unix instant in UTC, as `yyyy-mm-dd` and `hh:mm:ss`.
pub fn utc_date_time(unix: i64) -> (String, String) {
    let days = unix.div_euclid(86_400);
    let seconds = unix.rem_euclid(86_400);
    let shifted = days + 719_468;
    let era = shifted.div_euclid(146_097);
    let doe = shifted - era * 146_097;
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let day = doy - (153 * mp + 2) / 5 + 1;
    let month = if mp < 10 { mp + 3 } else { mp - 9 };
    let year = yoe + era * 400 + i64::from(month <= 2);
    (
        format!("{year:04}-{month:02}-{day:02}"),
        format!(
            "{:02}:{:02}:{:02}",
            seconds / 3600,
            seconds % 3600 / 60,
            seconds % 60
        ),
    )
}

/// The date and the time of day of an RFC 3339 value as written, in its own offset and without
/// the fraction: `("2026-12-05", "10:00:00")` for `2026-12-05T10:00:00+05:30`. `None` when the
/// value is not RFC 3339 with an offset.
pub fn wall_clock(text: &str) -> Option<(String, String)> {
    parse_rfc3339(text)?;
    Some((text.get(0..10)?.to_owned(), text.get(11..19)?.to_owned()))
}

#[cfg(test)]
mod tests {
    use super::{is_date, now_unix, parse_rfc3339, rfc3339_offset, utc_date_time, wall_clock};

    #[test]
    fn known_instants() {
        assert_eq!(parse_rfc3339("1970-01-01T00:00:00Z"), Some(0));
        assert_eq!(parse_rfc3339("2000-03-01T00:00:00Z"), Some(951_868_800));
        assert_eq!(parse_rfc3339("2026-12-02T10:02:37Z"), Some(1_796_205_757));
        assert_eq!(parse_rfc3339("1969-12-31T23:59:59Z"), Some(-1));
        assert_eq!(parse_rfc3339("2024-02-29T12:00:00Z"), Some(1_709_208_000));
    }

    #[test]
    fn offsets_and_fractions() {
        let utc = parse_rfc3339("2026-12-05T04:30:00Z");
        assert_eq!(parse_rfc3339("2026-12-05T10:00:00+05:30"), utc);
        assert_eq!(parse_rfc3339("2026-12-04T23:30:00-05:00"), utc);
        assert_eq!(parse_rfc3339("2026-12-05T04:30:00.987654Z"), utc);
        assert_eq!(parse_rfc3339("2026-12-05t04:30:00z"), utc);
    }

    #[test]
    fn what_is_not_rfc3339_is_none() {
        for text in [
            "",
            "2026-12-05",
            "2026-12-05T10:00:00",
            "2026-12-05T10:00",
            "2026-13-05T10:00:00Z",
            "2026-02-29T10:00:00Z",
            "2026-12-32T10:00:00Z",
            "2026-12-05T24:00:00Z",
            "2026-12-05T10:60:00Z",
            "2026-12-05 10:00:00Z",
            "2026-12-05T10:00:00+0530",
            "2026-12-05T10:00:00+24:00",
            "2026-12-05T10:00:00.Z",
            "2026-12-05T10:00:00Zjunk",
            "2026-12-05T10:00:00\u{e9}Z",
        ] {
            assert_eq!(parse_rfc3339(text), None, "{text:?}");
        }
    }

    #[test]
    fn the_clock_is_after_2026() {
        assert!(now_unix() > 1_790_000_000);
    }

    #[test]
    fn a_unix_instant_reads_back_as_a_utc_date_and_time() {
        let date_time = |text: &str| utc_date_time(parse_rfc3339(text).unwrap());
        assert_eq!(
            date_time("2026-12-05T10:00:00+05:30"),
            ("2026-12-05".to_owned(), "04:30:00".to_owned())
        );
        assert_eq!(
            date_time("2026-12-06T01:00:00+05:30"),
            ("2026-12-05".to_owned(), "19:30:00".to_owned())
        );
        assert_eq!(
            date_time("2024-02-29T23:59:59Z"),
            ("2024-02-29".to_owned(), "23:59:59".to_owned())
        );
        assert_eq!(
            date_time("2000-03-01T00:00:00Z"),
            ("2000-03-01".to_owned(), "00:00:00".to_owned())
        );
        assert_eq!(
            utc_date_time(-1),
            ("1969-12-31".to_owned(), "23:59:59".to_owned())
        );
    }

    #[test]
    fn the_wall_clock_is_taken_as_written() {
        assert_eq!(
            wall_clock("2026-12-05T10:00:00.5+05:30"),
            Some(("2026-12-05".to_owned(), "10:00:00".to_owned()))
        );
        assert_eq!(wall_clock("2026-12-05T10:00:00"), None);
    }

    #[test]
    fn dates_and_offsets_are_read_as_written() {
        assert!(is_date("2026-12-05") && is_date("2024-02-29"));
        for bad in [
            "2026-12-05T00:00:00Z",
            "2026-02-29",
            "2026-1-5",
            "20261205",
            "",
        ] {
            assert!(!is_date(bad), "{bad}");
        }
        assert_eq!(rfc3339_offset("2026-12-05T10:00:00+05:30"), Some(19_800));
        assert_eq!(rfc3339_offset("2026-12-05T10:00:00-04:00"), Some(-14_400));
        assert_eq!(rfc3339_offset("2026-12-05T10:00:00.5Z"), Some(0));
        assert_eq!(rfc3339_offset("2026-12-05T10:00:00"), None);
    }
}
