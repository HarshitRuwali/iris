//! Helpers for parity tests: a seeded generator, and a Python helper script run over lines.
//!
//! A Rust program that replaces a Python one is held to it by running both over the same
//! generated input. Every such test needs the same two things: input that never changes between
//! runs, and a way to feed it to a Python script and read back what the script printed. They live
//! here so each test does not carry its own copy. Standard library only.

use std::io::{BufRead, BufReader, Read, Write};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};

/// The repository root, from the `CARGO_MANIFEST_DIR` of a workspace crate, which sits two levels
/// below it (the caller passes `env!("CARGO_MANIFEST_DIR")`, which only the calling crate can name).
pub fn repo_root(manifest_dir: &str) -> PathBuf {
    Path::new(manifest_dir)
        .ancestors()
        .nth(2)
        .map(Path::to_path_buf)
        .unwrap_or_default()
}

/// A small deterministic generator (xorshift64): the same seed gives the same corpus on every
/// machine, so a failure is reproducible and a corpus never drifts.
#[derive(Clone, Debug)]
pub struct Rng(u64);

impl Rng {
    /// A generator from `seed`. A zero seed would stay zero, so it is replaced.
    pub fn new(seed: u64) -> Rng {
        Rng(if seed == 0 {
            0x9e37_79b9_7f4a_7c15
        } else {
            seed
        })
    }

    /// The next number.
    pub fn next_u64(&mut self) -> u64 {
        self.0 ^= self.0 << 13;
        self.0 ^= self.0 >> 7;
        self.0 ^= self.0 << 17;
        self.0
    }

    /// A number below `n` (`n` of 0 is read as 1).
    pub fn below(&mut self, n: usize) -> usize {
        (self.next_u64() % n.max(1) as u64) as usize
    }

    /// True `percent` times in a hundred.
    pub fn chance(&mut self, percent: usize) -> bool {
        self.below(100) < percent
    }
}

/// What running a Python helper came to.
#[derive(Debug)]
pub enum Ran {
    /// The helper cannot be run here (no `python3`, say); the reason is for the test to print.
    Skipped(String),
    /// What the script wrote to standard output, one entry per line.
    Output(Vec<String>),
}

/// Run `python3 -I <script> <args...>` with `lines` on its standard input, one per line, and return
/// the lines it printed. The script runs in isolated mode, so it cannot pick up the caller's
/// environment or the working directory's modules.
///
/// A missing `python3` is [`Ran::Skipped`]. A script that exits with a failure, or prints fewer
/// lines than it was given (one per input line is the protocol of the parity helpers), is an `Err`
/// carrying what it wrote to standard error.
pub fn run_python(script: &Path, args: &[&Path], lines: Vec<String>) -> Result<Ran, String> {
    let wanted = lines.len();
    let spawned = Command::new("python3")
        .arg("-I")
        .arg(script)
        .args(args)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn();
    let mut child = match spawned {
        Ok(child) => child,
        Err(e) => return Ok(Ran::Skipped(format!("python3 cannot be started ({e})"))),
    };
    let (Some(mut stdin), Some(stdout)) = (child.stdin.take(), child.stdout.take()) else {
        return Err("the helper has no standard input or output".to_string());
    };
    // the helper may answer before it has read everything, so it is fed from a thread
    let feeder = std::thread::spawn(move || {
        for line in lines {
            if writeln!(stdin, "{line}").is_err() {
                break;
            }
        }
    });
    let printed: Vec<String> = BufReader::new(stdout)
        .lines()
        .map_while(Result::ok)
        .filter(|line| !line.trim().is_empty())
        .collect();
    let _ = feeder.join();
    let status = child.wait().map_err(|e| e.to_string())?;
    if status.success() && printed.len() == wanted {
        return Ok(Ran::Output(printed));
    }
    let mut errors = String::new();
    if let Some(mut err) = child.stderr.take() {
        let _ = err.read_to_string(&mut errors);
    }
    Err(format!(
        "the helper failed: {status:?}, {} of {wanted} answers\n{errors}",
        printed.len()
    ))
}

/// `bytes` as lower-case hex: how a parity helper is handed text that may hold a line end.
pub fn hex(bytes: &[u8]) -> String {
    bytes.iter().map(|b| format!("{b:02x}")).collect()
}

/// Run a probe that answers each line of `lines` with `=` and its answer (so an empty answer is
/// not a blank line) and return the answers without the `=`. `None`, after saying why, when
/// `python3` cannot run here; a probe that fails or answers short is a panic with its complaint.
pub fn answers(script: &Path, args: &[&Path], lines: Vec<String>) -> Option<Vec<String>> {
    match run_python(script, args, lines) {
        Ok(Ran::Output(out)) => Some(
            out.into_iter()
                .map(|l| l.strip_prefix('=').map(str::to_string).unwrap_or(l))
                .collect(),
        ),
        Ok(Ran::Skipped(why)) => {
            println!("skipped: {why}");
            None
        }
        Err(e) => panic!("{e}"),
    }
}

