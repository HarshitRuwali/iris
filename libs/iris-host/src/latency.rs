//! The relay's `latency:` journal lines and the percentiles `iris-latency` reports from them
//! (the parsing and arithmetic of `iris_latency.py`).

use std::collections::BTreeMap;

/// The answer path and the first-audio time of one line, `None` for another line.
pub fn parse_line(line: &str) -> Option<(String, Option<f64>)> {
    let body = line.match_indices("latency: ").find_map(|(at, mark)| {
        let before = line.get(..at)?.chars().next_back();
        let in_word = before.is_some_and(|c| c.is_alphanumeric() || c == '_');
        (!in_word).then(|| line.get(at + mark.len()..)).flatten()
    })?;
    let mut path = None;
    let mut first_audio = None;
    for word in body.split_whitespace() {
        let Some((key, value)) = word.split_once('=') else {
            continue;
        };
        // `(\w+)=`: the key is the run of word characters just before the `=`.
        let start = key
            .rfind(|c: char| !(c.is_alphanumeric() || c == '_'))
            .map_or(0, |i| i + key[i..].chars().next().map_or(1, char::len_utf8));
        match &key[start..] {
            "path" if !value.is_empty() => path = Some(value.to_owned()),
            "first_audio" => {
                if let Some(n) = value.parse::<f64>().ok().filter(|n| n.is_finite()) {
                    first_audio = Some(n);
                }
            }
            _ => {}
        }
    }
    let path = path.unwrap_or_else(|| {
        if body.starts_with("local") {
            "local".to_owned()
        } else {
            "unknown".to_owned()
        }
    });
    Some((path, first_audio))
}

/// The `p` (0 to 1) percentile by linear interpolation; `None` for no values.
pub fn percentile(values: &[f64], p: f64) -> Option<f64> {
    let mut ordered = values.to_vec();
    ordered.sort_by(f64::total_cmp);
    let at = (ordered.len().checked_sub(1)?) as f64 * p;
    let low = at as usize;
    let high = (low + 1).min(ordered.len() - 1);
    Some(ordered[low] + (ordered[high] - ordered[low]) * (at - low as f64))
}

/// `{path: (count, p50, p95)}` of first-audio over `lines`, paths with no time left out. The
/// count is of the path's lines, with a time or without.
pub fn first_audio_by_path<'a>(
    lines: impl IntoIterator<Item = &'a str>,
) -> BTreeMap<String, (usize, f64, f64)> {
    let mut groups: BTreeMap<String, (usize, Vec<f64>)> = BTreeMap::new();
    for (path, value) in lines.into_iter().filter_map(parse_line) {
        let group = groups.entry(path).or_default();
        group.0 += 1;
        group.1.extend(value);
    }
    groups
        .into_iter()
        .filter(|(path, _)| path != "all")
        .filter_map(|(path, (count, values))| {
            let p50 = percentile(&values, 0.5)?;
            let p95 = percentile(&values, 0.95)?;
            Some((path, (count, p50, p95)))
        })
        .collect()
}

#[cfg(test)]
mod tests {
    use super::{first_audio_by_path, parse_line, percentile};

    #[test]
    fn a_line_gives_its_path_and_time_and_a_dash_is_no_time() {
        assert_eq!(
            parse_line("x latency: first_audio=1.50 path=fast"),
            Some(("fast".to_owned(), Some(1.5)))
        );
        assert_eq!(
            parse_line("latency: local first_audio=-"),
            Some(("local".to_owned(), None))
        );
        assert_eq!(
            parse_line("latency: first_audio=nan"),
            Some(("unknown".to_owned(), None))
        );
        assert_eq!(parse_line("sublatency: first_audio=1"), None);
    }

    #[test]
    fn percentiles_interpolate_and_a_path_with_no_time_is_left_out() {
        assert_eq!(percentile(&[4.0, 1.0, 2.0, 3.0], 0.5), Some(2.5));
        assert_eq!(percentile(&[], 0.5), None);
        let found = first_audio_by_path([
            "latency: first_audio=1.0 path=fast",
            "latency: first_audio=- path=fast",
            "latency: first_audio=- path=hermes",
        ]);
        assert_eq!(found.len(), 1);
        assert_eq!(found["fast"], (2, 1.0, 1.0));
    }
}
