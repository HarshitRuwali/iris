//! The control files beside the spool, and small whole-file writes for other programs.

use std::fs::{self, File, OpenOptions};
use std::io::{self, Write};
use std::os::unix::fs::{DirBuilderExt, OpenOptionsExt};
use std::path::{Path, PathBuf};
use std::time::UNIX_EPOCH;

use crate::clock::log;
use crate::fault::io_kind;

/// Make `path` exist, touched now.
pub fn touch(path: &Path) -> io::Result<()> {
    let file = OpenOptions::new().create(true).append(true).open(path)?;
    file.set_modified(std::time::SystemTime::now())
}

/// Delete `path`; none is fine.
pub fn remove(path: &Path) -> io::Result<()> {
    match fs::remove_file(path) {
        Err(e) if e.kind() != io::ErrorKind::NotFound => Err(e),
        _ => Ok(()),
    }
}

/// Touch a control file; a failure is logged.
pub fn signal(path: &Path) {
    if let Err(e) = touch(path) {
        log(&format!("cannot touch {}: {}", name(path), io_kind(&e)));
    }
}

/// Delete a control file, or the empty directory that took its name. False when it stays.
pub fn clear(path: &Path) -> bool {
    let gone = match fs::symlink_metadata(path) {
        Ok(meta) if meta.is_dir() => fs::remove_dir(path),
        _ => remove(path),
    };
    if let Err(e) = &gone {
        log(&format!("cannot remove {}: {}", name(path), io_kind(e)));
    }
    gone.is_ok()
}

fn name(path: &Path) -> String {
    let name = path.file_name().unwrap_or_default();
    name.to_string_lossy().into_owned()
}

/// Unix seconds of the last change of `path`.
pub fn changed_at(path: &Path) -> Option<f64> {
    let at = fs::metadata(path).ok()?.modified().ok()?;
    Some(at.duration_since(UNIX_EPOCH).ok()?.as_secs_f64())
}

/// Create `dir` and its missing parents, private.
pub fn private_dir(dir: &Path) -> io::Result<()> {
    fs::DirBuilder::new()
        .recursive(true)
        .mode(0o700)
        .create(dir)
}

/// Append `line` to the private file `path`.
pub fn append(path: &Path, line: &str) -> io::Result<()> {
    let mut file = OpenOptions::new()
        .create(true)
        .append(true)
        .mode(0o600)
        .open(path)?;
    file.write_all(format!("{line}\n").as_bytes())
}

/// The spool, held by this process alone. Both relays take the same lock on the spool directory
/// before they look into it, and the kernel drops it when the process ends, so two relays can
/// never serve one spool.
pub struct SpoolLock(#[allow(dead_code)] File);

impl SpoolLock {
    /// Take the lock, `None` when another process holds it.
    pub fn take(spool: &Path) -> io::Result<Option<SpoolLock>> {
        use std::os::fd::AsRawFd;
        let dir = File::open(spool)?;
        // SAFETY: the descriptor is open for the length of the call.
        if unsafe { libc::flock(dir.as_raw_fd(), libc::LOCK_EX | libc::LOCK_NB) } == 0 {
            return Ok(Some(SpoolLock(dir)));
        }
        let e = io::Error::last_os_error();
        if e.kind() == io::ErrorKind::WouldBlock {
            return Ok(None);
        }
        Err(e)
    }
}

/// Take the spool file `path` for this relay by moving it to `notes`, which only one process can
/// do; its place there. `None` when somebody else had it first. Nothing is left in the spool, so
/// a relay that is killed while it handles a session leaves it kept and not run.
pub fn claim(path: &Path, notes: &Path) -> io::Result<Option<PathBuf>> {
    let kept = notes.join(path.file_name().unwrap_or_default());
    match fs::rename(path, &kept) {
        Ok(()) => Ok(Some(kept)),
        Err(e) if e.kind() == io::ErrorKind::NotFound => Ok(None),
        Err(e) => Err(e),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::atomic::{AtomicUsize, Ordering::SeqCst};

    use iris_core::scratch::Scratch;

    #[test]
    fn a_spool_file_is_claimed_once_however_many_try() {
        let dir = Scratch::new("claim").expect("scratch");
        let notes = dir.join("notes");
        fs::create_dir(&notes).expect("mkdir");
        let won = AtomicUsize::new(0);
        for n in 0..50 {
            let file = dir.join(format!("{n}.json"));
            fs::write(&file, "{}").expect("write");
            std::thread::scope(|s| {
                for _ in 0..4 {
                    s.spawn(|| {
                        if claim(&file, &notes).expect("claim").is_some() {
                            won.fetch_add(1, SeqCst);
                        }
                    });
                }
            });
        }
        assert_eq!(won.load(SeqCst), 50);
    }

    #[test]
    fn the_spool_has_one_holder() {
        let dir = Scratch::new("spool-lock").expect("scratch");
        let first = SpoolLock::take(dir.path()).expect("lock");
        assert!(first.is_some());
        assert!(SpoolLock::take(dir.path()).expect("lock").is_none());
        drop(first);
        // a child that another test is just starting holds a copy of the lock until its exec
        let again = (0..200).any(|_| {
            std::thread::sleep(std::time::Duration::from_millis(5));
            SpoolLock::take(dir.path()).expect("lock").is_some()
        });
        assert!(again);
    }

    #[test]
    fn a_control_file_of_any_shape_goes() {
        let dir = Scratch::new("control").expect("scratch");
        fs::create_dir(dir.join(".duck")).expect("mkdir");
        assert!(clear(&dir.join(".duck")) && clear(&dir.join(".duck")));
        signal(&dir.join(".arm"));
        assert!(changed_at(&dir.join(".arm")).is_some());
    }
}
