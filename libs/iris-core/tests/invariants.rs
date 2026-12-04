//! Invariants of `iris-core` that the code relies on without stating them: the catalogue is
//! `docs/invariants.md`, which names each test here and its strength (exhaustive, bounded or by
//! argument).
//!
//! The Python side is run as `python3 -I text_probe.py` (beside this file); without `python3` the parity
//! checks print why and pass, as the other parity tests of the workspace do.

use iris_core::atomic::{publish_new, publish_new_with, write_new};
use iris_core::enumerate::{all_chars, strings};
use iris_core::envfile::EnvFile;
use iris_core::probe::{run_python, Ran};
use iris_core::scratch::Scratch;
use iris_core::text::{is_space, lines, trim};
use std::io;
use std::path::{Path, PathBuf};

fn probe_script() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("tests")
        .join("text_probe.py")
}

fn hex(bytes: &[u8]) -> String {
    bytes.iter().map(|b| format!("{b:02x}")).collect()
}

/// The probe's answers to `lines`, without the `=` each starts with; `None` (said why) when
/// `python3` cannot run here.
fn python(lines: Vec<String>) -> Option<Vec<String>> {
    match run_python(&probe_script(), &[], lines) {
        Ok(Ran::Output(out)) => Some(
            out.into_iter()
                .map(|l| l.strip_prefix('=').unwrap_or(&l).to_string())
                .collect(),
        ),
        Ok(Ran::Skipped(why)) => {
            println!("skipped: {why}");
            None
        }
        Err(e) => panic!("{e}"),
    }
}

/// The code points of every `char` for which `keep` holds, as the probe writes them.
fn code_points(keep: impl Fn(char) -> bool) -> String {
    all_chars()
        .filter(|c| keep(*c))
        .map(|c| format!("{:x}", u32::from(c)))
        .collect::<Vec<_>>()
        .join(",")
}

/// `is_space` is `str.isspace()` and the line ends of `lines` are those of `str.splitlines()`,
/// for every Unicode scalar value: a finite domain, enumerated whole.
#[test]
fn space_and_line_ends_are_pythons_for_every_char() {
    let Some(out) = python(vec!["space".into(), "ends".into()]) else {
        return;
    };
    assert_eq!(out[0], code_points(is_space), "str.isspace");
    let ends = code_points(|c| lines(&format!("a{c}b")).len() == 2);
    assert_eq!(out[1], ends, "str.splitlines");
}

/// The pieces of a text that exercise every rule of `lines` and `trim`: a letter, each kind of
/// line end (with `\r\n` as a pair), white space that ends no line, and a two-byte letter.
const TEXT_PIECES: &[&str] = &["a", "\n", "\r", "\u{1c}", "\u{1f}", "\u{85}", " ", "\u{e9}"];

/// `lines` and `trim` give what `splitlines()` and `strip()` give, for every text of up to five
/// pieces of [`TEXT_PIECES`] (bounded). With the per-character test above, this covers how the
/// line ends combine (`\r` then `\n`, a line end last, two in a row).
#[test]
fn lines_and_trim_are_pythons_for_every_short_text() {
    let texts = strings(TEXT_PIECES, 5);
    let input = texts.iter().map(|t| hex(t.as_bytes())).collect();
    let Some(out) = python(input) else {
        return;
    };
    for (text, answer) in texts.iter().zip(&out) {
        let pieces: Vec<String> = lines(text).iter().map(|p| hex(p.as_bytes())).collect();
        let want = format!("{}|{}", pieces.join(","), hex(trim(text).as_bytes()));
        assert_eq!(*answer, want, "{text:?}");
    }
}

/// The pieces of an env file line that matter to the parser: the key, `=`, both quotes, `#`,
/// a space, the `export ` prefix, a line end, a separator that is also a line end, and a whole
/// setting with a value (so two settings of one key with different values fit in the bound).
const ENV_PIECES: &[&str] = &[
    "K", "=", "\"", "'", "#", " ", "export ", "\n", "\u{1c}", "K=1",
];

