//! Boosting words the listener waits for, the way sherpa-onnx does it.
//!
//! While decoding, every token that would start or continue one of the phrases gets a fixed
//! bonus. Two habits of the original are kept, because the wake behaviour was tuned with them:
//! a phrase is cut into the vocabulary pieces with the best total score (not by the merges the
//! vocabulary was trained with), and all phrases share one bonus, whatever score the file gives
//! a line.

use std::collections::{HashMap, HashSet};

/// The phrases as token ids.
#[derive(Default)]
pub struct Hotwords {
    phrases: HashSet<Vec<usize>>,
    /// Everything a phrase can start with, and the tokens that go on from there.
    next: HashMap<Vec<usize>, Vec<usize>>,
    pub bonus: f32,
}

impl Hotwords {
    /// `file` has a phrase a line, with an optional score after a colon; `vocabulary` a piece
    /// and its score a line, separated by a tab; `ids` maps pieces to tokens.
    pub fn new(
        file: &str,
        vocabulary: &str,
        ids: &HashMap<String, usize>,
        bonus: f32,
    ) -> Result<Self, String> {
        let scores: HashMap<&str, f32> = vocabulary
            .lines()
            .filter_map(|line| line.split_once('\t'))
            .filter_map(|(piece, score)| Some((piece, score.trim().parse().ok()?)))
            .collect();
        let mut hotwords = Self {
            bonus,
            ..Self::default()
        };
        for line in file.lines() {
            let words = line.split_whitespace().filter(|w| !w.starts_with(':'));
            let mut phrase = Vec::new();
            for word in words {
                let marked = format!("\u{2581}{word}");
                let pieces = segment(&marked, &scores)
                    .ok_or_else(|| format!("the vocabulary cannot spell {word:?}"))?;
                for piece in pieces {
                    let id = ids
                        .get(piece)
                        .ok_or_else(|| format!("no token {piece:?}"))?;
                    phrase.push(*id);
                }
            }
            hotwords.add(phrase);
        }
        Ok(hotwords)
    }

    fn add(&mut self, phrase: Vec<usize>) {
        if phrase.is_empty() {
            return;
        }
        for (at, token) in phrase.iter().enumerate() {
            let next = self.next.entry(phrase[..at].to_vec()).or_default();
            if !next.contains(token) {
                next.push(*token);
            }
        }
        self.phrases.insert(phrase);
    }

    /// The tokens that get the bonus after `state`.
    pub fn boosted(&self, state: &[usize]) -> &[usize] {
        self.next.get(state).map_or(&[], Vec::as_slice)
    }

    /// The state after one more token: the longest end of what was said that starts a phrase;
    /// empty again once a phrase is complete.
    pub fn advance(&self, state: &mut Vec<usize>, token: usize) {
        state.push(token);
        while !state.is_empty() {
            if self.phrases.contains(state) {
                state.clear();
                return;
            }
            if self.next.contains_key(state) {
                return;
            }
            state.remove(0);
        }
    }
}

/// `text` as pieces with the best sum of scores.
fn segment<'a>(text: &'a str, scores: &HashMap<&str, f32>) -> Option<Vec<&'a str>> {
    let mut ends: Vec<usize> = text.char_indices().map(|(i, _)| i).collect();
    ends.push(text.len());
    // For every character boundary: the best score up to it and where its last piece starts.
    let mut best: Vec<Option<(f32, usize)>> = vec![None; ends.len()];
    best[0] = Some((0.0, 0));
    for to in 1..ends.len() {
        for from in 0..to {
            let (Some((before, _)), Some(own)) =
                (best[from], scores.get(&text[ends[from]..ends[to]]))
            else {
                continue;
            };
            if best[to].is_none_or(|(score, _)| before + own > score) {
                best[to] = Some((before + own, from));
            }
        }
    }
    let mut pieces = Vec::new();
    let mut to = ends.len() - 1;
    while to > 0 {
        let (_, from) = best[to]?;
        pieces.push(&text[ends[from]..ends[to]]);
        to = from;
    }
    pieces.reverse();
    Some(pieces)
}

#[cfg(test)]
mod tests {
    use super::{segment, Hotwords};
    use std::collections::HashMap;

    const VOCABULARY: &str =
        "\u{2581}\t-9\n\u{2581}a\t-1\nb\t-5\nc\t-5\nbc\t-20\n\u{2581}ab\t-3\nd\t-1\n";

    fn ids() -> HashMap<String, usize> {
        let pieces = VOCABULARY.lines().enumerate();
        pieces
            .map(|(i, line)| (line.split('\t').next().unwrap_or("").to_string(), i))
            .collect()
    }

    #[test]
    fn the_best_total_score_wins_not_the_longest_piece() {
        let scores = [("\u{2581}a", -1.0), ("b", -5.0), ("c", -5.0), ("bc", -20.0)];
        let scores: HashMap<&str, f32> = scores.into_iter().collect();
        let got = segment("\u{2581}abc", &scores).unwrap();
        assert_eq!(got, ["\u{2581}a", "b", "c"]);
        assert!(segment("\u{2581}ax", &scores).is_none());
    }

    #[test]
    fn states_follow_the_longest_start_of_a_phrase() {
        // "abd" is 5 6; "ac" is 1 3.
        let words = Hotwords::new("abd\nac :1.5\n\n", VOCABULARY, &ids(), 4.0).unwrap();
        assert_eq!(words.boosted(&[]), [5, 1]);
        let mut state = Vec::new();
        words.advance(&mut state, 5);
        assert_eq!(words.boosted(&state), [6]);
        // Something else: back to the start.
        words.advance(&mut state, 2);
        assert!(state.is_empty());
        // The start of another phrase in the middle of one.
        words.advance(&mut state, 5);
        words.advance(&mut state, 1);
        assert_eq!(words.boosted(&state), [3]);
        // A complete phrase starts over.
        words.advance(&mut state, 3);
        assert!(state.is_empty());
    }

    #[test]
    fn a_word_that_cannot_be_spelled_is_an_error() {
        assert!(Hotwords::new("xyz", VOCABULARY, &ids(), 1.0).is_err());
        let none = Hotwords::new("", VOCABULARY, &ids(), 1.0).unwrap();
        assert!(none.boosted(&[]).is_empty());
    }
}
