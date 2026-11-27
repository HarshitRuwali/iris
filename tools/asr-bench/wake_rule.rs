//! The listener's real wake rule as a filter for the ASR bench: one transcript per input
//! line on stdin, one tab-separated line per input on stdout:
//! `wake<TAB>strength<TAB>command`, where `wake` is 1 or 0, `strength` is `name`, `weak` or
//! empty, and `command` is the text after the wake phrase (tabs and newlines replaced by
//! spaces). It links the listener's own library (`services/iris-listen/src/lib.rs`, standard
//! library only), so the bench scores transcripts with exactly the code the listener runs, not
//! a port.
//!
//! Built by `bench.py` with two `rustc --edition 2021 -O` calls (the library as an rlib named
//! `iris_listen`, then this file against it); nothing here is part of the listener.

use iris_listen::wake_match;
use std::io::{BufRead, Write};

fn main() {
    let stdin = std::io::stdin();
    let mut out = std::io::BufWriter::new(std::io::stdout().lock());
    for line in stdin.lock().lines() {
        let text = line.expect("stdin is not UTF-8");
        let row = match wake_match(&text) {
            Some(m) => format!(
                "1\t{}\t{}",
                m.strength.as_str(),
                m.command.replace(['\t', '\n', '\r'], " ")
            ),
            None => "0\t\t".to_string(),
        };
        writeln!(out, "{row}").expect("stdout closed");
        out.flush().expect("stdout closed");
    }
}
