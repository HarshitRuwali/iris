//! A local time the clock shows twice, or not at all, as Python's `datetime.timestamp()` reads it.
//! One test and one process: it sets `TZ`, which the other tests must not see.

use iris_presence::isodate::timestamp;

#[test]
fn a_repeated_hour_is_its_first_showing_and_a_skipped_one_the_offset_before() {
    // At 02:00 BST on 2027-10-31 the UK clocks go back (01:00 to 01:59 shows twice), at 01:00 GMT
    // on 2027-03-28 they go forward. The C library reads the named zone from the zone database;
    // a host without one has nothing to check.
    if !std::path::Path::new("/usr/share/zoneinfo/Europe/London").exists() {
        eprintln!("no zone database: skipped");
        return;
    }
    std::env::set_var("TZ", "Europe/London");
    let at = |text: &str| timestamp(text).unwrap();
    // 00:30 UTC is 01:30 BST, the first showing; 01:30 UTC would be the second. This is the
    // first conversion in the process: the C library guesses from the one before it.
    assert_eq!(at("2027-10-31 01:30"), 1_824_942_600.0);
    assert_eq!(at("2027-10-31 00:59:59"), 1_824_940_799.0);
    assert_eq!(at("2027-10-31 01:00"), 1_824_940_800.0);
    assert_eq!(at("2027-10-31 01:30"), 1_824_942_600.0);
    assert_eq!(at("2027-10-31 02:00"), 1_824_948_000.0);
    // 01:30 on 2027-03-28 never shows; Python reads it with the offset before the change.
    assert_eq!(at("2027-03-28 00:59:59"), 1_806_195_599.0);
    assert_eq!(at("2027-03-28 01:30"), 1_806_197_400.0);
    assert_eq!(at("2027-03-28 02:00"), 1_806_195_600.0);
}
