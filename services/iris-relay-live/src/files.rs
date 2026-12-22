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

/// Take the spool file `path` for this relay: a rename to a private name, which only one process
/// can win. `None` when somebody else had it first.
pub fn claim(path: &Path) -> io::Result<Option<PathBuf>> {
    let private = path.with_file_name(format!(".{}{TAKEN}", name(path)));
    match fs::rename(path, &private) {
        Ok(()) => Ok(Some(private)),
        Err(e) if e.kind() == io::ErrorKind::NotFound => Ok(None),
        Err(e) => Err(e),
    }
}

/// The end of a claimed file's name.
const TAKEN: &str = ".taken";

/// Files a relay claimed and never finished (it was killed in between): kept in `notes`, never
/// acted on, since nobody can say how much of it was done.
pub fn recover(spool: &Path, notes: &Path) {
    let names = fs::read_dir(spool).into_iter().flatten().flatten();
    for entry in names {
        let name = entry.file_name().to_string_lossy().into_owned();
        let Some(session) = name.strip_prefix('.').and_then(|n| n.strip_suffix(TAKEN)) else {
            continue;
        };
        if fs::rename(entry.path(), notes.join(session)).is_ok() {
            log(&format!(
                "session {session} was cut off by a restart: kept, not run"
            ));
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use iris_core::scratch::Scratch;
    use std::sync::atomic::{AtomicUsize, Ordering};

    #[test]
    fn a_spool_file_is_claimed_once_however_many_try() {
        let dir = Scratch::new("claim").expect("scratch");
        let won = AtomicUsize::new(0);
        for n in 0..50 {
            let file = dir.join(format!("{n}.json"));
            fs::write(&file, "{}").expect("write");
            std::thread::scope(|s| {
                for _ in 0..4 {
                    s.spawn(|| {
                        if claim(&file).expect("claim").is_some() {
                            won.fetch_add(1, Ordering::SeqCst);
                        }
                    });
                }
            });
        }
        assert_eq!(won.load(Ordering::SeqCst), 50);
    }

    #[test]
    fn the_spool_has_one_holder() {
        let dir = Scratch::new("spool-lock").expect("scratch");
        let first = SpoolLock::take(dir.path()).expect("lock");
        assert!(first.is_some());
        assert!(SpoolLock::take(dir.path()).expect("lock").is_none());
        drop(first);
        assert!(SpoolLock::take(dir.path()).expect("lock").is_some());
    }

    #[test]
    fn a_claimed_file_left_behind_is_kept_and_not_run() {
        let dir = Scratch::new("recover").expect("scratch");
        let notes = dir.join("notes");
        fs::create_dir(&notes).expect("mkdir");
        fs::write(dir.join("7.json"), "{}").expect("write");
        claim(&dir.join("7.json")).expect("claim").expect("mine");
        recover(dir.path(), &notes);
        assert!(notes.join("7.json").exists());
        assert_eq!(iris_spool::list(dir.path()).expect("list").len(), 0);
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
