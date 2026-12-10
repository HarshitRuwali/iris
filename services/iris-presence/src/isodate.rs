//! `datetime.fromisoformat` for what `iris-presence away --until` is given: a date, optionally
//! one separator character and a time, optionally a zone, as epoch seconds. A time without a
//! zone is local time.
//!
//! Dates: `YYYY-MM-DD`, `YYYYMMDD`, ISO weeks `YYYY-Www[-D]` and `YYYYWww[D]`. Times: `HH`,
//! `HH:MM`, `HH:MM:SS`, the same without colons, and a fraction of a second (`.` or `,`, up to
//! six digits kept) after the seconds; `24:00` is midnight of the next day. Zones: `Z`, `+HH`,
//! `+HH:MM`, `+HHMM` and with seconds.

use crate::clock::{civil_from_days, days_from_civil, mktime, valid_date};

/// `n` ASCII digits as a number, nothing else.
fn digits(text: &str, n: usize) -> Option<u32> {
    if text.len() == n && text.bytes().all(|b| b.is_ascii_digit()) {
        text.parse().ok()
    } else {
        None
    }
}

/// The day (days since 1970-01-01) of ISO week `week`, weekday `day` (1 is Monday) of `year`.
fn week_day(year: i32, week: u32, day: u32) -> Option<i64> {
    if !(1..=53).contains(&week) || !(1..=7).contains(&day) {
        return None;
    }
    let jan4 = days_from_civil(year, 1, 4);
    let monday = jan4 - (jan4 + 3).rem_euclid(7);
    let found = monday + i64::from(week - 1) * 7 + i64::from(day - 1);
    let thursday = found - (found + 3).rem_euclid(7) + 3;
    (civil_from_days(thursday).0 == year).then_some(found)
}

/// An ISO week date after the year (`-Www[-D]` or `Www[D]`) as days since 1970-01-01, and the
/// rest; `None` when `rest` is not one.
fn week_date(year: i32, rest: &str) -> Option<(i64, &str)> {
    let dashed = rest.starts_with('-');
    let w = rest.strip_prefix("-W").or_else(|| rest.strip_prefix('W'))?;
    let week = digits(w.get(..2)?, 2)?;
    let after = &w[2..];
    let day_text = if dashed {
        after.strip_prefix('-')
    } else {
        Some(after)
    };
    let given = day_text.and_then(|d| d.get(..1)).and_then(|d| digits(d, 1));
    match (given, day_text) {
        (Some(day), Some(more)) => Some((week_day(year, week, day)?, &more[1..])),
        _ => Some((week_day(year, week, 1)?, after)),
    }
}

/// A calendar date after the year (`-MM-DD` or `MMDD`) as days since 1970-01-01, and the rest.
fn month_date(year: i32, rest: &str) -> Option<(i64, &str)> {
    let (month, day, tail) = match rest.strip_prefix('-') {
        Some(d) if d.as_bytes().get(2) == Some(&b'-') => (
            digits(d.get(..2)?, 2)?,
            digits(d.get(3..5)?, 2)?,
            d.get(5..)?,
        ),
        Some(_) => return None,
        None => (
            digits(rest.get(..2)?, 2)?,
            digits(rest.get(2..4)?, 2)?,
            rest.get(4..)?,
        ),
    };
    valid_date(year, month, day).then(|| (days_from_civil(year, month, day), tail))
}

/// The date at the start of `text` as days since 1970-01-01, and the rest.
fn date(text: &str) -> Option<(i64, &str)> {
    let year = i32::try_from(digits(text.get(..4)?, 4)?).ok()?;
    let rest = &text[4..];
    week_date(year, rest).or_else(|| month_date(year, rest))
}

/// The offset of `Z` or `+HH[:MM[:SS]]` in seconds; `Some(None)` for no zone, `None` for a zone
/// that cannot be read.
fn zone_offset(zone: &str) -> Option<Option<i64>> {
    let sign = match zone.bytes().next() {
        None => return Some(None),
        Some(b'Z') if zone.len() == 1 => return Some(Some(0)),
        Some(b'+') => 1,
        Some(b'-') => -1,
        _ => return None,
    };
    let body = zone[1..].replace(':', "");
    if !body.bytes().all(|b| b.is_ascii_digit()) || ![2, 4, 6].contains(&body.len()) {
        return None;
    }
    let part = |i: usize| {
        body.get(i..i + 2)
            .map_or(Some(0), |s| s.parse::<i64>().ok())
    };
    let (h, m, s) = (part(0)?, part(2)?, part(4)?);
    (h <= 23 && m <= 59 && s <= 59).then_some(Some(sign * (h * 3600 + m * 60 + s)))
}

