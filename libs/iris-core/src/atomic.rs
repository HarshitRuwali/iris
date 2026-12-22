//! Writing a file so that a reader sees either nothing (or the file that was there) or all of
//! it, and never a half-written one, and so that two writers never share a temp file.
//!
//! Three schemes, all through a temp file in the destination's own directory (so the last
//! step is a same-file-system rename or link) whose name is this process's alone:
//!
//! - [`write`], [`write_private`], [`write_mode`] and [`write_with`] replace the destination:
//!   write the temp file, `fsync` it, rename it over the destination. A failure removes the
//!   temp file and leaves the destination as it was. [`write_private`] gives the file mode
//!   0600 and [`write_mode`] any mode, set when the temp file is created and again before the
//!   first byte goes in, so the content is never readable by anyone else, not even through a
//!   file handle opened early.
//! - [`publish_new`] and [`publish_new_with`] never replace: the temp file is given the final
//!   name with a hard link ([`link_new`]), which fails when the name is taken. Nothing asks
//!   "does this name exist?" first, so another writer cannot slip in between the question and
//!   the answer. This is how the listener places a session in the spool for the relay.
//! - [`write_new`], [`temp_path`] and [`write_temp`] are the pieces of that second scheme.

use std::ffi::OsStr;
use std::fs::{DirBuilder, File, OpenOptions, Permissions};
use std::io::{self, Write};
use std::os::unix::fs::{DirBuilderExt, OpenOptionsExt, PermissionsExt};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};

/// Counts the temp files of this process, so two writes in one millisecond never share a name.
static TEMP_COUNT: AtomicU64 = AtomicU64::new(0);

/// How a temp file is written: [`write_new`] for real, something that fails in a test. It must
/// create the file new and leave nothing behind when it fails.
pub type WriteFile = fn(&Path, &[u8]) -> io::Result<()>;

/// The next number in this process's temp names.
fn next_count() -> u64 {
    TEMP_COUNT.fetch_add(1, Ordering::Relaxed)
}

/// The temp name of a file with extension `ext` in `dir`: `.<pid>-<n>.<ext>.tmp`. It is this
/// process's alone; the other programs that write in the same directory use other schemes.
pub fn temp_path<P: AsRef<Path> + ?Sized>(dir: &P, ext: &str) -> PathBuf {
    dir.as_ref().join(format!(
        ".{}-{}.{ext}.tmp",
        std::process::id(),
        next_count()
    ))
}

/// The temp name beside `dest`: `.<name>.<pid>-<n>.tmp`.
pub fn temp_path_for(dest: &Path) -> PathBuf {
    let name = dest
        .file_name()
        .unwrap_or_else(|| OsStr::new("file"))
        .to_string_lossy();
    dest.with_file_name(format!(
        ".{name}.{}-{}.tmp",
        std::process::id(),
        next_count()
    ))
}

/// Write `bytes` to the new file `path`. It fails when the file exists, so a temp name that is
/// somehow taken is never written over; a file that could not be written whole is removed.
pub fn write_new(path: &Path, bytes: &[u8]) -> io::Result<()> {
    let mut file = OpenOptions::new().write(true).create_new(true).open(path)?;
    let written = file.write_all(bytes);
    if written.is_err() {
        let _ = std::fs::remove_file(path);
    }
    written
}

/// Give the file `tmp` the name `dest` unless a file has it: a hard link, which fails when `dest`
/// exists instead of replacing it. `Ok(true)` when `dest` is now `tmp`'s file, `Ok(false)` when
/// the name is taken.
pub fn link_new<P: AsRef<Path>>(tmp: &Path, dest: P) -> io::Result<bool> {
    match std::fs::hard_link(tmp, dest) {
        Ok(()) => Ok(true),
        Err(e) if e.kind() == io::ErrorKind::AlreadyExists => Ok(false),
        Err(e) => Err(e),
    }
}

/// Most temp names tried by [`write_temp`]. A taken one is a file left by an earlier process that
/// had this pid and died between its write and its cleanup; more than a few in a row is not that.
const TEMP_TRIES: usize = 8;

/// Write `bytes` (through `write`) to a new temp file with extension `ext` in `dir` and return its
/// path. A temp name that is taken is skipped for the next one, and the file that has it is left
/// alone: it is not this process's. `write` must leave no file behind when it fails, as
/// [`write_new`] does, or the caller cannot clean up after it.
pub fn write_temp(dir: &Path, ext: &str, bytes: &[u8], write: WriteFile) -> io::Result<PathBuf> {
    let mut tries = 1;
    loop {
        let tmp = temp_path(dir, ext);
        match write(&tmp, bytes) {
            Ok(()) => return Ok(tmp),
            Err(e) if e.kind() == io::ErrorKind::AlreadyExists && tries < TEMP_TRIES => tries += 1,
            Err(e) => return Err(e),
        }
    }
}

