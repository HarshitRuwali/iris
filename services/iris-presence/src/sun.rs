//! Sunrise and sunset, and whether it is dark. Wikipedia's "Sunrise equation", good to about a
//! minute, with the clock fallback when there is no place or the sun does not rise or set.

use crate::clock::{days_from_civil, local};

/// The epoch second of 2000-01-01 12:00 UTC, the day count's origin.
const J2000_EPOCH: f64 = 946_728_000.0;
/// Days from 1970-01-01 to 2000-01-01.
const J2000_DAYS: i64 = 10_957;
/// Without a place: dark from 18:00 to 06:30 by the local clock, in seconds of the day.
const FALLBACK_DARK_FROM: f64 = 18.0 * 3600.0;
const FALLBACK_DARK_UNTIL: f64 = 6.5 * 3600.0;

/// (sunrise, sunset) as epoch seconds for the solar day `day` (days since 1970-01-01) at
/// `lat`, `lon` (east positive), or `None` when the sun does not rise or set.
pub fn sun_times(day: i64, lat: f64, lon: f64) -> Option<(f64, f64)> {
    let n = (day - J2000_DAYS) as f64;
    let mean_j = n - lon / 360.0;
    let anomaly = ((357.5291 + 0.98560028 * mean_j).rem_euclid(360.0)).to_radians();
    let centre =
        1.9148 * anomaly.sin() + 0.02 * (2.0 * anomaly).sin() + 0.0003 * (3.0 * anomaly).sin();
    let ecl = ((anomaly.to_degrees() + centre + 180.0 + 102.9372).rem_euclid(360.0)).to_radians();
    let transit = mean_j + 0.0053 * anomaly.sin() - 0.0069 * (2.0 * ecl).sin();
    let sin_dec = ecl.sin() * 23.4397_f64.to_radians().sin();
    let cos_dec = (1.0 - sin_dec * sin_dec).sqrt();
    let lat_r = lat.to_radians();
    let cos_h = ((-0.833_f64).to_radians().sin() - lat_r.sin() * sin_dec) / (lat_r.cos() * cos_dec);
    if cos_h.abs() > 1.0 {
        return None;
    }
    let half = cos_h.acos().to_degrees() / 360.0;
    Some((
        J2000_EPOCH + (transit - half) * 86_400.0,
        J2000_EPOCH + (transit + half) * 86_400.0,
    ))
}

/// The solar day (days since 1970-01-01) of `epoch` at longitude `lon`: the UTC moment shifted
/// by the longitude's hours.
fn solar_day(epoch: f64, lon: f64) -> i64 {
    ((epoch + lon / 15.0 * 3600.0) / 86_400.0).floor() as i64
}

/// True after sunset and before sunrise at `latlon` at `epoch`; without a place (or in polar
/// day or night) 18:00 to 06:30 by the local clock.
pub fn is_dark(epoch: f64, latlon: Option<(f64, f64)>) -> bool {
    if let Some((lat, lon)) = latlon {
        if let Some((rise, set)) = sun_times(solar_day(epoch, lon), lat, lon) {
            return epoch < rise || epoch > set;
        }
    }
    let t = local(epoch);
    let clock = f64::from(t.hour * 3600 + t.minute * 60 + t.second) + epoch.rem_euclid(1.0);
    clock >= FALLBACK_DARK_FROM || clock < FALLBACK_DARK_UNTIL
}

/// The date `year-month-day` as days since 1970-01-01, for callers that hold a calendar date.
pub fn day_of(year: i32, month: u32, day: u32) -> i64 {
    days_from_civil(year, month, day)
}

#[cfg(test)]
mod tests {
    use super::{day_of, is_dark, sun_times};
    use crate::clock::mktime;

    /// An epoch for a UTC wall clock of 2026-11-27 (the tests that need a zone use an offset).
    fn utc(hour: i64, minute: i64, offset_hours: i64) -> f64 {
        (day_of(2026, 11, 27) * 86_400 + (hour - offset_hours) * 3600 + minute * 60) as f64
    }

    #[test]
    fn equator_equinox() {
        let (rise, set) = sun_times(day_of(2026, 3, 20), 0.0, 0.0).unwrap();
        let mid = (rise + set) / 2.0;
        let noon = (mid / 86_400.0).floor() * 86_400.0 + 12.0 * 3600.0;
        assert!((mid - noon).abs() < 15.0 * 60.0);
        assert!((set - rise) > 12.0 * 3600.0 && (set - rise) < 12.2 * 3600.0);
    }

    #[test]
    fn polar_night_has_no_times() {
        assert!(sun_times(day_of(2026, 12, 21), 80.0, 0.0).is_none());
    }

    #[test]
    fn nairobi_in_november() {
        // UTC+3: sunrise 06:14 and sunset 18:25 local
        let place = Some((-1.29, 36.82));
        for (hour, minute, dark) in [
            (5, 30, true),
            (6, 45, false),
            (18, 0, false),
            (19, 0, true),
            (23, 0, true),
        ] {
            assert_eq!(
                is_dark(utc(hour, minute, 3), place),
                dark,
                "{hour:02}:{minute:02}"
            );
        }
    }

    #[test]
    fn greenwich_sets_earlier_than_nairobi() {
        let place = Some((51.48, 0.0));
        assert!(!is_dark(utc(15, 30, 0), place));
        assert!(is_dark(utc(16, 30, 0), place));
    }

    #[test]
    fn the_solar_day_follows_the_longitude_not_the_utc_date() {
        let place = Some((37.77, -122.42)); // 20:00 PST is 04:00 UTC the next day, and dark
        assert!(is_dark(utc(20, 0, -8), place));
        assert!(!is_dark(utc(12, 0, -8), place));
    }

    #[test]
    fn without_a_place_the_clock_decides() {
        let at = |h, m| is_dark(mktime(2026, 11, 27, h, m, 0), None);
        let rows = [
            (17, 59, false),
            (18, 0, true),
            (23, 0, true),
            (6, 29, true),
            (6, 30, false),
        ];
        for (h, m, dark) in rows {
            assert_eq!(at(h, m), dark, "{h:02}:{m:02}");
        }
    }

    #[test]
    fn the_solar_day_of_a_far_east_place_is_the_next_utc_date() {
        // Auckland (UTC+13 in summer): sunrise 06:00 local on 28 November is 17:00 UTC on the 27th
        let place = Some((-36.85, 174.76));
        let at = |h: i64, m: i64| (day_of(2026, 11, 27) * 86_400 + h * 3600 + m * 60) as f64;
        assert!(!is_dark(at(17, 30), place));
        assert!(is_dark(at(16, 0), place));
    }

    #[test]
    fn polar_day_falls_back_to_the_clock() {
        let noon = mktime(2026, 12, 21, 12, 0, 0);
        assert!(!is_dark(noon, Some((80.0, 0.0))));
        let night = mktime(2026, 12, 21, 23, 0, 0);
        assert!(is_dark(night, Some((80.0, 0.0))));
    }
}
