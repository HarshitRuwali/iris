//! Exhaustive enumeration for the invariant checks (`docs/invariants.md`): every sequence of up
//! to `n` items from a small alphabet, in a fixed order.
//!
//! A check that holds for every sequence up to a bound is stronger than one that holds for a
//! sample, and it needs no dependency. The alphabets are picked by the caller to hit the classes
//! of input that matter to the code under test (a name, a filler word, a separator, a character
//! that lower-cases to two), so a short bound still covers every way those classes can combine.
//! Standard library only, like the rest of the crate.

/// Every sequence of `0..=max_len` items of `alphabet`, shortest first and in alphabet order
/// within a length. There are `sum(k^i for i in 0..=max_len)` of them for `k` items, so keep
/// `k^max_len` to a few hundred thousand.
pub fn sequences<T: Clone>(alphabet: &[T], max_len: usize) -> Vec<Vec<T>> {
    let mut all: Vec<Vec<T>> = vec![Vec::new()];
    let mut last: Vec<Vec<T>> = vec![Vec::new()];
    for _ in 0..max_len {
        let mut next = Vec::with_capacity(last.len() * alphabet.len());
        for prefix in &last {
            for item in alphabet {
                let mut longer = prefix.clone();
                longer.push(item.clone());
                next.push(longer);
            }
        }
        all.extend(next.iter().cloned());
        last = next;
    }
    all
}

/// Every string made of `0..=max_len` pieces of `alphabet`, joined with nothing between them:
/// [`sequences`] concatenated.
pub fn strings(alphabet: &[&str], max_len: usize) -> Vec<String> {
    sequences(alphabet, max_len)
        .into_iter()
        .map(|pieces| pieces.concat())
        .collect()
}

/// Every Unicode scalar value, in order: all `char`s, the surrogates `U+D800..=U+DFFF` excluded
/// because a Rust string cannot hold them.
pub fn all_chars() -> impl Iterator<Item = char> {
    (0..=u32::from(char::MAX)).filter_map(char::from_u32)
}

#[cfg(test)]
mod tests {
    use super::{all_chars, sequences, strings};

    #[test]
    fn sequences_are_every_word_up_to_the_bound_once() {
        let all = sequences(&['a', 'b', 'c'], 3);
        assert_eq!(all.len(), 1 + 3 + 9 + 27);
        let mut unique = all.clone();
        unique.sort();
        unique.dedup();
        assert_eq!(unique.len(), all.len(), "no sequence twice");
        assert_eq!(all.first(), Some(&Vec::new()));
        assert_eq!(all.last(), Some(&vec!['c', 'c', 'c']));
        assert!(all.windows(2).all(|w| w[0].len() <= w[1].len()));
    }

    #[test]
    fn strings_join_the_pieces() {
        assert_eq!(
            strings(&["x", "yz"], 2),
            ["", "x", "yz", "xx", "xyz", "yzx", "yzyz"]
        );
        assert_eq!(strings(&[], 3), [""]);
    }

    #[test]
    fn all_chars_are_the_scalar_values() {
        let (mut count, mut last) = (0u32, None);
        for c in all_chars() {
            assert!(last.is_none_or(|l: char| l < c));
            last = Some(c);
            count += 1;
        }
        assert_eq!(count, 0x11_0000 - 0x800);
        assert_eq!(last, Some(char::MAX));
    }
}