/// Write `bytes` (through `write`) under a temp name ([`write_temp`]) and give the file the name
/// `dest` unless a file has it ([`link_new`]); the temp name is gone again when this returns.
/// `Ok(false)` when `dest` is taken. The temp name ends in `dest`'s extension.
pub fn publish_new_with(dest: &Path, bytes: &[u8], write: WriteFile) -> io::Result<bool> {
    let dir = dest
        .parent()
        .filter(|d| !d.as_os_str().is_empty())
        .unwrap_or_else(|| Path::new("."));
    let ext = dest.extension().and_then(OsStr::to_str).unwrap_or("new");
    let tmp = write_temp(dir, ext, bytes, write)?;
    let linked = link_new(&tmp, dest);
    let _ = std::fs::remove_file(&tmp);
    linked
}

/// [`publish_new_with`] writing the temp file for real.
pub fn publish_new(dest: &Path, bytes: &[u8]) -> io::Result<bool> {
    publish_new_with(dest, bytes, write_new)
}

/// Create the temp file `path` (it must not exist) with `mode` when there is one: given at
/// creation, so the file is never wider than `mode`, and set again so a umask cannot make it
/// narrower. Both happen before the caller writes anything.
fn create_temp(path: &Path, mode: Option<u32>) -> io::Result<File> {
    let mut options = OpenOptions::new();
    options.write(true).create_new(true);
    if let Some(mode) = mode {
        options.mode(mode);
    }
    let file = options.open(path)?;
    if let Some(mode) = mode {
        file.set_permissions(Permissions::from_mode(mode))?;
    }
    Ok(file)
}

/// Ask for the directory of `dest` to be flushed, so the rename survives a crash. Best effort:
/// a file system that cannot is not a reason to fail a write that has already happened.
fn sync_parent(dest: &Path) {
    let dir = dest
        .parent()
        .filter(|d| !d.as_os_str().is_empty())
        .unwrap_or_else(|| Path::new("."));
    if let Ok(handle) = File::open(dir) {
        let _ = handle.sync_all();
    }
}

/// Fill the temp file, flush it to disk and rename it over `dest`.
fn replace<F>(temp: &Path, dest: &Path, mode: Option<u32>, fill: F) -> io::Result<()>
where
    F: FnOnce(&mut File) -> io::Result<()>,
{
    let mut file = create_temp(temp, mode)?;
    fill(&mut file)?;
    file.sync_all()?;
    drop(file);
    std::fs::rename(temp, dest)?;
    sync_parent(dest);
    Ok(())
}

/// Replace the file `dest` with what `fill` writes into a temp file beside it. The temp file
/// has `mode` from the moment it exists, when one is given, and `fill` is called only after
/// that. If anything fails the temp file is removed and `dest` is untouched.
pub fn write_with<F>(dest: &Path, mode: Option<u32>, fill: F) -> io::Result<()>
where
    F: FnOnce(&mut File) -> io::Result<()>,
{
    let temp = temp_path_for(dest);
    let result = replace(&temp, dest, mode, fill);
    if result.is_err() {
        let _ = std::fs::remove_file(&temp);
    }
    result
}

/// Replace the file `dest` with `bytes`; a new file gets the default mode.
pub fn write(dest: &Path, bytes: &[u8]) -> io::Result<()> {
    write_with(dest, None, |file| file.write_all(bytes))
}

/// Replace the file `dest` with `bytes`, as a file with exactly the permission bits `mode`.
pub fn write_mode(dest: &Path, bytes: &[u8], mode: u32) -> io::Result<()> {
    write_with(dest, Some(mode), |file| file.write_all(bytes))
}

/// Replace the file `dest` with `bytes`, readable and writable by its owner only (0600).
pub fn write_private(dest: &Path, bytes: &[u8]) -> io::Result<()> {
    write_mode(dest, bytes, 0o600)
}

/// Make `dir` when it is missing: 0700 for the directory itself, its parents with the default
/// mode. One that is already there is left as it is.
pub fn private_dir(dir: &Path) -> io::Result<()> {
    if dir.is_dir() {
        return Ok(());
    }
    if let Some(parent) = dir.parent().filter(|p| !p.as_os_str().is_empty()) {
        std::fs::create_dir_all(parent)?;
    }
    match DirBuilder::new().mode(0o700).create(dir) {
        Err(e) if e.kind() != io::ErrorKind::AlreadyExists => Err(e),
        _ => Ok(()),
    }
}

