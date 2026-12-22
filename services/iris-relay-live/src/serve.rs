//! The serve loop: take the oldest session from the spool, then the things that are due. It wakes
//! when a file appears in the spool, and a few times a second for what depends on the time.

use std::collections::HashSet;
use std::ffi::{CString, OsString};
use std::os::fd::{AsRawFd, FromRawFd, OwnedFd};
use std::os::unix::ffi::OsStrExt;
use std::path::{Path, PathBuf};
use std::time::{Duration, Instant};

use iris_spool::{parse, Announce, Kept as Content, MicSilent};

use crate::clock::log;
use crate::fault::{io_kind, Fault, Outcome};
use crate::files;
use crate::relay::Relay;
use crate::sessions::Kept;
use crate::stream::Owner;
use crate::voice::{Item, Room, Voice};

/// How often what depends on the time is looked at.
const TICK: Duration = Duration::from_millis(250);
/// The same when the spool cannot be watched.
const POLL: Duration = Duration::from_millis(100);
/// One microphone notice, and one call mode notice, in this time.
const MIC_EVERY_S: f64 = 60.0;
const CALL_EVERY_S: f64 = 120.0;

/// Wakes the loop when something appears in the spool.
struct SpoolWatch(Option<OwnedFd>);

impl SpoolWatch {
    fn new(spool: &Path) -> SpoolWatch {
        let watch = || {
            let dir = CString::new(spool.as_os_str().as_bytes()).ok()?;
            // SAFETY: plain calls; the descriptor is owned at once, so it is closed on failure.
            unsafe {
                let fd = libc::inotify_init1(libc::IN_CLOEXEC | libc::IN_NONBLOCK);
                if fd < 0 {
                    return None;
                }
                let fd = OwnedFd::from_raw_fd(fd);
                let wanted = libc::IN_CREATE | libc::IN_MOVED_TO | libc::IN_CLOSE_WRITE;
                (libc::inotify_add_watch(fd.as_raw_fd(), dir.as_ptr(), wanted) >= 0).then_some(fd)
            }
        };
        let fd = watch();
        if fd.is_none() {
            log("the spool cannot be watched: polling it");
        }
        SpoolWatch(fd)
    }

    fn wait(&self) {
        let Some(fd) = &self.0 else {
            return std::thread::sleep(POLL);
        };
        let deadline = Instant::now() + TICK;
        loop {
            let left = deadline.saturating_duration_since(Instant::now());
            let mut ready = libc::pollfd {
                fd: fd.as_raw_fd(),
                events: libc::POLLIN,
                revents: 0,
            };
            let mut seen = [0u8; 4096];
            // SAFETY: one valid pollfd, and a buffer of the length given.
            let got = unsafe {
                if libc::poll(&mut ready, 1, left.as_millis() as libc::c_int) <= 0 {
                    return;
                }
                libc::read(ready.fd, seen.as_mut_ptr().cast(), seen.len())
            };
            if is_ready(&seen[..usize::try_from(got).unwrap_or(0)]) {
                return;
            }
        }
    }
}

/// Whether one of the inotify `events` says a file is whole: moved in, closed after writing, or a
/// session, which its writer gives its name with a link. A control file that was only just made
/// may still be empty.
fn is_ready(mut events: &[u8]) -> bool {
    const HEAD: usize = 16; // wd, mask, cookie and length of the name, four bytes each
    let number = |at: usize, from: &[u8]| {
        let bytes = from.get(at..at + 4).and_then(|b| b.try_into().ok());
        bytes.map_or(0, u32::from_ne_bytes)
    };
    while events.len() >= HEAD {
        let (mask, length) = (number(4, events), number(12, events) as usize);
        let name = events.get(HEAD..HEAD + length).unwrap_or_default();
        let name = name.split(|b| *b == 0).next().unwrap_or_default();
        if mask & (libc::IN_MOVED_TO | libc::IN_CLOSE_WRITE) != 0 || name.ends_with(b".json") {
            return true;
        }
        events = events.get(HEAD + length..).unwrap_or_default();
    }
    false
}

/// What the loop remembers: when it last gave a notice (unix seconds), and the files it could
/// neither handle nor move.
#[derive(Default)]
pub struct Notices {
    skipped: HashSet<OsString>,
    mic_at: f64,
    mic_retry_at: f64,
    call_at: f64,
}

