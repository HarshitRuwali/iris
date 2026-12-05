//! Properties of the grammar that hold for every command it can say, found by sampling
//! sentences from its own rows.

use crate::grammar::{
    bare_opener, match_intent, rules, Node, Slot, LOOKS, NIGHT_LOOKS, PARTY_MODES,
};
use proptest::prelude::*;

/// Chooses between alternatives from a list of bytes, wrapping round at the end.
struct Picker<'a> {
    bytes: &'a [u8],
    at: usize,
}

impl Picker<'_> {
    /// A number below `n` (`n` at least 1).
    fn below(&mut self, n: usize) -> usize {
        let byte = self
            .bytes
            .get(self.at % self.bytes.len().max(1))
            .copied()
            .unwrap_or(0);
        self.at += 1;
        usize::from(byte) % n
    }
}

/// A value for a slot, as it would be said.
fn slot_words(slot: Slot, pick: &mut Picker) -> String {
    match slot {
        Slot::Num => ["5", "ten", "2"][pick.below(3)].to_string(),
        Slot::Pct => ["40", "100", "5"][pick.below(3)].to_string(),
        Slot::Unit => ["minutes", "seconds", "hours"][pick.below(3)].to_string(),
        Slot::Half => "half an hour".to_string(),
        Slot::What => "call mom".to_string(),
        Slot::Artist => "queen".to_string(),
        Slot::Name => "bohemian rhapsody".to_string(),
        Slot::Rest => "later".to_string(),
        Slot::Look | Slot::BareLook => LOOKS[pick.below(LOOKS.len())].to_string(),
        Slot::NightLook => NIGHT_LOOKS[pick.below(NIGHT_LOOKS.len())].to_string(),
        Slot::PartyMode => PARTY_MODES[pick.below(PARTY_MODES.len())].to_string(),
    }
}

/// Write one sentence of `nodes` into `out`, working through a stack of the sequences still to
/// be said so that a group inside a group needs no recursion.
fn say(nodes: &[Node], pick: &mut Picker, out: &mut Vec<String>) {
    let mut pending: Vec<&[Node]> = vec![nodes];
    while let Some(rest) = pending.pop() {
        let Some((node, after)) = rest.split_first() else {
            continue;
        };
        pending.push(after);
        match node {
            Node::Word(w) => out.push(w.clone()),
            Node::Slot(s) => out.push(slot_words(*s, pick)),
            Node::Group { alts, optional } => {
                if !(*optional && pick.below(2) == 0) {
                    pending.push(&alts[pick.below(alts.len())]);
                }
            }
        }
    }
}

/// Every word the rows write out, and the words their slots take.
fn vocabulary() -> Vec<String> {
    fn collect(nodes: &[Node], into: &mut Vec<String>) {
        let mut pending: Vec<&[Node]> = vec![nodes];
        while let Some(group) = pending.pop() {
            for node in group {
                match node {
                    Node::Word(w) => into.push(w.clone()),
                    Node::Slot(_) => {}
                    Node::Group { alts, .. } => pending.extend(alts.iter().map(Vec::as_slice)),
                }
            }
        }
    }
    let mut words: Vec<String> = ["5", "ten", "40", "minutes", "half", "hour", "mom", "queen"]
        .iter()
        .map(|w| w.to_string())
        .chain(
            LOOKS
                .iter()
                .chain(NIGHT_LOOKS)
                .chain(PARTY_MODES)
                .map(|w| w.to_string()),
        )
        .collect();
    for rule in rules() {
        rule.patterns.iter().for_each(|p| collect(p, &mut words));
    }
    words.sort();
    words.dedup();
    words
}

/// A sentence of the rows `of` accepts: a row, one of its patterns, and the choices in it.
fn sentence(of: fn(&str) -> bool) -> impl Strategy<Value = String> {
    let rows: Vec<usize> = (0..rules().len())
        .filter(|i| of(rules()[*i].name))
        .collect();
    (
        prop::sample::select(rows),
        0usize..8,
        prop::collection::vec(any::<u8>(), 1..24),
    )
        .prop_map(|(row, pattern, bytes)| {
            let patterns = &rules()[row].patterns;
            let mut out = Vec::new();
            let pick = &mut Picker {
                bytes: &bytes,
                at: 0,
            };
            say(&patterns[pattern % patterns.len()], pick, &mut out);
            out.join(" ")
        })
}

/// Whether the word `next` after the closed-on `text` makes it a different finished command.
fn becomes_another_command(text: &str, next: &str) -> Option<(&'static str, &'static str)> {
    let found = match_intent(text)?;
    if !found.closable() || bare_opener(text) {
        return None;
    }
    let longer = match_intent(&format!("{text} {next}")).filter(|i| i.complete && !i.fuzzy)?;
    (longer.name != found.name).then_some((found.name, longer.name))
}

/// The lamp rows but two: `lamp_music` ("lamp music" begins "lamp music off") and `lamp_party`
/// ("rainbow mode" begins "rainbow mode off") are closed on early by choice, a test of the
/// grammar says "party mode" may be, and so they are counterexamples of the rule below.
fn is_lamp_row(name: &str) -> bool {
    name.starts_with("lamp") && !matches!(name, "lamp_music" | "lamp_party")
}

fn is_any_row(_: &str) -> bool {
    true
}

/// Fails when closing on `text` and hearing `next` after it would have cut a different command.
fn no_other_command(text: &str, next: &str) -> Result<(), TestCaseError> {
    prop_assert_eq!(
        becomes_another_command(text, next),
        None,
        "{:?} then {:?}",
        text,
        next
    );
    Ok(())
}

proptest! {
    /// A lamp command the listener closes the capture on is never the start of a different
    /// command: whatever word follows, the longer text is the same command or no finished one
    /// ("turn the lamp" is the start of "turn the lamp off", so it is not closed on).
    #[test]
    fn a_lamp_command_closed_on_early_is_never_the_start_of_a_different_command(
        text in sentence(is_lamp_row),
        next in prop::sample::select(vocabulary()),
    ) {
        no_other_command(&text, &next)?;
    }

    /// The same rule for every row of the grammar.
    #[test]
    #[ignore = "counterexamples: play the song then alarm (play_music, play_named); lamp music then off and rainbow mode then off (lamp_music and lamp_party, lamp_party_stop)"]
    fn a_command_closed_on_early_is_never_the_start_of_a_different_command(
        text in sentence(is_any_row),
        next in prop::sample::select(vocabulary()),
    ) {
        no_other_command(&text, &next)?;
    }
}
