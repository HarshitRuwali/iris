//! Where work content goes.
//!
//! Anything from work may be spoken, but it never lands in the personal voice notes room. A
//! work session is posted to the room whose id is the one line in `<data dir>/work-room`; with
//! no such file, an empty one, or one that names the voice notes room (`<data dir>/voice-notes-room`),
//! it is posted nowhere. [`work_target`] is that rule and nothing else.
//!
//! What it does not decide: whether a session is work. That is the relay's call (the
//! `=> work` header, work terms in the words, a marker from the plugin that watches tool use),
//! and there is no personal counterpart here, because the personal room is simply the voice
//! notes room file.

use crate::target::Target;
use iris_core::text;
use std::path::Path;

/// The file in the data directory that holds the work room's id.
pub const WORK_ROOM_FILE: &str = "work-room";

/// The file in the data directory that holds the personal voice notes room's id.
pub const NOTES_ROOM_FILE: &str = "voice-notes-room";

/// The first line of room file `path`, trimmed: `None` when it is missing, unreadable, not UTF-8 or empty.
fn read_room(path: &Path) -> Option<String> {
    let content = std::fs::read_to_string(path).ok()?;
    let room = text::trim(&content);
    (!room.is_empty()).then(|| room.to_owned())
}

/// The room work content is posted to, or `None` when it must be posted nowhere.
///
/// The target is the id in `<data_dir>/work-room`, read on every call so a room made while a
/// program runs is used from the next post. It is `None` when that file is missing, empty, or
/// holds the same id as `<data_dir>/voice-notes-room`, and also, failing closed, when the file
/// holds something that is not a room id (anything but `!` and more, without spaces): the
/// Python relay would hand such text to the gateway, which could not post it either.
pub fn work_target(data_dir: &Path) -> Option<Target> {
    let work = read_room(&data_dir.join(WORK_ROOM_FILE))?;
    if read_room(&data_dir.join(NOTES_ROOM_FILE)).as_deref() == Some(work.as_str()) {
        return None;
    }
    Target::room(&work).ok()
}

#[cfg(test)]
mod tests {
    use super::{work_target, NOTES_ROOM_FILE, WORK_ROOM_FILE};
    use iris_core::scratch::Scratch;

    /// A data directory holding `files`, removed when dropped.
    fn data_dir(files: &[(&str, &str)]) -> Scratch {
        let dir = Scratch::new("matrix-work").unwrap();
        for (file, content) in files {
            std::fs::write(dir.join(file), content).unwrap();
        }
        dir
    }

    /// The target `work_target` finds for a data directory holding `files`.
    fn target_in(files: &[(&str, &str)]) -> Option<String> {
        let dir = data_dir(files);
        work_target(dir.path()).map(|t| t.as_str().to_owned())
    }

    #[test]
    fn the_work_room_is_the_id_in_the_work_room_file() {
        let found = target_in(&[(WORK_ROOM_FILE, "!work:example.org\n")]);
        assert_eq!(found.as_deref(), Some("matrix:!work:example.org"));
        let found = target_in(&[(WORK_ROOM_FILE, "  !v12opaque \n\n")]);
        assert_eq!(found.as_deref(), Some("matrix:!v12opaque"));
        let found = target_in(&[(WORK_ROOM_FILE, "!work:x"), (NOTES_ROOM_FILE, "!notes:x\n")]);
        assert_eq!(found.as_deref(), Some("matrix:!work:x"));
    }

    #[test]
    fn with_no_usable_work_room_work_is_posted_nowhere() {
        assert_eq!(target_in(&[]), None);
        assert_eq!(target_in(&[(WORK_ROOM_FILE, "")]), None);
        assert_eq!(target_in(&[(WORK_ROOM_FILE, " \n\t\n")]), None);
        assert_eq!(target_in(&[(NOTES_ROOM_FILE, "!notes:x")]), None);
    }

    #[test]
    fn a_work_room_that_is_the_voice_notes_room_is_posted_nowhere() {
        let found = target_in(&[
            (WORK_ROOM_FILE, "!room:x\n"),
            (NOTES_ROOM_FILE, "  !room:x"),
        ]);
        assert_eq!(found, None);
        let found = target_in(&[(WORK_ROOM_FILE, "!room:x"), (NOTES_ROOM_FILE, "")]);
        assert_eq!(found.as_deref(), Some("matrix:!room:x"));
        let found = target_in(&[(WORK_ROOM_FILE, "!room:x")]);
        assert_eq!(found.as_deref(), Some("matrix:!room:x"));
    }

    #[test]
    fn something_that_is_not_a_room_id_fails_closed() {
        for junk in [
            "work room",
            "#work:example.org",
            "!a b:x",
            "matrix:!room:x",
            "!",
        ] {
            assert_eq!(target_in(&[(WORK_ROOM_FILE, junk)]), None, "{junk:?}");
        }
    }

    #[test]
    fn a_work_room_file_that_is_not_utf8_is_posted_nowhere() {
        let dir = data_dir(&[]);
        std::fs::write(dir.join(WORK_ROOM_FILE), b"!ro\xffom:x").unwrap();
        assert_eq!(work_target(dir.path()), None);
    }

    #[test]
    fn a_room_made_while_a_program_runs_is_used_from_the_next_call() {
        let dir = data_dir(&[]);
        assert_eq!(work_target(dir.path()), None);
        std::fs::write(dir.join(WORK_ROOM_FILE), "!new:x\n").unwrap();
        let found = work_target(dir.path()).map(|t| t.to_string());
        assert_eq!(found.as_deref(), Some("matrix:!new:x"));
    }
}