/// The oldest file waiting in `spool`: any `<name>.json` that is no hidden one, by name, without
/// those `skipped`.
fn oldest(spool: &Path, skipped: &HashSet<OsString>) -> Option<PathBuf> {
    let files = std::fs::read_dir(spool).into_iter().flatten().flatten();
    let waiting = files.map(|f| f.file_name()).filter(|name| {
        let name = name.as_bytes();
        name.ends_with(b".json") && !name.starts_with(b".")
    });
    let waiting = waiting.filter(|name| !skipped.contains(name));
    waiting.min().map(|name| spool.join(name))
}

/// Read whether `file` is no session yet and was changed just now: somebody may be writing it in place.
fn read_unfinished(file: &Path, now: f64) -> bool {
    let young = files::changed_at(file).is_some_and(|at| (0.0..1.0).contains(&(now - at)));
    young && !std::fs::read(file).is_ok_and(|content| parse(&content).is_ok())
}

impl Relay {
    /// Serve the spool until the process ends.
    pub fn serve(&self) {
        let watch = SpoolWatch::new(&self.shared.config.files.spool);
        let mut notices = Notices::default();
        loop {
            let busy = crate::clock::guarded("serve", || self.pass(&mut notices));
            if busy != Some(true) {
                watch.wait();
            }
        }
    }

    /// One pass; true when a session was taken, so the next may be waiting.
    pub fn pass(&self, notices: &mut Notices) -> bool {
        self.check_barge(); // first: a stop is not for a later request
        let took = self.take_next(notices);
        self.step(|relay, st| relay.deliver_due_yes(st));
        self.step(|relay, st| relay.expire_questions(st));
        self.step(|relay, st| relay.expire_hold(st));
        self.check_mic(notices);
        self.voice.check_call();
        self.check_call_notice(notices);
        self.sweep();
        took
    }

    /// One step of the loop under the lock; a failure of what it queued is said.
    fn step(&self, work: impl FnOnce(&Relay, &mut crate::relay::State)) {
        if let Err(e) = self.locked(|st| work(self, st)) {
            self.say_failure(&e);
        }
    }

    fn take_next(&self, notices: &mut Notices) -> bool {
        let Some(file) = oldest(&self.shared.config.files.spool, &notices.skipped) else {
            return false;
        };
        match self.take(&file) {
            Ok(taken) => taken,
            Err(e) => {
                self.say_failure(&e);
                if let Some(name) = self.set_aside(&file) {
                    notices.skipped.insert(name);
                }
                false
            }
        }
    }

    /// A file that failed is kept as `<name>.bad`, so it is reported once. The name of one that
    /// cannot even be moved, which is not tried again.
    fn set_aside(&self, file: &Path) -> Option<OsString> {
        let notes = &self.shared.config.files.notes;
        let name = file.file_name()?;
        if !file.exists() {
            return None;
        }
        let bad = notes.join(format!("{}.bad", name.to_string_lossy()));
        if let Err(e) = std::fs::rename(file, &bad) {
            let shown = name.to_string_lossy();
            log(&format!("cannot move {shown}, skipping it: {e}"));
            return Some(name.to_os_string());
        }
        let wav = file.with_extension("wav");
        let _ = std::fs::rename(&wav, notes.join(wav.file_name()?));
        log(&format!("unreadable session moved to {}", bad.display()));
        None
    }

    /// Take one spool file and act on it. False when somebody else had it.
    fn take(&self, file: &Path) -> Outcome<bool> {
        let files = &self.shared.config.files;
        if read_unfinished(file, self.shared.now()) {
            return Ok(false);
        }
        let Some(note) = files::claim(file, &files.notes)? else {
            return Ok(false);
        };
        let content = std::fs::read(&note)?;
        let session = match parse(&content) {
            Ok(Content::Announce(announce)) => {
                files::remove(&note)?;
                self.announce(&announce);
                return Ok(true);
            }
            Ok(Content::Session(session)) => session,
            Err(why) => {
                self.say_failure(&Fault::new("ValueError", why.reason()));
                if why.stays_as_json() {
                    return Ok(true);
                }
                let bad = note.with_extension("json.bad"); // reported once, and not a session
                std::fs::rename(&note, &bad)?;
                let wav = file.with_extension("wav");
                let _ = std::fs::rename(&wav, note.with_extension("wav"));
                log(&format!("unreadable session moved to {}", bad.display()));
                return Ok(true);
            }
        };
        // the name inside the spool, whatever path the json holds
        let audio = Path::new(&session.audio).file_name().unwrap_or_default();
        let wav = files.notes.join(audio);
        if !audio.is_empty() {
            let _ = std::fs::rename(files.spool.join(audio), &wav);
        }
        self.on_session(session, Kept { wav, note })?;
        Ok(true)
    }

