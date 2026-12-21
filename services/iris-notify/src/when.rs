//! The local wall clock as the sources format and compare it.

use iris_host::clock::{civil_from_days, days_from_civil, local, Local};

const DAYS: [&str; 7] = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
const MONTHS: [&str; 12] = [
    "Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
];

/// `%a`.
pub fn day_name(weekday: u32) -> &'static str {
    DAYS.get(weekday as usize % 7).copied().unwrap_or_default()
}

/// `%a` of a day counted from 1970-01-01.
pub fn name_of(days: i64) -> &'static str {
    day_name((days + 3).rem_euclid(7) as u32)
}

/// `%a %d %b` of a day.
pub fn long_date(days: i64) -> String {
    let (_, month, day) = civil_from_days(days);
    let month = MONTHS.get(month as usize - 1).copied().unwrap_or_default();
    format!("{} {day:02} {month}", name_of(days))
}

/// `%Y-%m-%d` of a day.
pub fn iso_day(days: i64) -> String {
    let (year, month, day) = civil_from_days(days);
    format!("{year:04}-{month:02}-{day:02}")
}

/// `%G-W%V`: the ISO week, which belongs to the year of its Thursday.
pub fn iso_week(days: i64) -> String {
    let thursday = days - (days + 3).rem_euclid(7) + 3;
    let year = civil_from_days(thursday).0;
    let week = (thursday - days_from_civil(year, 1, 1)) / 7 + 1;
    format!("{year:04}-W{week:02}")
}

/// The wall clock at `epoch`.
pub fn at(epoch: f64) -> Local {
    local(epoch)
}

/// The seconds of the day at `epoch`, fraction included.
pub fn of_day(epoch: f64) -> f64 {
    let t = local(epoch);
    f64::from(t.hour * 3600 + t.minute * 60 + t.second) + (epoch - epoch.floor())
}

#[cfg(test)]
mod tests {
    use super::{iso_week, long_date, name_of};
    use iris_host::clock::days_from_civil;

    #[test]
    fn names_and_iso_weeks_are_strftimes() {
        let day = |y, m, d| days_from_civil(y, m, d);
        assert_eq!(name_of(day(2026, 12, 22)), "Tue");
        assert_eq!(long_date(day(2026, 1, 4)), "Sun 04 Jan");
        for (date, week) in [
            ((2026, 1, 1), "2026-W01"),
            ((2027, 1, 1), "2026-W53"),
            ((2025, 12, 29), "2026-W01"),
            ((2026, 12, 22), "2026-W52"),
        ] {
            assert_eq!(iso_week(day(date.0, date.1, date.2)), week);
        }
    }
}