/// The fields of a time text: two digits each, separated by colons or not.
fn time_parts(hms: &str) -> Vec<&str> {
    if hms.contains(':') {
        return hms.split(':').collect();
    }
    (0..hms.len())
        .step_by(2)
        .map(|i| hms.get(i..(i + 2).min(hms.len())).unwrap_or(""))
        .collect()
}

/// The fraction of a second after `.` or `,`: one digit or more, six kept.
fn fraction(digits_after_point: &str) -> Option<f64> {
    let all_digits = digits_after_point.bytes().all(|b| b.is_ascii_digit());
    if digits_after_point.is_empty() || !all_digits {
        return None;
    }
    format!(
        "0.{}",
        &digits_after_point[..digits_after_point.len().min(6)]
    )
    .parse()
    .ok()
}

/// The hour, minute, second and fraction of a time text.
fn clock(time: &str) -> Option<([u32; 3], f64)> {
    let (hms, point) = match time.split_once(['.', ',']) {
        Some((hms, point)) => (hms, Some(point)),
        None => (time, None),
    };
    let parts = time_parts(hms);
    if parts.is_empty() || parts.len() > 3 || (point.is_some() && parts.len() != 3) {
        return None;
    }
    let mut hms = [0u32; 3];
    for (slot, part) in hms.iter_mut().zip(&parts) {
        *slot = digits(part, 2)?;
    }
    let sub = point.map_or(Some(0.0), fraction)?;
    let midnight = hms == [24, 0, 0] && sub == 0.0;
    (midnight || (hms[0] <= 23 && hms[1] <= 59 && hms[2] <= 59)).then_some((hms, sub))
}

/// `text` as epoch seconds, `None` where `datetime.fromisoformat` raises.
pub fn timestamp(text: &str) -> Option<f64> {
    let (day, rest) = date(text)?;
    let mut chars = rest.chars();
    let (hms, sub, offset) = if chars.next().is_some() {
        let time = chars.as_str();
        let zone_at = time
            .char_indices()
            .skip(2)
            .find(|(_, c)| matches!(c, 'Z' | '+' | '-'))
            .map(|(i, _)| i);
        let (time, zone) = zone_at.map_or((time, ""), |at| time.split_at(at));
        let (hms, sub) = clock(time)?;
        (hms, sub, zone_offset(zone)?)
    } else {
        ([0, 0, 0], 0.0, None)
    };
    let seconds = match offset {
        None => {
            let (y, m, d) = civil_from_days(day);
            mktime(y, m, d, hms[0], hms[1], hms[2])
        }
        Some(off) => (day * 86_400 + i64::from(hms[0] * 3600 + hms[1] * 60 + hms[2]) - off) as f64,
    };
    Some(seconds + sub)
}

#[cfg(test)]
mod tests {
    use super::timestamp;
    use crate::clock::mktime;

    #[test]
    fn what_python_reads_is_read_to_the_same_second() {
        let local = |d: u32, h, m, s| mktime(2026, 12, d, h, m, s);
        let rows = [
            ("2026-12-05", local(5, 0, 0, 0)),
            ("20261205", local(5, 0, 0, 0)),
            ("2026-12-05 18", local(5, 18, 0, 0)),
            ("2026-12-05 18:30", local(5, 18, 30, 0)),
            ("2026-12-05 1830", local(5, 18, 30, 0)),
            ("2026-12-05T18:30", local(5, 18, 30, 0)),
            ("2026-12-05 18:30:15", local(5, 18, 30, 15)),
            ("2026-12-05 18:30:15.5", local(5, 18, 30, 15) + 0.5),
            ("2026-12-05 18:30:15,5", local(5, 18, 30, 15) + 0.5),
            ("2026-12-05 24:00", local(6, 0, 0, 0)),
            ("2026-12-05 18:30Z", 1_796_495_400.0),
            ("2026-12-05 18:30+05:30", 1_796_475_600.0),
            ("2026-12-05 18:30-0530", 1_796_515_200.0),
            ("2026-W49-5", local(4, 0, 0, 0)),
            ("2026-W53-1", mktime(2026, 12, 28, 0, 0, 0)),
            ("2026W495", local(4, 0, 0, 0)),
        ];
        for (text, want) in rows {
            assert_eq!(timestamp(text), Some(want), "{text:?}");
        }
    }

    #[test]
    fn what_python_refuses_is_refused() {
        let bad = [
            "",
            "someday",
            "2026-13-01",
            "2026-02-30",
            "2026-12-05 25:00",
            "2026-12-05 18:3",
            "2026-12-05 18:30+25:00",
            "12-05",
            "2026-12-05 ",
            "2026-12-05 18:30:15.",
            "2026-12-05 18:30 ",
            "2026-1205",
            "2026-12-05 24:01",
            "2026-W54-1",
            "2027-W53-1",
        ];
        for text in bad {
            assert_eq!(timestamp(text), None, "{text:?}");
        }
    }
}
