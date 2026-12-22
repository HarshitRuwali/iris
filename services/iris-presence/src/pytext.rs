//! Python's text conventions for the places the output shows them: `repr` of a string in an
//! error message, and `int()` of a command-line word.

pub use iris_core::text::{py_repr as repr, python_int as int};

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