/// The exclusive `flock` on `path`, held while the file is open. With `wait` off, `Ok(None)`
/// when someone else holds it.
pub fn lock_file(path: &Path, wait: bool) -> io::Result<Option<File>> {
    let file = OpenOptions::new()
        .write(true)
        .create(true)
        .truncate(true)
        .open(path)?;
    if wait {
        file.lock()?;
        return Ok(Some(file));
    }
    match file.try_lock() {
        Ok(()) => Ok(Some(file)),
        Err(std::fs::TryLockError::WouldBlock) => Ok(None),
        Err(std::fs::TryLockError::Error(e)) => Err(e),
    }
}

#[cfg(test)]
mod tests {
    use super::{
        link_new, publish_new, publish_new_with, temp_path, temp_path_for, write, write_mode,
        write_new, write_private, write_with,
    };
    use crate::scratch::Scratch;
    use std::io::{self, Write};
    use std::os::unix::fs::PermissionsExt;
    use std::path::Path;

    fn scratch(tag: &str) -> Scratch {
        Scratch::new(tag).expect("a scratch directory")
    }

    /// What is in `dir`, by name.
    fn listing(dir: &Path) -> Vec<String> {
        let mut found = Vec::new();
        for entry in std::fs::read_dir(dir).expect("a readable directory") {
            found.push(
                entry
                    .expect("an entry")
                    .file_name()
                    .to_string_lossy()
                    .into_owned(),
            );
        }
        found.sort();
        found
    }

    fn mode_of(path: &Path) -> u32 {
        std::fs::metadata(path)
            .expect("a file")
            .permissions()
            .mode()
            & 0o7777
    }

    #[test]
    fn temp_names_are_this_processes_own_and_never_repeat() {
        let (a, b) = (
            temp_path("/spool", "json"),
            temp_path(Path::new("/spool"), "json"),
        );
        assert_ne!(a, b);
        let pid = std::process::id().to_string();
        for p in [&a, &b] {
            let name = p.file_name().unwrap().to_string_lossy().to_string();
            assert!(
                name.starts_with(&format!(".{pid}-")) && name.ends_with(".json.tmp"),
                "{name}"
            );
            assert_eq!(p.parent(), Some(Path::new("/spool")));
        }
        let beside = temp_path_for(Path::new("/etc/iris/env"));
        let name = beside.file_name().unwrap().to_string_lossy().to_string();
        assert!(
            name.starts_with(".env.") && name.ends_with(".tmp") && name.contains(&pid),
            "{name}"
        );
        assert_eq!(beside.parent(), Some(Path::new("/etc/iris")));
    }

    #[test]
    fn write_replaces_a_file_whole_and_leaves_no_temp_file() {
        let dir = scratch("replace");
        let dest = dir.join("state.json");
        write(&dest, b"first").unwrap();
        write(&dest, b"second, longer").unwrap();
        assert_eq!(std::fs::read(&dest).unwrap(), b"second, longer");
        assert_eq!(listing(dir.path()), ["state.json"]);
    }

    #[test]
    fn a_failed_write_leaves_the_old_file_and_no_temp_file() {
        let dir = scratch("failed");
        let dest = dir.join("state.json");
        write(&dest, b"old").unwrap();
        let error = write_with(&dest, None, |file| {
            file.write_all(b"half of the new con")?;
            Err(io::Error::other("disk went away"))
        })
        .unwrap_err();
        assert_eq!(error.to_string(), "disk went away");
        assert_eq!(std::fs::read(&dest).unwrap(), b"old");
        assert_eq!(listing(dir.path()), ["state.json"]);
    }

    #[test]
    fn a_destination_in_a_missing_directory_is_an_error_not_a_panic() {
        let error = write(Path::new("/nonexistent-dir/iris/x"), b"x").unwrap_err();
        assert_eq!(error.kind(), io::ErrorKind::NotFound);
    }

    #[test]
    fn a_private_file_is_0600_and_so_is_its_replacement() {
        let dir = scratch("private");
        let dest = dir.join("secret");
        write_private(&dest, b"one").unwrap();
        assert_eq!(mode_of(&dest), 0o600);
        // replacing a looser file gives the new one the mode asked for
        std::fs::set_permissions(&dest, std::fs::Permissions::from_mode(0o644)).unwrap();
        write_private(&dest, b"two").unwrap();
        assert_eq!(
            (mode_of(&dest), std::fs::read(&dest).unwrap()),
            (0o600, b"two".to_vec())
        );
        write_mode(&dest, b"three", 0o640).unwrap();
        assert_eq!(mode_of(&dest), 0o640);
    }

