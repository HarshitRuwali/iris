//! Calendar dates from day counts, without a date library: the UTC date of a Unix time, for
//! file names and timestamps.

/// The proleptic Gregorian date `(year, month, day)` of `days` days after 1970-01-01
/// (Howard Hinnant's `civil_from_days`; negative `days` are dates before 1970).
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

#[cfg(test)]
mod tests {
    use super::*;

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
        assert_eq!(civil_from_days(0), (1970, 1, 1));
        assert_eq!(civil_from_days(-1), (1969, 12, 31));
        // 2100 is not a leap year, 2000 is
        assert_eq!(civil_from_days(47_541), (2100, 3, 1));
        assert_eq!(civil_from_days(11_016), (2000, 2, 29));
    }
}
