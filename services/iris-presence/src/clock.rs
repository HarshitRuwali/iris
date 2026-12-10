//! Local time without a date library: the C library's own `localtime_r` and `mktime`, which
//! read `TZ` and the system zone exactly as Python's `time` and `datetime` do, plus the
//! calendar arithmetic (days since 1970-01-01) the sunset and the `away --until` words need.

use std::time::{SystemTime, UNIX_EPOCH};

/// A local wall-clock moment.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Local {
    pub year: i32,
    pub month: u32,
    pub day: u32,
    pub hour: u32,
    pub minute: u32,
    pub second: u32,
    /// Monday is 0, as Python's `date.weekday()`.
    pub weekday: u32,
}

impl Local {
    /// The date as days since 1970-01-01.
    pub fn days(&self) -> i64 {
        days_from_civil(self.year, self.month, self.day)
    }

    /// `YYYY-MM-DD`, as `date.isoformat()`.
    pub fn iso_date(&self) -> String {
        format!("{:04}-{:02}-{:02}", self.year, self.month, self.day)
    }
}

/// The seconds since the epoch now.
pub fn system_now() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map_or(0.0, |d| d.as_secs_f64())
}

/// The local wall clock at `epoch` (seconds, the fraction is dropped).
pub fn local(epoch: f64) -> Local {
    let secs = epoch.floor() as libc::time_t;
    // SAFETY: `tm` is plain data, zeroed is a valid value, and `localtime_r` fills it from
    // the two pointers it is given, which are valid for the call.
    let tm = unsafe {
        let mut tm: libc::tm = std::mem::zeroed();
        libc::localtime_r(&secs, &mut tm);
        tm
    };
    Local {
        year: tm.tm_year + 1900,
        month: (tm.tm_mon + 1) as u32,
        day: tm.tm_mday as u32,
        hour: tm.tm_hour as u32,
        minute: tm.tm_min as u32,
        second: tm.tm_sec as u32,
        weekday: ((tm.tm_wday + 6) % 7) as u32,
    }
}

/// `mktime` for the wall-clock time, with DST forced on (`1`), off (`0`) or left to the C
/// library (`-1`).
fn mktime_with(
    (year, month, day): (i32, u32, u32),
    (hour, minute, second): (u32, u32, u32),
    isdst: i32,
) -> libc::time_t {
    // SAFETY: as in `local`; `mktime` reads and normalises the struct it is given.
    unsafe {
        let mut tm: libc::tm = std::mem::zeroed();
        tm.tm_year = year - 1900;
        tm.tm_mon = month as i32 - 1;
        tm.tm_mday = day as i32;
        tm.tm_hour = hour as i32;
        tm.tm_min = minute as i32;
        tm.tm_sec = second as i32;
        tm.tm_isdst = isdst;
        libc::mktime(&mut tm)
    }
}

/// The epoch seconds of a local wall-clock time (a naive `datetime.timestamp()`). A time the
/// clock shows twice (the hour a DST change repeats) is its first showing, as Python's `fold=0`.
pub fn mktime(year: i32, month: u32, day: u32, hour: u32, minute: u32, second: u32) -> f64 {
    let (date, time) = ((year, month, day), (hour, minute, second));
    let shows = |at: libc::time_t| {
        let wall = local(at as f64);
        (wall.year, wall.month, wall.day) == date && (wall.hour, wall.minute, wall.second) == time
    };
    let first = [0, 1]
        .into_iter()
        .map(|isdst| mktime_with(date, time, isdst))
        .filter(|at| shows(*at))
        .min();
    first.unwrap_or_else(|| mktime_with(date, time, -1)) as f64
}

/// Days since 1970-01-01 of a proleptic Gregorian date.
pub fn days_from_civil(year: i32, month: u32, day: u32) -> i64 {
    let y = i64::from(year) - i64::from(month <= 2);
    let era = y.div_euclid(400);
    let yoe = y - era * 400;
    let m = i64::from(month);
    let doy = (153 * (if m > 2 { m - 3 } else { m + 9 }) + 2) / 5 + i64::from(day) - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    era * 146_097 + doe - 719_468
}