/// No text makes the env file parser panic, and every setting it reads has a key that is not
/// empty, is trimmed and holds no line end, and a value with no line end; each line sets at
/// most one key, and `get` gives the value of the first line that sets a
/// repeated key. For every text of up to five pieces of [`ENV_PIECES`] (bounded).
#[test]
fn every_short_env_file_parses_into_clean_settings() {
    for text in strings(ENV_PIECES, 5) {
        let file = EnvFile::parse(&text);
        for key in file.keys() {
            assert!(!key.is_empty() && trim(key) == key, "{text:?}: {key:?}");
            // a comment is skipped before `export ` is removed, so `export #=v` (or `export  #=v`) sets
            // the key `#`, as the Python loaders read it
            assert!(
                !key.starts_with('#') || text.contains("export "),
                "{text:?}: {key:?}"
            );
            assert_eq!(lines(key), [key], "{text:?}: a key holds a line end");
            let value = file.get(key).expect("a listed key has a value").expose();
            assert!(
                lines(value).len() <= 1,
                "{text:?}: a value holds a line end"
            );
        }
        // line by line: the only line ends in the pieces are `\n` and U+001C
        let mut by_line: Vec<(String, String)> = Vec::new();
        for line in text.split(['\n', '\u{1c}']) {
            let one = EnvFile::parse(line);
            assert!(one.keys().count() <= 1, "{line:?}");
            let key = one.keys().next().map(str::to_string);
            if let Some(key) = key {
                let value = one.get(&key).expect("value").expose().to_string();
                by_line.push((key, value));
            }
        }
        assert_eq!(by_line.len(), file.keys().count(), "{text:?}");
        for (key, _) in &by_line {
            let first = by_line
                .iter()
                .find(|(k, _)| k == key)
                .map(|(_, v)| v.as_str());
            assert_eq!(file.get(key).map(|s| s.expose()), first, "{text:?}");
        }
    }
}

/// A writer that writes the temp file and then fails, leaving the file behind: what a
/// [`iris_core::atomic::WriteFile`] must never do.
fn leaves_a_file(path: &Path, bytes: &[u8]) -> io::Result<()> {
    write_new(path, bytes)?;
    Err(io::Error::other("disk full after the write"))
}

/// `publish_new_with` removes its temp file on the link's error path but not on the write's: it
/// relies on the `WriteFile` leaving no file when it fails. `write_new` keeps that contract
/// (argument: it removes what it created when `write_all` fails, and creates nothing when
/// `open` fails); a writer that breaks it leaves its temp file in the spool.
#[test]
fn a_failed_publish_leaves_nothing_only_when_the_writer_cleans_up() {
    let dir = Scratch::new("inv-publish-contract").expect("scratch");
    assert!(publish_new_with(&dir.join("1.json"), b"x", leaves_a_file).is_err());
    let left: Vec<String> = std::fs::read_dir(dir.path())
        .expect("list")
        .map(|e| e.expect("entry").file_name().to_string_lossy().into_owned())
        .collect();
    assert_eq!(
        left.len(),
        1,
        "the broken writer's temp file stays: {left:?}"
    );
    assert!(left[0].ends_with(".json.tmp"), "{left:?}");
}

thread_local! {
    /// How many more writers [`nested`] starts inside the write of the one before.
    static DEPTH: std::cell::Cell<usize> = const { std::cell::Cell::new(0) };
    /// What each publish of [`nested`] came to, innermost first.
    static WON: std::cell::RefCell<Vec<bool>> = const { std::cell::RefCell::new(Vec::new()) };
}

/// A `WriteFile` that writes the temp file and then, before returning (so before its own link),
/// runs a whole publish of the same name by another writer: the interleaving in which the other
/// writer slips in between "temp written" and "name taken".
fn nested(path: &Path, bytes: &[u8]) -> io::Result<()> {
    write_new(path, bytes)?;
    let more = DEPTH.with(|d| d.replace(d.get().saturating_sub(1)));
    if more > 0 {
        let dest = path.parent().expect("a spool").join("0.json");
        let won = publish_new_with(&dest, &[b'0' + more as u8; 32], nested)?;
        WON.with(|w| w.borrow_mut().push(won));
    }
    Ok(())
}

