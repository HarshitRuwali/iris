//! The stop, hold and resume phrases a session can be (`barge_phrase` in `iris_intents.py`): a
//! phrase counts only as the whole utterance, said once or twice. The listener decides the same
//! for the audio it hears (`wake.rs` of `iris-listen`). The repository's phrase list check holds
//! that list to the Python one, and the parity run of this crate holds this one.

/// What a stop, hold or resume phrase asks for.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum BargePhrase {
    /// Cancel what is in flight.
    Stop,
    /// Pause the reply.
    Hold,
    /// Go on with the paused reply.
    Resume,
}

impl BargePhrase {
    /// The word the journal uses.
    pub fn as_str(self) -> &'static str {
        match self {
            BargePhrase::Stop => "stop",
            BargePhrase::Hold => "hold",
            BargePhrase::Resume => "resume",
        }
    }
}

const LEAD: &str = "hey|hi|ok|okay|so|um|uh|hmm|iris|friday";
const TRAIL: &str = "please|iris|friday";
const STOP: &str = "stop|stop it|stop that|stop talking|cancel|cancel it|cancel that|never mind\
    |nevermind|forget it|forget that|enough|thats enough|shut up|be quiet|quiet";
const HOLD: &str = "wait|wait a sec|wait a second|wait a minute|hold on|hold up|one sec\
    |one second|just a sec|just a second|hang on|pause";
const RESUME: &str = "go on|continue|carry on|go ahead|resume|keep going|ok go on|okay go on\
    |yes go on|you can continue|please continue";

/// Whether `list` (phrases parted by `|`) holds `phrase`.
fn holds(list: &str, phrase: &str) -> bool {
    list.split('|').any(|p| p == phrase)
}

/// The words of `text` for the comparison: lower case, no punctuation or apostrophes, the
/// address words before and the "please" or her name after dropped, a phrase said twice once.
fn barge_words(text: &str) -> String {
    let lowered = text.to_lowercase().replace(['\u{2019}', '\''], "");
    let plain: String = lowered
        .chars()
        .map(|c| match c {
            'a'..='z' | '0'..='9' => c,
            _ => ' ',
        })
        .collect();
    let mut words: &[&str] = &plain.split_whitespace().collect::<Vec<_>>();
    while let Some((_, rest)) = words.split_first().filter(|(w, _)| holds(LEAD, w)) {
        words = rest;
    }
    while let Some((_, rest)) = words.split_last().filter(|(w, _)| holds(TRAIL, w)) {
        words = rest;
    }
    let (first, second) = words.split_at(words.len() / 2);
    if !first.is_empty() && first == second {
        words = first;
    }
    words.join(" ")
}

/// Stop, hold or resume when the whole of `text` is one of those phrases, else `None`. The
/// relay decides whether anything is in flight.
pub fn barge_phrase(text: &str) -> Option<BargePhrase> {
    let core = barge_words(text);
    [
        (STOP, BargePhrase::Stop),
        (HOLD, BargePhrase::Hold),
        (RESUME, BargePhrase::Resume),
    ]
    .into_iter()
    .find_map(|(list, kind)| holds(list, &core).then_some(kind))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_phrase_counts_only_as_the_whole_utterance() {
        assert_eq!(barge_phrase("Stop."), Some(BargePhrase::Stop));
        assert_eq!(barge_phrase("Stop, stop!"), Some(BargePhrase::Stop));
        assert_eq!(
            barge_phrase("Okay, Iris, that's enough please."),
            Some(BargePhrase::Stop)
        );
        assert_eq!(barge_phrase("hang on"), Some(BargePhrase::Hold));
        assert_eq!(barge_phrase("Yes, go on."), Some(BargePhrase::Resume));
        for other in ["stop the music", "wait for me", "", "Iris", "go on then"] {
            assert_eq!(barge_phrase(other), None, "{other:?}");
        }
    }
}
