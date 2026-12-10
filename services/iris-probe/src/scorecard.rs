//! The short scorecard posted to Matrix after a run.

use crate::history::{Change, Run, Status};

/// The longest scorecard.
pub const MAX_CHARS: usize = 600;
/// The longest reason kept for one failed case.
const REASON_CHARS: usize = 70;

fn clip(text: &str, max: usize) -> String {
    let flat = text.split_whitespace().collect::<Vec<_>>().join(" ");
    if flat.chars().count() <= max {
        return flat;
    }
    let cut: String = flat.chars().take(max.saturating_sub(3)).collect();
    format!("{cut}...")
}

/// The median first reply of the cases that had one.
pub fn p50(run: &Run) -> Option<f64> {
    let mut times: Vec<f64> = run.cases.iter().filter_map(|c| c.first_s).collect();
    if times.is_empty() {
        return None;
    }
    times.sort_by(f64::total_cmp);
    let mid = times.len() / 2;
    Some(if times.len() % 2 == 1 {
        times[mid]
    } else {
        (times[mid - 1] + times[mid]) / 2.0
    })
}

/// Add `items` to `text` as `"<label> a, b."` while they fit in `room` characters; the rest
/// are counted as `+N more`.
fn list(label: &str, items: &[String], room: usize) -> String {
    let mut kept: Vec<&str> = Vec::new();
    let mut used = label.len() + 2;
    for item in items {
        let more = items.len() - kept.len() - 1;
        let reserve = if more > 0 { 12 } else { 0 };
        if used + item.chars().count() + 2 + reserve > room && !kept.is_empty() {
            break;
        }
        used += item.chars().count() + 2;
        kept.push(item);
    }
    let mut out = format!("{label} {}", kept.join(", "));
    if kept.len() < items.len() {
        out.push_str(&format!(" +{} more", items.len() - kept.len()));
    }
    out.push('.');
    out
}

/// The scorecard for `run`, which `changes` compares with the last time. At most
/// [`MAX_CHARS`] characters.
pub fn format(run: &Run, changes: &[Change]) -> String {
    let passed = run.count(Status::Pass);
    let ran = passed + run.count(Status::Fail);
    let skipped = run.count(Status::Skipped);
    let mut head = format!("Iris scorecard: {passed}/{ran} pass");
    if skipped > 0 {
        head.push_str(&format!(", {skipped} skipped"));
    }
    if let Some(p) = p50(run) {
        head.push_str(&format!(", first reply p50 {p:.1} s"));
    }
    head.push('.');
    let failed: Vec<String> = run
        .cases
        .iter()
        .filter(|c| c.status == Status::Fail)
        .map(|c| match c.reasons.first() {
            Some(why) => format!("{} ({})", c.id, clip(why, REASON_CHARS)),
            None => c.id.clone(),
        })
        .collect();
    let regressed: Vec<String> = changes
        .iter()
        .filter_map(|c| match c {
            Change::Regressed(id) => Some(id.clone()),
            Change::Slower(..) => None,
        })
        .collect();
    let slower: Vec<String> = changes
        .iter()
        .filter_map(|c| match c {
            Change::Slower(id, was, is) => Some(format!("{id} ({was:.1} s to {is:.1} s)")),
            Change::Regressed(_) => None,
        })
        .collect();
    let mut text = head;
    // Regressions come first: they are what changed. Failures get the most room.
    for (label, items, share) in [
        ("Failed:", &failed, 330),
        ("Regressed:", &regressed, 110),
        ("Slower:", &slower, 110),
    ] {
        if items.is_empty() {
            continue;
        }
        let room = share.min(MAX_CHARS.saturating_sub(text.chars().count() + 1));
        text.push(' ');
        text.push_str(&list(label, items, room));
    }
    if text.chars().count() > MAX_CHARS {
        text = clip(&text, MAX_CHARS);
    }
    text
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::history::CaseResult;

    fn case(id: &str, status: Status, first_s: Option<f64>, why: &str) -> CaseResult {
        CaseResult {
            id: id.to_owned(),
            driver: "matrix".to_owned(),
            status,
            first_s,
            messages: 1,
            edits: 0,
            tools: 0,
            reasons: if why.is_empty() {
                Vec::new()
            } else {
                vec![why.to_owned()]
            },
            reply: None,
        }
    }

    fn run(cases: Vec<CaseResult>) -> Run {
        Run {
            at: 0,
            version: "0.1.0".to_owned(),
            cases,
        }
    }

    #[test]
    fn a_clean_run_is_one_short_line() {
        let r = run(vec![
            case("a", Status::Pass, Some(2.0), ""),
            case("b", Status::Pass, Some(4.0), ""),
            case("c", Status::Pass, Some(9.0), ""),
        ]);
        assert_eq!(
            format(&r, &[]),
            "Iris scorecard: 3/3 pass, first reply p50 4.0 s."
        );
    }

    #[test]
    fn failures_regressions_and_skips_are_named() {
        let r = run(vec![
            case("time", Status::Pass, Some(2.0), ""),
            case(
                "calendar-today",
                Status::Fail,
                Some(10.4),
                "reply said \"not set up\"",
            ),
            case("music", Status::Skipped, None, "spool busy"),
        ]);
        let text = format(
            &r,
            &[
                Change::Regressed("calendar-today".to_owned()),
                Change::Slower("time".to_owned(), 2.0, 8.0),
            ],
        );
        assert_eq!(
            text,
            "Iris scorecard: 1/2 pass, 1 skipped, first reply p50 6.2 s. \
             Failed: calendar-today (reply said \"not set up\"). \
             Regressed: calendar-today. Slower: time (2.0 s to 8.0 s)."
        );
    }

    #[test]
    fn the_median_of_an_even_count_is_the_middle_pair() {
        let r = run(vec![
            case("a", Status::Pass, Some(1.0), ""),
            case("b", Status::Pass, Some(2.0), ""),
            case("c", Status::Pass, Some(3.0), ""),
            case("d", Status::Pass, Some(10.0), ""),
        ]);
        assert_eq!(p50(&r), Some(2.5));
        assert_eq!(p50(&run(vec![])), None);
    }

    #[test]
    fn one_enormous_case_id_still_fits_the_cap() {
        let id = "x".repeat(900);
        let r = run(vec![case(&id, Status::Fail, Some(1.0), "why")]);
        let text = format(&r, &[Change::Regressed(id)]);
        assert!(
            text.chars().count() <= MAX_CHARS,
            "{}",
            text.chars().count()
        );
        assert!(text.ends_with("..."));
    }

    #[test]
    fn a_long_scorecard_is_capped_and_says_how_many_are_left_out() {
        let cases: Vec<CaseResult> = (0..40)
            .map(|i| {
                case(
                    &format!("case-number-{i}"),
                    Status::Fail,
                    Some(1.0),
                    "reply said something quite long and tedious about why it went wrong today",
                )
            })
            .collect();
        let changes: Vec<Change> = (0..40)
            .map(|i| Change::Regressed(format!("case-number-{i}")))
            .collect();
        let text = format(&run(cases), &changes);
        assert!(
            text.chars().count() <= MAX_CHARS,
            "{}",
            text.chars().count()
        );
        assert!(text.contains(" more"), "{text}");
        assert!(text.starts_with("Iris scorecard: 0/40 pass"));
    }
}