/// For one to four writers, each slipping in between the write and the link of the one before:
/// exactly one wins (the innermost, which links first), the name holds its whole content, the
/// others are told the name is taken, and no temp file is left (bounded: four writers deep).
#[test]
fn writers_that_slip_in_before_the_link_leave_one_whole_winner() {
    for depth in 0..4usize {
        let dir = Scratch::new(&format!("inv-nested-{depth}")).expect("scratch");
        let dest = dir.join("0.json");
        DEPTH.with(|d| d.set(depth));
        WON.with(|w| w.borrow_mut().clear());
        let outer = publish_new_with(&dest, &[b'o'; 32], nested).expect("publish");
        let mut won = WON.with(|w| w.borrow().clone());
        won.push(outer);
        assert_eq!(won.len(), depth + 1);
        assert_eq!(
            won.iter().filter(|w| **w).count(),
            1,
            "depth {depth}: {won:?}"
        );
        assert!(won[0], "the innermost writer links first");
        let body = std::fs::read(&dest).expect("the name exists");
        assert!(
            body.len() == 32 && body.iter().all(|b| *b == body[0]),
            "torn"
        );
        let names: Vec<_> = std::fs::read_dir(dir.path()).expect("list").collect();
        assert_eq!(names.len(), 1, "depth {depth}: a temp file was left");
    }
    assert!(publish_new(&Path::new("/nonexistent-iris-dir").join("1.json"), b"x").is_err());
}

/// The backticked words of `cell`, in order.
fn backticked(cell: &str) -> Vec<&str> {
    cell.split('`').skip(1).step_by(2).collect()
}

/// `(path, test)` for every test the catalogue names: the last cell of a table row holds a path
/// and the names of tests in it, each name belonging to the path before it.
fn catalogued(page: &str) -> Vec<(String, String)> {
    let mut named = Vec::new();
    for row in page.lines().filter(|l| l.starts_with('|')) {
        let Some(cell) = row.trim_end_matches('|').rsplit('|').next() else {
            continue;
        };
        let mut path = None;
        for word in backticked(cell) {
            if word.ends_with(".rs") {
                path = Some(word.to_string());
            } else if let Some(path) = &path {
                if word
                    .bytes()
                    .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'_')
                {
                    named.push((path.clone(), word.to_string()));
                }
            }
        }
    }
    named
}

/// The names of the `#[test]` functions of a Rust source.
fn tests_in(source: &str) -> Vec<String> {
    let mut found = Vec::new();
    let mut marked = false;
    for line in source.lines().map(str::trim) {
        if line == "#[test]" {
            marked = true;
        } else if let (true, Some(rest)) = (marked, line.strip_prefix("fn ")) {
            found.push(rest.split('(').next().unwrap_or_default().to_string());
            marked = false;
        }
    }
    found
}

/// Every test `docs/invariants.md` names exists in the file it names, and every test of every
/// crate's `invariants.rs` test file (and `temp_name_taken.rs`) is named there, so the page and
/// the checks cannot drift apart.
#[test]
fn the_catalogue_names_every_invariant_test() {
    let root = iris_core::probe::repo_root(env!("CARGO_MANIFEST_DIR"));
    let page = std::fs::read_to_string(root.join("docs/invariants.md")).expect("the catalogue");
    let named = catalogued(&page);
    assert!(!named.is_empty(), "the catalogue names no test");
    for (path, test) in &named {
        let source = std::fs::read_to_string(root.join(path)).expect(path);
        assert!(
            source.contains(&format!("fn {test}(")),
            "{path} has no test {test}"
        );
    }
    let own = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests");
    let mut files = vec![own.join("temp_name_taken.rs")];
    for group in ["libs", "services"] {
        for entry in std::fs::read_dir(root.join(group))
            .expect("a group")
            .flatten()
        {
            let file = entry.path().join("tests").join("invariants.rs");
            if file.is_file() {
                files.push(file);
            }
        }
    }
    assert!(files.len() > 2, "no invariants.rs found");
    for file in files {
        let source = std::fs::read_to_string(&file).expect("a test file");
        for test in tests_in(&source) {
            let listed = named.iter().any(|(_, t)| *t == test);
            assert!(
                listed,
                "{test} of {} is not in docs/invariants.md",
                file.display()
            );
        }
    }
}
