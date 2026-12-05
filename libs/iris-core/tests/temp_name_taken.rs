//! A temp name of this process that is already taken (a file left by an earlier process with
//! the same pid, which crashed between its write and its cleanup) must not fail a publish: the
//! listener would lose the session. This is its own test binary, with one test, so the counter
//! in the temp names is this test's alone and the next name can be planted before it is used.

use iris_core::atomic::{publish_new, temp_path};
use iris_core::scratch::Scratch;

#[test]
fn a_temp_name_left_by_a_dead_process_is_skipped_not_fatal() {
    let dir = Scratch::new("temp-name-taken").expect("scratch");
    // `.<pid>-<n>.json.tmp`: take one name to learn `n`, then plant the next two
    let probe = temp_path(dir.path(), "json");
    let name = probe
        .file_name()
        .expect("a name")
        .to_string_lossy()
        .into_owned();
    let (head, rest) = name.split_once('-').expect("pid-n");
    let n: u64 = rest
        .split('.')
        .next()
        .expect("n")
        .parse()
        .expect("a number");
    let planted: Vec<_> = (1..=2)
        .map(|k| dir.join(format!("{head}-{}.json.tmp", n + k)))
        .collect();
    for path in &planted {
        std::fs::write(path, b"left by a dead process").expect("plant");
    }
    let dest = dir.join("1700000000000.json");
    assert!(publish_new(&dest, b"{}").expect("a taken temp name is skipped"));
    assert_eq!(std::fs::read(&dest).expect("published"), b"{}");
    for path in &planted {
        assert_eq!(
            std::fs::read(path).expect("left alone"),
            b"left by a dead process",
            "a file this process did not write is never touched"
        );
    }
}