/// Run the Python helper `script` against the relay in the folder `relay`, one answer per line of
/// `lines`, each read by `parse`. `None`, after saying why, when the test cannot run here: the
/// relay is not in that folder, or `python3` is missing. A helper that fails is a panic with its
/// complaint, because a parity test that cannot run its Python side must not look like one that
/// passed.
pub fn run_against_relay<T>(
    script: &Path,
    relay: &Path,
    lines: Vec<String>,
    parse: impl Fn(&str) -> T,
) -> Option<Vec<T>> {
    if !relay.join("iris_voice_relay.py").is_file() {
        println!("skipped: the Python relay is not next to this workspace ({relay:?})");
        return None;
    }
    match run_python(script, &[relay], lines) {
        Ok(Ran::Output(out)) => Some(out.iter().map(|line| parse(line)).collect()),
        Ok(Ran::Skipped(why)) => {
            println!("skipped: {why}");
            None
        }
        Err(e) => panic!("{e}"),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_repository_root_is_two_levels_above_a_crate() {
        assert_eq!(
            repo_root("/work/iris/libs/iris-core"),
            Path::new("/work/iris")
        );
        assert_eq!(
            repo_root("/work/iris/apps/iris-relay"),
            Path::new("/work/iris")
        );
        assert_eq!(repo_root("/x"), Path::new(""));
    }

    #[test]
    fn a_missing_relay_is_a_skip_not_a_failure() {
        let dir = crate::scratch::Scratch::new("probe-relay").expect("scratch");
        let missing = run_against_relay(&dir.join("x.py"), dir.path(), vec!["a".into()], str::len);
        assert_eq!(missing, None);
    }

    #[test]
    fn the_same_seed_gives_the_same_numbers() {
        let (mut a, mut b) = (Rng::new(7), Rng::new(7));
        let first: Vec<u64> = (0..5).map(|_| a.next_u64()).collect();
        let again: Vec<u64> = (0..5).map(|_| b.next_u64()).collect();
        assert_eq!(first, again);
        assert_ne!(
            first,
            (0..5).map(|_| Rng::new(8).next_u64()).collect::<Vec<_>>()
        );
        assert_ne!(Rng::new(0).next_u64(), 0, "a zero seed does not stick");
    }

    #[test]
    fn below_stays_below_and_chance_follows_its_percent() {
        let mut rng = Rng::new(42);
        assert!((0..1000).all(|_| rng.below(7) < 7));
        assert_eq!(rng.below(0), 0);
        assert!((0..100).all(|_| !rng.chance(0)));
        assert!((0..100).all(|_| rng.chance(100)));
        let hits = (0..10_000).filter(|_| rng.chance(30)).count();
        assert!((2_500..3_500).contains(&hits), "{hits}");
    }

    #[test]
    fn a_helper_script_is_fed_lines_and_its_lines_come_back() {
        let dir = crate::scratch::Scratch::new("probe").expect("scratch");
        let script = dir.join("echo.py");
        std::fs::write(
            &script,
            "import sys\nfor line in sys.stdin:\n    print(line.strip().upper())\n",
        )
        .expect("write");
        let lines: Vec<String> = (0..500).map(|n| format!("line {n}")).collect();
        match run_python(&script, &[], lines.clone()) {
            Ok(Ran::Output(out)) => {
                assert_eq!(out.len(), 500);
                assert_eq!(out.first().map(String::as_str), Some("LINE 0"));
            }
            Ok(Ran::Skipped(why)) => println!("skipped: {why}"),
            Err(e) => panic!("{e}"),
        }
    }

    #[test]
    fn answers_lose_their_mark_and_hex_is_lower_case() {
        assert_eq!(hex(b"\n\xff"), "0aff");
        let dir = crate::scratch::Scratch::new("probe-answers").expect("scratch");
        let script = dir.join("mark.py");
        std::fs::write(
            &script,
            "import sys\nfor line in sys.stdin:\n    print('=')\n",
        )
        .expect("write");
        if let Some(out) = answers(&script, &[], vec!["a".into(), "b".into()]) {
            assert_eq!(out, ["", ""]);
        }
    }

    #[test]
    fn a_helper_that_fails_or_answers_short_is_an_error_with_its_complaint() {
        let dir = crate::scratch::Scratch::new("probe-bad").expect("scratch");
        let script = dir.join("bad.py");
        std::fs::write(
            &script,
            "import sys\nsys.stderr.write('boom\\n')\nsys.exit(3)\n",
        )
        .expect("write");
        match run_python(&script, &[], vec!["x".to_string()]) {
            Err(e) => assert!(e.contains("boom"), "{e}"),
            Ok(Ran::Skipped(_)) => {}
            Ok(Ran::Output(_)) => panic!("a failing helper is no output"),
        }
    }
}
