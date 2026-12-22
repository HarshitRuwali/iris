//! Python's `difflib.SequenceMatcher`, for the rules the relay states with it (how much a repair
//! of a transcript changes, which playlist a name sounds like). The numbers have to be the
//! Python ones, so this is a port of its algorithm and not another similarity: the longest
//! matching block, then the same again on both sides, with the "popular element" heuristic for
//! sequences of 200 items and more.

use std::collections::HashMap;
use std::hash::Hash;

/// The length from which the popular-element heuristic applies.
const AUTOJUNK_FROM: usize = 200;

/// What turns `a[i1..i2]` into `b[j1..j2]`.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Tag {
    Equal,
    Replace,
    Delete,
    Insert,
}

/// One step of the way from `a` to `b` (Python's opcode).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Op {
    pub tag: Tag,
    pub i1: usize,
    pub i2: usize,
    pub j1: usize,
    pub j2: usize,
}

/// A matching block: `a[a..a+size] == b[b..b+size]`.
#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord)]
struct Block {
    a: usize,
    b: usize,
    size: usize,
}

struct Matcher<'a, T> {
    a: &'a [T],
    b: &'a [T],
    places: HashMap<&'a T, Vec<usize>>,
}

impl<'a, T: Eq + Hash> Matcher<'a, T> {
    fn new(a: &'a [T], b: &'a [T], autojunk: bool) -> Matcher<'a, T> {
        let mut places: HashMap<&T, Vec<usize>> = HashMap::new();
        for (j, item) in b.iter().enumerate() {
            places.entry(item).or_default().push(j);
        }
        if autojunk && b.len() >= AUTOJUNK_FROM {
            let most = b.len() / 100 + 1;
            places.retain(|_, at| at.len() <= most);
        }
        Matcher { a, b, places }
    }

    /// The longest matching block inside `a[alo..ahi]` and `b[blo..bhi]`, the earliest in `a`
    /// and then in `b` of the longest ones.
    fn longest(&self, (alo, ahi): (usize, usize), (blo, bhi): (usize, usize)) -> Block {
        let mut best = Block {
            a: alo,
            b: blo,
            size: 0,
        };
        let mut lengths: HashMap<usize, usize> = HashMap::new();
        for i in alo..ahi {
            let mut next = HashMap::new();
            for &j in self.places.get(&self.a[i]).into_iter().flatten() {
                if j < blo {
                    continue;
                }
                if j >= bhi {
                    break;
                }
                let before = j.checked_sub(1).and_then(|p| lengths.get(&p));
                let k = before.copied().unwrap_or(0) + 1;
                next.insert(j, k);
                if k > best.size {
                    best = Block {
                        a: i + 1 - k,
                        b: j + 1 - k,
                        size: k,
                    };
                }
            }
            lengths = next;
        }
        // popular elements took no part above: they may still extend the block
        while best.a > alo && best.b > blo && self.a[best.a - 1] == self.b[best.b - 1] {
            best.a -= 1;
            best.b -= 1;
            best.size += 1;
        }
        while best.a + best.size < ahi
            && best.b + best.size < bhi
            && self.a[best.a + best.size] == self.b[best.b + best.size]
        {
            best.size += 1;
        }
        best
    }

    /// Every matching block, in order, neighbours joined, with the empty one at the end.
    fn blocks(&self) -> Vec<Block> {
        let mut todo = vec![((0, self.a.len()), (0, self.b.len()))];
        let mut found = Vec::new();
        while let Some(((alo, ahi), (blo, bhi))) = todo.pop() {
            let m = self.longest((alo, ahi), (blo, bhi));
            if m.size == 0 {
                continue;
            }
            found.push(m);
            if alo < m.a && blo < m.b {
                todo.push(((alo, m.a), (blo, m.b)));
            }
            if m.a + m.size < ahi && m.b + m.size < bhi {
                todo.push(((m.a + m.size, ahi), (m.b + m.size, bhi)));
            }
        }
        found.sort_unstable();
        let mut joined: Vec<Block> = Vec::with_capacity(found.len() + 1);
        for m in found {
            match joined.last_mut() {
                Some(last) if last.a + last.size == m.a && last.b + last.size == m.b => {
                    last.size += m.size;
                }
                _ => joined.push(m),
            }
        }
        joined.push(Block {
            a: self.a.len(),
            b: self.b.len(),
            size: 0,
        });
        joined
    }
}

