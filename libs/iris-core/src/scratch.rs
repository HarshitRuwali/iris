//! A scratch directory for a program's own tests: a fresh, empty directory under the system
//! temporary directory that is removed, with everything in it, when the value is dropped.
//!
//! The name holds the process id and a counter, so tests running in parallel (and a test
//! binary run twice at once) never share one. Tests use this instead of the real home, the real
//! runtime directory or a fixed path.

use std::io;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};

/// Counts the scratch directories of this process.
static COUNT: AtomicU64 = AtomicU64::new(0);

/// A scratch directory, removed when it is dropped.
#[derive(Debug)]
pub struct Scratch {
    dir: PathBuf,
}

impl Scratch {
    /// Create a scratch directory whose name starts with `tag`.
    pub fn new(tag: &str) -> io::Result<Scratch> {
        let n = COUNT.fetch_add(1, Ordering::Relaxed);
        let dir = std::env::temp_dir().join(format!("iris-{tag}-{}-{n}", std::process::id()));
        std::fs::create_dir_all(&dir)?;
        Ok(Scratch { dir })
    }

    /// The directory.
    pub fn path(&self) -> &Path {
        &self.dir
    }

    /// `name` inside the directory.
    pub fn join(&self, name: impl AsRef<Path>) -> PathBuf {
        self.dir.join(name)
    }

    /// The names of the entries directly in the directory, sorted: what a test compares before and
    /// after to show that a program created or removed nothing.
    pub fn names(&self) -> Vec<String> {
        names_in(&self.dir)
    }
}

/// The names of the entries directly in `dir`, sorted; none when it cannot be read.
pub fn names_in(dir: &Path) -> Vec<String> {
    let mut all: Vec<String> = std::fs::read_dir(dir)
        .into_iter()
        .flatten()
        .filter_map(Result::ok)
        .map(|entry| entry.file_name().to_string_lossy().into_owned())
        .collect();
    all.sort();
    all
}

impl AsRef<Path> for Scratch {
    fn as_ref(&self) -> &Path {
        &self.dir
    }
}

impl Drop for Scratch {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.dir);
    }
}

#[cfg(test)]
mod tests {
    use super::Scratch;

    #[test]
    fn the_names_are_the_entries_directly_inside_sorted() {
        let dir = Scratch::new("scratch-names").unwrap();
        assert_eq!(dir.names(), Vec::<String>::new());
        for name in ["b.txt", ".hidden", "a.txt"] {
            std::fs::write(dir.join(name), "x").unwrap();
        }
        std::fs::create_dir_all(dir.join("sub/deeper")).unwrap();
        assert_eq!(dir.names(), [".hidden", "a.txt", "b.txt", "sub"]);
    }

    #[test]
    fn each_scratch_directory_is_new_empty_and_gone_when_dropped() {
        let first = Scratch::new("scratch-test").unwrap();
        let second = Scratch::new("scratch-test").unwrap();
        assert_ne!(first.path(), second.path());
        assert_eq!(std::fs::read_dir(first.path()).unwrap().count(), 0);
        let file = first.join("inner/file");
        std::fs::create_dir_all(file.parent().unwrap()).unwrap();
        std::fs::write(&file, "x").unwrap();
        let kept = first.path().to_path_buf();
        drop(first);
        assert!(!kept.exists(), "the directory and its contents are removed");
        assert!(second.path().is_dir());
        let name = second
            .path()
            .file_name()
            .unwrap()
            .to_string_lossy()
            .into_owned();
        assert!(name.starts_with("iris-scratch-test-"), "{name}");
    }
}
