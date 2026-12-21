//! inotify on the room directory and the two day directories that count, so the daemon sleeps
//! until the listener puts a file there.

use std::ffi::CString;
use std::io;
use std::os::fd::{AsRawFd, FromRawFd, OwnedFd};
use std::os::unix::ffi::OsStrExt;
use std::path::{Path, PathBuf};
use std::time::Duration;

/// A name appearing in the room: a day directory.
const ROOM_MASK: u32 = libc::IN_CREATE | libc::IN_MOVED_TO | GONE_MASK;
/// A json linked, renamed or finished being written into a day directory.
const DAY_MASK: u32 = libc::IN_CREATE | libc::IN_MOVED_TO | libc::IN_CLOSE_WRITE | GONE_MASK;
const GONE_MASK: u32 = libc::IN_DELETE_SELF | libc::IN_MOVE_SELF;
const HEADER: usize = std::mem::size_of::<libc::inotify_event>();

/// What a wait brought.
#[derive(Debug, Default)]
pub struct Events {
    /// (day directory, name) of the files that appeared.
    pub files: Vec<(PathBuf, String)>,
    /// Events were lost or the tree changed: list the directories.
    pub rescan: bool,
}

struct Watch {
    id: i32,
    path: PathBuf,
}

pub struct Watcher {
    fd: OwnedFd,
    room: Option<Watch>,
    days: Vec<Watch>,
    /// A day directory is there but could not be watched.
    unwatched: bool,
}

impl Watcher {
    pub fn new() -> io::Result<Watcher> {
        // SAFETY: inotify_init1 takes flags and returns a new descriptor or -1.
        let fd = unsafe { libc::inotify_init1(libc::IN_CLOEXEC | libc::IN_NONBLOCK) };
        if fd < 0 {
            return Err(io::Error::last_os_error());
        }
        // SAFETY: the descriptor is new and nothing else owns it.
        let fd = unsafe { OwnedFd::from_raw_fd(fd) };
        Ok(Watcher {
            fd,
            room: None,
            days: Vec::new(),
            unwatched: false,
        })
    }

    fn add(&self, path: &Path, mask: u32) -> Option<Watch> {
        let name = CString::new(path.as_os_str().as_bytes()).ok()?;
        // SAFETY: `name` is a NUL-terminated string that outlives the call.
        let id = unsafe {
            libc::inotify_add_watch(self.fd.as_raw_fd(), name.as_ptr(), mask | libc::IN_ONLYDIR)
        };
        (id >= 0).then(|| Watch {
            id,
            path: path.to_path_buf(),
        })
    }

    fn remove(&self, id: i32) {
        // SAFETY: removing a watch takes two integers; a stale id only returns an error.
        unsafe { libc::inotify_rm_watch(self.fd.as_raw_fd(), id) };
    }

    /// Whether every directory that counts and exists is watched, so nothing can arrive
    /// unannounced.
    pub fn complete(&self) -> bool {
        self.room.is_some() && !self.unwatched
    }

    /// Watch `room` and its directories `days`, dropping other days. `true` when a watch is
    /// new, so what is already there has to be listed.
    pub fn follow(&mut self, room: &Path, days: &[String]) -> bool {
        let mut added = false;
        if self.room.is_none() {
            self.room = self.add(room, ROOM_MASK);
            added = self.room.is_some();
        }
        let wanted: Vec<PathBuf> = days.iter().map(|d| room.join(d)).collect();
        for watch in self.days.iter().filter(|w| !wanted.contains(&w.path)) {
            self.remove(watch.id);
        }
        self.days.retain(|w| wanted.contains(&w.path));
        self.unwatched = false;
        for path in wanted {
            if self.days.iter().all(|w| w.path != path) {
                if let Some(watch) = self.add(&path, DAY_MASK) {
                    self.days.push(watch);
                    added = true;
                } else {
                    self.unwatched |= path.is_dir();
                }
            }
        }
        added
    }