/// The date of a day count since 1970-01-01, as (year, month, day).
pub fn civil_from_days(days: i64) -> (i32, u32, u32) {
    let z = days + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z - era * 146_097;
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let day = (doy - (153 * mp + 2) / 5 + 1) as u32;
    let month = if mp < 10 { mp + 3 } else { mp - 9 } as u32;
    let year = (yoe + era * 400 + i64::from(month <= 2)) as i32;
    (year, month, day)
}

/// Whether `day` exists in `month` of `year`.
pub fn valid_date(year: i32, month: u32, day: u32) -> bool {
    (1..=12).contains(&month)
        && day >= 1
        && (1..=9999).contains(&year)
        && civil_from_days(days_from_civil(year, month, day)) == (year, month, day)
}

/// The local midnight starting the day `days` since 1970-01-01.
pub fn midnight(days: i64) -> f64 {
    let (y, m, d) = civil_from_days(days);
    mktime(y, m, d, 0, 0, 0)
}

/// `HH:MM:SS` of the local time now, the stamp of a log line.
pub fn stamp() -> String {
    let t = local(system_now());
    format!("{:02}:{:02}:{:02}", t.hour, t.minute, t.second)
}

/// `YYYY-MM-DD HH:MM` of a local time, `never` for none or zero.
pub fn fmt_ts(epoch: Option<f64>) -> String {
    match epoch {
        Some(e) if e != 0.0 => {
            let t = local(e);
            format!("{} {:02}:{:02}", t.iso_date(), t.hour, t.minute)
        }
        _ => "never".to_owned(),
    }
}

/// `HH:MM` of a local time.
pub fn fmt_hm(epoch: f64) -> String {
    let t = local(epoch);
    format!("{:02}:{:02}", t.hour, t.minute)
}

/// A span as `XhYYm` or `Ym`, never negative.
pub fn fmt_age(seconds: f64) -> String {
    let secs = if seconds.is_finite() {
        seconds.trunc().max(0.0) as i64
    } else {
        0
    };
    let (hours, minutes) = ((secs / 60) / 60, (secs / 60) % 60);
    if hours > 0 {
        format!("{hours}h{minutes:02}m")
    } else {
        format!("{minutes}m")
    }
}

#[cfg(test)]
mod tests {
    use super::{civil_from_days, days_from_civil, fmt_age, fmt_ts, local, mktime, valid_date};

    #[test]
    fn days_and_dates_round_trip_across_the_calendar() {
        assert_eq!(days_from_civil(1970, 1, 1), 0);
        assert_eq!(days_from_civil(2000, 1, 1), 10_957);
        for days in (-800_000..800_000).step_by(37) {
            let (y, m, d) = civil_from_days(days);
            assert_eq!(days_from_civil(y, m, d), days);
        }
    }

    #[test]
    fn dates_that_do_not_exist_are_refused() {
        assert!(valid_date(2024, 2, 29) && !valid_date(2026, 2, 29));
        assert!(!valid_date(2026, 13, 1) && !valid_date(2026, 4, 31) && !valid_date(0, 1, 1));
    }

    #[test]
    fn the_local_clock_reads_back_what_mktime_was_given() {
        let t = local(mktime(2026, 11, 27, 12, 30, 15));
        assert_eq!(
            (t.year, t.month, t.day, t.hour, t.minute, t.second),
            (2026, 11, 27, 12, 30, 15)
        );
        assert_eq!(t.weekday, 4); // a Friday
        assert_eq!(
            fmt_ts(Some(mktime(2026, 11, 27, 12, 30, 0))),
            "2026-11-27 12:30"
        );
    }

    #[test]
    fn an_unset_or_zero_time_is_never() {
        assert_eq!(
            (fmt_ts(None), fmt_ts(Some(0.0))),
            ("never".to_owned(), "never".to_owned())
        );
    }

    #[test]
    fn ages_are_hours_and_minutes_and_never_negative() {
        for (secs, want) in [
            (0.0, "0m"),
            (59.9, "0m"),
            (3600.0, "1h00m"),
            (10_860.0, "3h01m"),
            (-5.0, "0m"),
        ] {
            assert_eq!(fmt_age(secs), want, "{secs}");
        }
    }
}