    /// Another program's text: said at once like a due timer, and posted. Not a session.
    fn announce(&self, announce: &Announce) {
        if let Some(why) = announce.problem() {
            return log(&format!("announce dropped ({})", why.reason()));
        }
        if announce.test {
            return log("test: announce");
        }
        let text = announce.text.clone().unwrap_or_default();
        log(&format!("announce ({} chars)", announce.chars()));
        let now = self.shared.now();
        self.under_lock(|st| {
            st.roll_desk("announcement"); // he heard something it did not say
            st.announced(&text, now);
        });
        self.voice
            .post_spoken(&format!("Iris: {text}"), &text, Room::Notes);
        let owner = Owner::plain(&self.shared, None);
        self.voice.say(Item::new(text, 0, None, Some(owner)));
    }

    /// The listener says its microphone went quiet: the room is told, never the speaker, since he
    /// may be on a call.
    fn check_mic(&self, notices: &mut Notices) {
        let file = &self.shared.config.files.mic_silent;
        let now = self.shared.now();
        if now < notices.mic_retry_at {
            return;
        }
        let (word, text) = match iris_spool::read_mic_silent(file) {
            MicSilent::Absent => return,
            MicSilent::Unmuted => (
                "unmuted",
                "my microphone went quiet and the listener unmuted it",
            ),
            MicSilent::Silent => (
                "silent",
                "my microphone is giving me silence (muted, or the speakerphone is off)",
            ),
            _ => ("", ""),
        };
        if !files::clear(file) {
            notices.mic_retry_at = now + MIC_EVERY_S;
        }
        if word.is_empty() {
            log("mic notice ignored (unknown word)");
        } else if now - notices.mic_at < MIC_EVERY_S {
            log(&format!(
                "mic notice held back ({word}): one was posted a moment ago"
            ));
        } else {
            notices.mic_at = now;
            log(&format!("mic notice: {word}"));
            self.voice.post(&format!("Iris (mic): {text}"), Room::Notes);
        }
    }

    /// The listener dropped a wake that said her name during call mode: the room is told how to
    /// end it.
    fn check_call_notice(&self, notices: &mut Notices) {
        let file = &self.shared.config.files.call_wake;
        if !file.exists() {
            return;
        }
        files::clear(file);
        let now = self.shared.now();
        let Some(until) = self.voice.call_until() else {
            return;
        };
        if now - notices.call_at < CALL_EVERY_S {
            return;
        }
        notices.call_at = now;
        let clock = Voice::clock_time(until);
        self.voice.post(
            &format!("Iris: Still in call mode until {clock}. Say: Iris, call's over."),
            Room::Notes,
        );
    }

    /// Make the spool ready for this relay, which holds its lock: the directories exist and
    /// nothing is left of a relay that was killed.
    pub fn prepare(&self) -> Result<(), String> {
        let files = &self.shared.config.files;
        for stale in [&files.speaking, &files.barge, &files.pending] {
            files::clear(stale);
        }
        match std::fs::read_to_string(&files.notes_room) {
            Ok(_) => Ok(()),
            Err(e) => Err(format!(
                "cannot read {}: {}",
                files.notes_room.display(),
                io_kind(&e)
            )),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use iris_core::scratch::Scratch;

    #[test]
    fn a_file_is_taken_once_it_is_whole() {
        let dir = Scratch::new("whole").expect("scratch");
        let file = dir.join("5.json");
        std::fs::write(&file, "{\"text\": \"la").expect("write");
        let at = files::changed_at(&file).expect("time");
        assert!(read_unfinished(&file, at + 0.2));
        assert!(
            !read_unfinished(&file, at + 1.5),
            "malformed, not unfinished"
        );
        std::fs::write(&file, "{\"text\": \"lamp on\"}").expect("write");
        let at = files::changed_at(&file).expect("time");
        assert!(!read_unfinished(&file, at + 0.2));
        assert_eq!(oldest(dir.path(), &HashSet::new()), Some(file));
    }

    #[test]
    fn a_control_file_that_was_only_made_does_not_wake_the_loop() {
        let event = |mask: u32, name: &[u8]| {
            let mut out = Vec::new();
            for n in [1, mask, 0, 16] {
                out.extend_from_slice(&u32::to_ne_bytes(n));
            }
            out.extend_from_slice(name);
            out.resize(32, 0);
            out
        };
        let made = event(libc::IN_CREATE, b".mic-silent");
        assert!(!is_ready(&made) && !is_ready(&[]));
        assert!(is_ready(&event(libc::IN_CLOSE_WRITE, b".mic-silent")));
        assert!(is_ready(
            &[made, event(libc::IN_CREATE, b"17.json")].concat()
        ));
    }
}