    /// Sleep until something happens or `timeout` passes.
    pub fn wait(&mut self, timeout: Duration) -> Events {
        let mut ready = libc::pollfd {
            fd: self.fd.as_raw_fd(),
            events: libc::POLLIN,
            revents: 0,
        };
        let millis = i32::try_from(timeout.as_millis()).unwrap_or(i32::MAX);
        // SAFETY: one pollfd, and the count says one.
        let found = unsafe { libc::poll(&mut ready, 1, millis) };
        let mut events = Events::default();
        if found > 0 {
            self.read_all(&mut events);
        }
        events
    }

    fn read_all(&mut self, events: &mut Events) {
        let mut buffer = [0_u8; 4096];
        loop {
            // SAFETY: the pointer and length are those of `buffer`.
            let got = unsafe {
                libc::read(
                    self.fd.as_raw_fd(),
                    buffer.as_mut_ptr().cast(),
                    buffer.len(),
                )
            };
            let Ok(got @ 1..) = usize::try_from(got) else {
                return;
            };
            let mut rest = buffer.get(..got).unwrap_or_default();
            while rest.len() >= HEADER {
                // SAFETY: at least a header's worth of bytes, read without assuming alignment.
                let event: libc::inotify_event =
                    unsafe { std::ptr::read_unaligned(rest.as_ptr().cast()) };
                let end = HEADER.saturating_add(event.len as usize).min(rest.len());
                let name = rest.get(HEADER..end).unwrap_or_default();
                self.take(event.wd, event.mask, name, events);
                rest = rest.get(end..).unwrap_or_default();
            }
        }
    }

    fn take(&mut self, id: i32, mask: u32, name: &[u8], events: &mut Events) {
        if mask & libc::IN_Q_OVERFLOW != 0 {
            events.rescan = true;
            return;
        }
        if mask & (GONE_MASK | libc::IN_IGNORED) != 0 {
            if self.room.as_ref().is_some_and(|w| w.id == id) {
                self.room = None;
                events.rescan = true;
            }
            self.days.retain(|w| w.id != id);
            return;
        }
        if self.room.as_ref().is_some_and(|w| w.id == id) {
            events.rescan = true;
            return;
        }
        let text = name.split(|&b| b == 0).next().unwrap_or_default();
        let day = self.days.iter().find(|w| w.id == id);
        if let (Some(watch), Ok(text)) = (day, std::str::from_utf8(text)) {
            events.files.push((watch.path.clone(), text.to_string()));
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use iris_core::scratch::Scratch;
    use std::fs;

    const SOON: Duration = Duration::from_secs(5);

    #[test]
    fn a_new_day_and_a_new_file_are_told() {
        let dir = Scratch::new("judge-watch").expect("scratch");
        let room = dir.join("room");
        let days = ["2026-01-01".to_string()];
        let mut watcher = Watcher::new().expect("inotify");
        assert!(!watcher.follow(&room, &days), "no room yet");
        assert!(!watcher.complete());
        fs::create_dir(&room).expect("room");
        assert!(watcher.follow(&room, &days));
        let day = room.join("2026-01-01");
        fs::create_dir(&day).expect("day");
        assert!(watcher.wait(SOON).rescan);
        assert!(watcher.follow(&room, &days));
        fs::write(dir.join("tmp"), b"{}").expect("tmp");
        fs::hard_link(dir.join("tmp"), day.join("7.json")).expect("link");
        assert_eq!(watcher.wait(SOON).files, [(day.clone(), "7.json".into())]);
        fs::rename(dir.join("tmp"), day.join("8.json")).expect("rename");
        assert_eq!(watcher.wait(SOON).files, [(day.clone(), "8.json".into())]);
        fs::remove_dir_all(&room).expect("remove");
        assert!(watcher.wait(SOON).rescan);
        assert!(!watcher.complete());
    }
}
