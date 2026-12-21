//! The clock and the two calendars: the room's day directories are UTC days, the report and
//! the alternate mode count local ones.

use std::time::{SystemTime, UNIX_EPOCH};

pub const DAY_MS: i64 = 86_400_000;

/// Unix milliseconds.
pub fn now_ms() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map_or(0, |d| i64::try_from(d.as_millis()).unwrap_or(i64::MAX))
}

fn date_text(year: i64, month: u32, day: u32) -> String {
    format!("{year:04}-{month:02}-{day:02}")
}

/// The UTC calendar day of a unix-ms timestamp, YYYY-MM-DD.
pub fn utc_day(ms: i64) -> String {
    let (year, month, day) = iris_core::date::civil_from_days(ms.div_euclid(DAY_MS));
    date_text(year, month, day)
}

/// A local calendar date.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Date {
    pub year: i64,
    pub month: u32,
    pub day: u32,
    /// The day of the year, 1 for 1 January.
    pub yday: u32,
}

/// The local date of a unix-second timestamp. UTC when the system cannot tell.
pub fn local_date(secs: i64) -> Date {
    let time: libc::time_t = secs;
    // SAFETY: an all-zero tm is a valid value (integers and a null zone pointer).
    let mut tm: libc::tm = unsafe { std::mem::zeroed() };
    // SAFETY: both pointers are to live locals, and localtime_r writes only into `tm`.
    let done = unsafe { libc::localtime_r(&time, &mut tm) };
    if done.is_null() {
        let (year, month, day) = iris_core::date::civil_from_days(secs.div_euclid(86_400));
        return Date {
            year,
            month,
            day,
            yday: 1,
        };
    }
    Date {
        year: i64::from(tm.tm_year) + 1900,
        month: tm.tm_mon.unsigned_abs() + 1,
        day: tm.tm_mday.unsigned_abs(),
        yday: tm.tm_yday.unsigned_abs() + 1,
    }
}

impl Date {
    pub fn iso(&self) -> String {
        date_text(self.year, self.month, self.day)
    }

    /// The date `back` days earlier, as YYYY-MM-DD.
    pub fn iso_days_before(&self, back: i64) -> String {
        let days = days_from_civil(self.year, self.month, self.day).saturating_sub(back);
        let (year, month, day) = iris_core::date::civil_from_days(days);
        date_text(year, month, day)
    }
}

/// The inverse of `civil_from_days` (Howard Hinnant's `days_from_civil`).
fn days_from_civil(year: i64, month: u32, day: u32) -> i64 {
    let year = year - i64::from(month <= 2);
    let era = year.div_euclid(400);
    let yoe = year.rem_euclid(400);
    let month = i64::from(month);
    let mp = if month > 2 { month - 3 } else { month + 9 };
    let doy = (153 * mp + 2) / 5 + i64::from(day) - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    era * 146_097 + doe - 719_468
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn days_and_dates_are_inverses() {
        for days in (-800..40_000).step_by(17) {
            let (year, month, day) = iris_core::date::civil_from_days(days);
            assert_eq!(days_from_civil(year, month, day), days);
        }
    }

    #[test]
    fn a_utc_day_turns_at_midnight() {
        assert_eq!(utc_day(DAY_MS - 1), "1970-01-01");
        assert_eq!(utc_day(DAY_MS), "1970-01-02");
    }
}
