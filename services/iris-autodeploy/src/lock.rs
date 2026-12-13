//! The lock that keeps two ticks from overlapping.
//!
//! An exclusive `flock` on a file: the kernel drops it when the process ends, however it ends,
//! so a crashed tick never leaves a lock behind.

use std::fs::{File, OpenOptions, TryLockError};
use std::io;
use std::path::Path;

/// A held lock; it is released when this is dropped.
#[derive(Debug)]
pub struct Lock {
    _file: File,
}

/// Take the lock on `path`, creating the file (and its directory) when needed.
/// `Ok(None)` means another process holds it.
pub fn acquire(path: &Path) -> io::Result<Option<Lock>> {
    if let Some(dir) = path.parent() {
        std::fs::create_dir_all(dir)?;
    }
    let file = OpenOptions::new()
        .create(true)
        .truncate(false)
        .write(true)
        .open(path)?;
    match file.try_lock() {
        Ok(()) => Ok(Some(Lock { _file: file })),
        Err(TryLockError::WouldBlock) => Ok(None),
        Err(TryLockError::Error(e)) => Err(e),
    }
}

#[cfg(test)]
mod tests {
    use super::acquire;
    use iris_core::scratch::Scratch;

    #[test]
    fn a_second_holder_is_refused_until_the_first_lets_go() {
        let dir = Scratch::new("autodeploy-lock").unwrap();
        let path = dir.join("run/iris-autodeploy.lock");
        let first = acquire(&path).unwrap();
        assert!(first.is_some());
        assert!(acquire(&path).unwrap().is_none());
        drop(first);
        assert!(acquire(&path).unwrap().is_some());
    }
}
