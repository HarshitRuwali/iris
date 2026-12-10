//! Python's text conventions for the places the output shows them: `repr` of a string in an
//! error message, and `int()` of a command-line word.

use iris_core::text::trim;

pub use iris_core::text::py_repr as repr;

/// Python's `int(text)` for a whole number: surrounding white space, a sign, digits with a
/// single underscore allowed between two digits. `None` where Python raises.
pub fn int(text: &str) -> Option<i64> {
    let text = trim(text);
    let digits = text.strip_prefix(['+', '-']).unwrap_or(text);
    let chars: Vec<char> = digits.chars().collect();
    let between = |i: usize| {
        i > 0 && chars[i - 1].is_ascii_digit() && chars.get(i + 1).is_some_and(char::is_ascii_digit)
    };
    let shaped = !chars.is_empty()
        && chars
            .iter()
            .enumerate()
            .all(|(i, c)| c.is_ascii_digit() || (*c == '_' && between(i)));
    if !shaped {
        return None;
    }
    let cleaned: String = text.chars().filter(|c| *c != '_').collect();
    cleaned.parse().ok()
}

#[cfg(test)]
mod tests {
    use super::int;

    #[test]
    fn int_is_pythons_for_whole_numbers() {
        let good = [("7", 7), (" +7 ", 7), ("-1", -1), ("1_0", 10), ("007", 7)];
        for (text, want) in good {
            assert_eq!(int(text), Some(want), "{text:?}");
        }
        for bad in ["", "x", "1_", "_1", "1__0", "1.5", "+", "--1", "1 2"] {
            assert_eq!(int(bad), None, "{bad:?}");
        }
    }
}