    /// The mode the temp file has at the moment `fill` is called, which is before any byte of
    /// the content is written.
    fn mode_when_filled(dest: &Path, mode: u32) -> u32 {
        let mut seen = 0;
        write_with(dest, Some(mode), |file| {
            seen = file.metadata()?.permissions().mode() & 0o7777;
            Ok(())
        })
        .unwrap();
        seen
    }

    #[test]
    fn the_mode_is_in_place_before_the_first_byte_is_written() {
        let dir = scratch("mode-first");
        for mode in [0o600, 0o640, 0o604] {
            assert_eq!(
                mode_when_filled(&dir.join(format!("f{mode:o}")), mode),
                mode,
                "mode {mode:o}"
            );
        }
    }

    #[test]
    fn writers_racing_on_one_file_never_leave_a_torn_or_missing_file() {
        let dir = scratch("race");
        let dest = dir.join("shared");
        std::thread::scope(|scope| {
            for writer in 0..8u8 {
                let dest = &dest;
                scope.spawn(move || {
                    for round in 0..40u8 {
                        write_private(dest, &vec![writer; 4096 + usize::from(round)]).unwrap();
                        let read = std::fs::read(dest).unwrap();
                        let first = read[0];
                        assert!(read.iter().all(|b| *b == first), "a torn file");
                    }
                });
            }
        });
        assert_eq!(listing(dir.path()), ["shared"]);
    }

    #[test]
    fn write_new_refuses_a_name_that_is_taken_and_keeps_its_content() {
        let dir = scratch("create-new");
        let taken = dir.join("x.tmp");
        write_new(&taken, b"first").unwrap();
        let second = write_new(&taken, b"second");
        assert_eq!(second.unwrap_err().kind(), io::ErrorKind::AlreadyExists);
        assert_eq!(std::fs::read(&taken).unwrap(), b"first");
        write_new(&dir.join("y.tmp"), b"").unwrap();
        assert_eq!(listing(dir.path()), ["x.tmp", "y.tmp"]);
    }

    #[test]
    fn a_hard_link_never_replaces_the_file_that_has_the_name() {
        let dir = scratch("link");
        let (tmp, dest) = (dir.join("tmp"), dir.join("final"));
        std::fs::write(&tmp, "mine").unwrap();
        assert!(link_new(&tmp, &dest).unwrap());
        assert_eq!(std::fs::read_to_string(&dest).unwrap(), "mine");
        let other = dir.join("other");
        std::fs::write(&other, "theirs").unwrap();
        assert!(!link_new(&other, &dest).unwrap(), "the name is taken");
        assert_eq!(std::fs::read_to_string(&dest).unwrap(), "mine");
        assert!(
            link_new(&dir.join("absent"), dir.join("elsewhere")).is_err(),
            "a missing source is an error"
        );
    }

    #[test]
    fn publishing_a_new_file_leaves_no_temp_file_and_never_replaces() {
        let dir = scratch("publish");
        let dest = dir.join("100.json");
        assert!(publish_new(&dest, b"first").unwrap());
        assert!(!publish_new(&dest, b"second").unwrap(), "the name is taken");
        assert_eq!(std::fs::read(&dest).unwrap(), b"first");
        assert_eq!(listing(dir.path()), ["100.json"]);
    }

    fn json_fails(path: &Path, bytes: &[u8]) -> io::Result<()> {
        match path.to_string_lossy().ends_with(".json.tmp") {
            true => Err(io::Error::other("no space left on device")),
            false => write_new(path, bytes),
        }
    }

    #[test]
    fn a_publish_whose_write_fails_is_an_error_and_leaves_nothing() {
        let dir = scratch("publish-fails");
        let error = publish_new_with(&dir.join("1.json"), b"x", json_fails).unwrap_err();
        assert_eq!(error.to_string(), "no space left on device");
        assert!(listing(dir.path()).is_empty());
    }

    #[test]
    fn publishers_racing_for_one_name_have_exactly_one_winner() {
        let dir = scratch("publish-race");
        let dest = dir.join("0.json");
        let wins: usize = std::thread::scope(|scope| {
            let all: Vec<_> = (0..8u8)
                .map(|writer| {
                    let dest = &dest;
                    scope.spawn(move || publish_new(dest, &[writer; 64]).unwrap())
                })
                .collect();
            all.into_iter()
                .map(|h| usize::from(h.join().unwrap()))
                .sum()
        });
        assert_eq!(wins, 1);
        let body = std::fs::read(&dest).unwrap();
        assert!(body.len() == 64 && body.iter().all(|b| *b == body[0]));
        assert_eq!(listing(dir.path()), ["0.json"]);
    }
}