/// `SequenceMatcher(None, a, b).get_opcodes()`; `autojunk` as in Python (its default is true).
pub fn opcodes<T: Eq + Hash>(a: &[T], b: &[T], autojunk: bool) -> Vec<Op> {
    let (mut i, mut j) = (0, 0);
    let mut ops = Vec::new();
    for m in Matcher::new(a, b, autojunk).blocks() {
        let tag = match (i < m.a, j < m.b) {
            (true, true) => Some(Tag::Replace),
            (true, false) => Some(Tag::Delete),
            (false, true) => Some(Tag::Insert),
            (false, false) => None,
        };
        if let Some(tag) = tag {
            ops.push(Op {
                tag,
                i1: i,
                i2: m.a,
                j1: j,
                j2: m.b,
            });
        }
        (i, j) = (m.a + m.size, m.b + m.size);
        if m.size > 0 {
            ops.push(Op {
                tag: Tag::Equal,
                i1: m.a,
                i2: i,
                j1: m.b,
                j2: j,
            });
        }
    }
    ops
}

/// `SequenceMatcher(None, a, b).ratio()` of two texts, compared letter by letter.
pub fn ratio(a: &str, b: &str) -> f64 {
    let (a, b): (Vec<char>, Vec<char>) = (a.chars().collect(), b.chars().collect());
    if a.is_empty() && b.is_empty() {
        return 1.0;
    }
    let same: usize = Matcher::new(&a, &b, true)
        .blocks()
        .iter()
        .map(|m| m.size)
        .sum();
    2.0 * same as f64 / (a.len() + b.len()) as f64
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::probe::{answers, Rng};
    use crate::scratch::Scratch;

    const PROBE: &str = "import difflib, sys
for line in sys.stdin:
    a, _, b = line.rstrip('\\n').partition('|')
    m = difflib.SequenceMatcher(None, a, b)
    w = difflib.SequenceMatcher(None, a.split(), b.split(), autojunk=False)
    ops = ' '.join(f'{t}:{i}:{j}:{k}:{l}' for t, i, j, k, l in w.get_opcodes())
    print(f'={m.ratio():.12f} {ops}')
";

    fn shown(a: &str, b: &str) -> String {
        let (x, y): (Vec<&str>, Vec<&str>) = (a.split(' ').collect(), b.split(' ').collect());
        let keep = |v: Vec<&str>| -> Vec<String> {
            v.into_iter()
                .filter(|w| !w.is_empty())
                .map(str::to_string)
                .collect()
        };
        let ops: Vec<String> = opcodes(&keep(x), &keep(y), false)
            .iter()
            .map(|o| {
                let tag = format!("{:?}", o.tag).to_lowercase();
                format!("{tag}:{}:{}:{}:{}", o.i1, o.i2, o.j1, o.j2)
            })
            .collect();
        format!("{:.12} {}", ratio(a, b), ops.join(" "))
    }

    #[test]
    fn the_known_numbers() {
        assert_eq!(ratio("", ""), 1.0);
        assert_eq!(ratio("abcd", "bcde"), 0.75);
        assert_eq!(ratio("abc", ""), 0.0);
    }

    #[test]
    fn it_answers_what_python_answers() {
        let mut rng = Rng::new(20_261_222);
        let mut pairs = Vec::new();
        for n in 0..600 {
            let words = [
                "ab", "ba", "a", "lamp", "lump", "song", "the", "eris", "iris",
            ];
            let mut side = |most: usize| -> String {
                let count = rng.below(most) + 1;
                (0..count)
                    .map(|_| words[rng.below(words.len())])
                    .collect::<Vec<_>>()
                    .join(" ")
            };
            let most = if n % 20 == 0 { 120 } else { 9 };
            pairs.push((side(most), side(most)));
        }
        let dir = Scratch::new("seqmatch").expect("scratch");
        let script = dir.join("probe.py");
        std::fs::write(&script, PROBE).expect("write");
        let lines = pairs.iter().map(|(a, b)| format!("{a}|{b}")).collect();
        let Some(python) = answers(&script, &[], lines) else {
            return;
        };
        for ((a, b), want) in pairs.iter().zip(python) {
            assert_eq!(shown(a, b), want, "{a:?} against {b:?}");
        }
    }
}
