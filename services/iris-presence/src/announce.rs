//! Writing an announce file: `{"announce": "<text>"}` as `<ms>.json`, which the relay says at
//! once and deletes. The same file `iris_morning.write_announce` writes, byte for byte.
//!
//! The listener and other programs write into the same directory, even in the same
//! millisecond, so the file is written under a temp name of this process's own and given its
//! name with a hard link, which never replaces a name another writer has taken: when the name
//! is taken the next millisecond is tried. The relay therefore never reads half a file, and
//! never loses one.

use iris_core::atomic::publish_new;
use iris_core::text::push_json_escaped;
use std::io;
use std::path::{Path, PathBuf};

/// The file body for `text`: `json.dumps({"announce": text})`.
pub fn body(text: &str) -> String {
    let mut out = String::from("{\"announce\": \"");
    push_json_escaped(&mut out, text);
    out.push_str("\"}");
    out
}

/// Write the announce file for `text` into `spool` (created when it is missing) as the first
/// free `<ms>.json` from `now_ms` on, and return its path.
pub fn write(spool: &Path, text: &str, now_ms: u64) -> io::Result<PathBuf> {
    std::fs::create_dir_all(spool)?;
    let bytes = body(text).into_bytes();
    let mut ms = now_ms;
    loop {
        let dest = spool.join(format!("{ms}.json"));
        if publish_new(&dest, &bytes)? {
            return Ok(dest);
        }
        ms += 1;
    }
}

#[cfg(test)]
mod tests {
    use super::{body, write};
    use iris_core::scratch::Scratch;
    use std::fs;

    #[test]
    fn the_body_is_json_dumps_of_the_announce() {
        assert_eq!(body("Welcome back."), r#"{"announce": "Welcome back."}"#);
        assert_eq!(body("a\"b\u{e9}"), "{\"announce\": \"a\\\"b\\u00e9\"}");
    }

    #[test]
    fn a_taken_name_is_never_replaced_the_next_millisecond_is_used() {
        let dir = Scratch::new("announce").unwrap();
        let spool = dir.join("spool");
        fs::create_dir_all(&spool).unwrap();
        fs::write(spool.join("1000000.json"), "the listener's session").unwrap();
        let path = write(&spool, "Welcome back.", 1_000_000).unwrap();
        assert_eq!(path, spool.join("1000001.json"));
        assert_eq!(
            fs::read_to_string(spool.join("1000000.json")).unwrap(),
            "the listener's session"
        );
        assert_eq!(
            fs::read_to_string(&path).unwrap(),
            r#"{"announce": "Welcome back."}"#
        );
        let mut names = dir_names(&spool);
        names.sort();
        assert_eq!(names, ["1000000.json", "1000001.json"]);
    }

    #[test]
    fn a_missing_spool_is_created_and_no_temp_file_is_left() {
        let dir = Scratch::new("announce-new").unwrap();
        let spool = dir.join("a/b");
        write(&spool, "x", 5).unwrap();
        assert_eq!(dir_names(&spool), ["5.json"]);
    }

    fn dir_names(dir: &std::path::Path) -> Vec<String> {
        fs::read_dir(dir)
            .unwrap()
            .map(|e| e.unwrap().file_name().to_string_lossy().into_owned())
            .collect()
    }
}
