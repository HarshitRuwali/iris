//! What the room sounded like around a wake, for the relay and for the wake-word work:
//! how many utterances without a wake phrase came just before it ([`Busy`], the `"busy"` key
//! of a wake session), and the audio of the empty-transcript captures that came just before
//! it ([`MissBuf`], kept as `MISS_DIR/<ms>-miss.wav` only when a wake follows; room audio is not stored
//! otherwise unless `ROOM_DIR` is set, see `docs/voice/wake-free.md`). Pure bookkeeping on audio times; the files are written by
//! [`write_misses`], on the thread of a [`MissWriter`] so the audio loop never waits on the disk.

use std::collections::VecDeque;
use std::path::Path;
use std::sync::mpsc::{channel, Sender};

/// `WAKE_BUSY_S` default: how far back, in seconds before a wake's capture, an utterance
/// without a wake phrase still counts for [`Busy::count`].
pub const BUSY_S: f64 = 15.0;
/// `MISS_WINDOW_S` default: how far back, in seconds before a wake's capture, an empty
/// capture still counts as a missed try at it.
pub const MISS_WINDOW_S: f64 = 10.0;
/// `MISS_KEEP` default: most `*-miss.wav` files left in `MISS_DIR`.
pub const MISS_KEEP: usize = 200;
/// Empty captures held in memory, newest last: a missed wake is repeated once or twice.
pub const MISS_BUFFER: usize = 3;
/// Utterances with words in them, before a weak wake, from which it counts as heard over other
/// talk (a TV or a call): see [`crate::WakeInfo::over_other_talk`]. The relay's
/// `IRIS_BUSY_WAKE_MIN` default is the same number.
pub const NOISY_WAKE_MIN: u32 = 2;
/// Most utterance ends remembered by [`Busy`], so a long phone call cannot grow it.
const MAX_ENDS: usize = 64;
/// `kind` of a kept miss: files are named `<ms>-miss.wav`.
pub const MISS_KIND: &str = "miss";
/// End of a kept miss's file name.
const MISS_SUFFIX: &str = "-miss.wav";

/// Whether an utterance routed as `route` counts for [`Busy`]: speech the room made that was
/// dropped (`Ignored`) or was a lone media command (`Heard`). A wake is what the count is
/// for, and a follow-up is his own conversation (nothing routed as a follow-up counts, which is
/// speech in a follow or answer window and the next phrase of a wake or follow session).
pub fn counts_as_busy(route: &crate::Route) -> bool {
    matches!(route, crate::Route::Ignored | crate::Route::Heard)
}

/// What [`Busy::record`] gets for an utterance routed as `route` with transcript `text`: `None`
/// when it does not count ([`counts_as_busy`]), else whether it had words in it.
pub fn busy_entry(route: &crate::Route, text: &str) -> Option<bool> {
    counts_as_busy(route).then(|| !is_miss(text))
}

/// Whether a transcript is an empty capture, a candidate for [`MissBuf`]: nothing after
/// trimming.
pub fn is_miss(text: &str) -> bool {
    text.trim().is_empty()
}

/// The audio times at which recent utterances without a wake phrase ended (ignored, lone media
/// commands, empty transcripts; nothing routed as a follow-up, which covers speech in a follow
/// or answer window and the next phrase of an open wake or follow session, and not captures
/// the VAD heard no speech in), each with whether it had words in it.
#[derive(Debug, Default)]
pub struct Busy {
    ends: VecDeque<(f64, bool)>,
}

impl Busy {
    /// An utterance without a wake phrase ended at audio time `end`; `spoken` says its
    /// transcript had words (an empty one is a capture that transcribed to nothing).
    pub fn record(&mut self, end: f64, spoken: bool) {
        if self.ends.len() == MAX_ENDS {
            self.ends.pop_front();
        }
        self.ends.push_back((end, spoken));
    }

    /// How many recorded utterances ended in the `window_s` seconds before `wake_start`, the
    /// audio time at which the wake's capture began (from `wake_start - window_s` on). Ones
    /// that ended later cannot exist: the wake itself is not recorded.
    pub fn count(&self, wake_start: f64, window_s: f64) -> u32 {
        self.in_window(wake_start, window_s).count() as u32
    }

    /// [`Busy::count`], only the utterances with words in them.
    pub fn count_spoken(&self, wake_start: f64, window_s: f64) -> u32 {
        self.in_window(wake_start, window_s)
            .filter(|&&(_, spoken)| spoken)
            .count() as u32
    }

    /// Whether the room is busy as the weak-wake rule means it: at least [`NOISY_WAKE_MIN`]
    /// utterances with words in them, without a wake phrase, ended in the `window_s` seconds
    /// before `start` (the audio time the capture being judged began).
    pub fn is_busy(&self, start: f64, window_s: f64) -> bool {
        self.count_spoken(start, window_s) >= NOISY_WAKE_MIN
    }

    /// The recorded utterances that ended from `wake_start - window_s` on.
    fn in_window(&self, wake_start: f64, window_s: f64) -> impl Iterator<Item = &(f64, bool)> {
        self.ends
            .iter()
            .filter(move |&&(end, _)| end >= wake_start - window_s)
    }
}

/// The last few empty-transcript captures with their end times. A capture that transcribed to
/// nothing may be a wake that was not understood; it is kept in memory only, and written out
/// when a wake follows close behind ([`MissBuf::take_for_wake`]).
#[derive(Debug, Default)]
pub struct MissBuf {
    clips: VecDeque<(f64, Vec<f32>)>,
}

impl MissBuf {
    /// Remember an empty capture that ended at audio time `end`; the oldest of
    /// [`MISS_BUFFER`] goes first.
    pub fn keep(&mut self, end: f64, audio: &[f32]) {
        if self.clips.len() == MISS_BUFFER {
            self.clips.pop_front();
        }
        self.clips.push_back((end, audio.to_vec()));
    }

    /// A wake whose capture began at `wake_start` happened: the clips that ended within
    /// `window_s` before it, oldest first. The buffer is emptied either way, so a miss is
    /// kept for the first wake after it only.
    pub fn take_for_wake(&mut self, wake_start: f64, window_s: f64) -> Vec<Vec<f32>> {
        self.clips
            .drain(..)
            .filter(|(end, _)| *end >= wake_start - window_s)
            .map(|(_, audio)| audio)
            .collect()
    }

    /// Clips held.
    pub fn len(&self) -> usize {
        self.clips.len()
    }

    /// True when nothing is held.
    pub fn is_empty(&self) -> bool {
        self.clips.is_empty()
    }
}

/// The unix milliseconds in a file name `<ms>-miss.wav`, or `None` for any other name.
pub fn miss_ms(name: &str) -> Option<u128> {
    name.strip_suffix(MISS_SUFFIX)?.parse().ok()
}

/// The names to delete so that only the newest `keep` `<ms>-miss.wav` files stay, oldest
/// first. Other files are never named.
pub fn prune_victims(names: &[String], keep: usize) -> Vec<String> {
    let mut misses: Vec<(u128, &String)> = names
        .iter()
        .filter_map(|n| miss_ms(n).map(|ms| (ms, n)))
        .collect();
    misses.sort();
    let excess = misses.len().saturating_sub(keep);
    misses
        .into_iter()
        .take(excess)
        .map(|(_, n)| n.clone())
        .collect()
}

/// Delete the oldest `*-miss.wav` files of `dir` beyond the newest `keep`; returns how many
/// went. An unreadable directory or a file that cannot be removed is skipped.
pub fn prune_dir(dir: &str, keep: usize) -> usize {
    let Ok(entries) = std::fs::read_dir(dir) else {
        return 0;
    };
    let names: Vec<String> = entries
        .filter_map(|e| e.ok()?.file_name().into_string().ok())
        .collect();
    prune_victims(&names, keep)
        .iter()
        .filter(|n| std::fs::remove_file(Path::new(dir).join(n)).is_ok())
        .count()
}

/// Write `clips` (oldest first) to `dir` as `<unix ms>-miss.wav`, then prune the directory to
/// the newest `keep`. Returns how many were written.
pub fn write_misses(dir: &str, clips: &[Vec<f32>], keep: usize) -> usize {
    let written = clips
        .iter()
        .filter(|audio| crate::save_wav(dir, MISS_KIND, audio).is_some())
        .count();
    if written > 0 {
        prune_dir(dir, keep);
    }
    written
}

/// The thread that writes the clips of a wake to `MISS_DIR`: the audio loop hands them over
/// and goes on, so up to three WAV writes and the pruning of the directory never delay the
/// acknowledgement. It logs `MISS kept=<n>` when a batch is written; the thread ends with the
/// writer.
pub struct MissWriter {
    tx: Sender<(f64, Vec<Vec<f32>>)>,
}

impl MissWriter {
    /// Start the thread: it writes into `dir` and keeps the newest `keep` files; `log` prints
    /// the event line.
    pub fn start(dir: String, keep: usize, log: fn(&str)) -> Self {
        let (tx, rx) = channel::<(f64, Vec<Vec<f32>>)>();
        std::thread::spawn(move || {
            for (t, clips) in rx {
                let kept = write_misses(&dir, &clips, keep);
                log(&format!("t={t:.1} MISS kept={kept}"));
            }
        });
        MissWriter { tx }
    }

    /// Hand over `clips` (oldest first) of a wake heard at audio time `now`. Nothing is sent
    /// for no clips.
    pub fn send(&self, now: f64, clips: Vec<Vec<f32>>) {
        if !clips.is_empty() {
            let _ = self.tx.send((now, clips));
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::Mutex;

    #[test]
    fn the_room_is_busy_at_the_weak_wake_threshold() {
        let mut b = Busy::default();
        b.record(95.0, true);
        b.record(96.0, false); // an empty capture is not talk
        assert!(!b.is_busy(100.0, 15.0));
        b.record(97.0, true);
        assert_eq!(NOISY_WAKE_MIN, 2);
        assert!(b.is_busy(100.0, 15.0));
        assert!(
            !b.is_busy(100.0, 2.0),
            "only what ended in the window counts"
        );
    }

    #[test]
    fn only_dropped_speech_and_lone_media_commands_make_the_room_busy() {
        use crate::Route;
        assert!(counts_as_busy(&Route::Ignored));
        assert!(counts_as_busy(&Route::Heard));
        assert!(!counts_as_busy(&Route::FollowUp));
        assert!(!counts_as_busy(&Route::BareWake));
        assert!(!counts_as_busy(&Route::Barge(crate::BargeKind::Stop)));
        assert!(!counts_as_busy(&Route::WakeCommand("play".into())));
    }

    #[test]
    fn an_empty_ignored_capture_counts_as_busy_but_not_as_words() {
        use crate::Route;
        assert_eq!(busy_entry(&Route::Ignored, ""), Some(false));
        assert_eq!(busy_entry(&Route::Ignored, "  \n"), Some(false));
        assert_eq!(busy_entry(&Route::Ignored, "so I told him"), Some(true));
        assert_eq!(busy_entry(&Route::Heard, "stop the song"), Some(true));
        assert_eq!(busy_entry(&Route::FollowUp, "so I told him"), None);
        assert_eq!(busy_entry(&Route::BareWake, ""), None);
    }

    #[test]
    fn a_miss_is_a_transcript_with_nothing_in_it() {
        assert!(is_miss(""));
        assert!(is_miss(" \n\t "));
        assert!(!is_miss("hmm"));
        assert!(!is_miss(" a "));
    }

    #[test]
    fn busy_counts_the_utterances_that_ended_in_the_window_before_the_wake() {
        let mut busy = Busy::default();
        assert_eq!(busy.count(100.0, BUSY_S), 0);
        for end in [70.0, 84.0, 85.0, 90.0, 99.0] {
            busy.record(end, true);
        }
        // the window is [100 - 15, 100]: 84.0 is out, 85.0 (the edge) is in
        assert_eq!(busy.count(100.0, 15.0), 3);
        assert_eq!(busy.count(100.0, 10.0), 2);
        assert_eq!(busy.count(100.0, 1.5), 1);
        assert_eq!(busy.count(100.0, 0.5), 0);
        assert_eq!(busy.count(100.0, 100.0), 5);
        // a wake long after: nothing is near
        assert_eq!(busy.count(500.0, 15.0), 0);
    }

    #[test]
    fn busy_counts_the_utterances_with_words_apart_from_the_empty_ones() {
        let mut busy = Busy::default();
        // his own failed tries are empty captures; the call in the next room has words
        for (end, spoken) in [(91.0, false), (93.0, false), (95.0, true), (97.0, false)] {
            busy.record(end, spoken);
        }
        assert_eq!(busy.count(100.0, 15.0), 4);
        assert_eq!(busy.count_spoken(100.0, 15.0), 1);
        // the same window applies to both: [94, 100] holds the spoken one and an empty one,
        // [96, 100] only an empty one
        assert_eq!(
            (busy.count(100.0, 6.0), busy.count_spoken(100.0, 6.0)),
            (2, 1)
        );
        assert_eq!(
            (busy.count(100.0, 4.0), busy.count_spoken(100.0, 4.0)),
            (1, 0)
        );
        assert_eq!(Busy::default().count_spoken(100.0, 15.0), 0);
    }

    #[test]
    fn busy_remembers_a_bounded_number_of_ends() {
        let mut busy = Busy::default();
        for i in 0..200 {
            busy.record(i as f64, true);
        }
        assert_eq!(busy.count(200.0, 1000.0), MAX_ENDS as u32);
        // the newest are the ones kept
        assert_eq!(busy.count(200.0, 10.0), 10);
    }

    #[test]
    fn the_miss_buffer_holds_the_last_three_clips() {
        let mut buf = MissBuf::default();
        assert!(buf.is_empty());
        for (i, end) in [10.0, 11.0, 12.0, 13.0].into_iter().enumerate() {
            buf.keep(end, &[i as f32]);
        }
        assert_eq!(buf.len(), MISS_BUFFER);
        // the first (end 10.0) went; the rest come back oldest first
        let got = buf.take_for_wake(14.0, 10.0);
        assert_eq!(got, vec![vec![1.0], vec![2.0], vec![3.0]]);
    }

    #[test]
    fn a_wake_takes_only_the_clips_inside_the_window_and_empties_the_buffer() {
        let mut buf = MissBuf::default();
        buf.keep(50.0, &[1.0]);
        buf.keep(95.0, &[2.0]);
        buf.keep(99.0, &[3.0]);
        // the wake's capture began at 100: the window is [90, 100]
        let got = buf.take_for_wake(100.0, 10.0);
        assert_eq!(got, vec![vec![2.0], vec![3.0]]);
        // the old clip is gone with the rest: nothing is kept for a later wake
        assert!(buf.is_empty());
        assert!(buf.take_for_wake(101.0, 1000.0).is_empty());
    }

    #[test]
    fn a_wake_with_no_clips_takes_none() {
        assert!(MissBuf::default().take_for_wake(10.0, 10.0).is_empty());
    }

    fn names(list: &[&str]) -> Vec<String> {
        list.iter().map(|s| s.to_string()).collect()
    }

    #[test]
    fn only_miss_files_have_a_miss_time() {
        assert_eq!(miss_ms("1793258464760-miss.wav"), Some(1793258464760));
        assert_eq!(miss_ms("index.jsonl"), None);
        assert_eq!(miss_ms("1793258464760-wake.wav"), None);
        assert_eq!(miss_ms("x-miss.wav"), None);
    }

    #[test]
    fn pruning_names_the_oldest_beyond_keep_and_never_other_files() {
        let list = names(&[
            "300-miss.wav",
            "notes.txt",
            "100-miss.wav",
            "200-wake.wav",
            "2000-miss.wav",
            "1000-miss.wav",
        ]);
        // numeric order: 2000 is newer than 300 (a plain string sort would put it before)
        assert_eq!(
            prune_victims(&list, 2),
            names(&["100-miss.wav", "300-miss.wav"])
        );
        assert!(prune_victims(&list, 4).is_empty());
        assert!(prune_victims(&list, 99).is_empty());
        assert_eq!(prune_victims(&list, 0).len(), 4);
    }

    fn scratch(name: &str) -> String {
        let dir =
            std::env::temp_dir().join(format!("iris-listen-room-{name}-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        dir.to_str().unwrap().to_string()
    }

    fn listing(dir: &str) -> Vec<String> {
        let mut v: Vec<String> = std::fs::read_dir(dir)
            .unwrap()
            .map(|e| e.unwrap().file_name().into_string().unwrap())
            .collect();
        v.sort();
        v
    }

    #[test]
    fn misses_are_written_as_wavs_and_the_directory_is_pruned() {
        let dir = scratch("write");
        let clip = vec![0.25f32; 1600];
        // three clips in one go: the names must not collide
        let written = write_misses(&dir, &[clip.clone(), clip.clone(), clip.clone()], 2);
        assert_eq!(written, 3);
        let files = listing(&dir);
        assert_eq!(files.len(), 2, "pruned to the newest two: {files:?}");
        assert!(files.iter().all(|f| f.ends_with("-miss.wav")));
        let bytes = std::fs::read(format!("{dir}/{}", files[0])).unwrap();
        assert_eq!(&bytes[..4], b"RIFF");
        assert_eq!(bytes.len(), 44 + 1600 * 2);
        // an unrelated file in the directory is left alone by the pruning
        std::fs::write(format!("{dir}/readme.txt"), "x").unwrap();
        write_misses(&dir, &[clip], 1);
        let files = listing(&dir);
        assert_eq!(files.len(), 2, "{files:?}");
        assert!(files.contains(&"readme.txt".to_string()));
        std::fs::remove_dir_all(&dir).unwrap();
    }

    #[test]
    fn nothing_written_means_nothing_pruned() {
        let dir = scratch("none");
        for ms in [1, 2, 3] {
            std::fs::write(format!("{dir}/{ms}-miss.wav"), "x").unwrap();
        }
        assert_eq!(write_misses(&dir, &[], 1), 0);
        assert_eq!(listing(&dir).len(), 3);
        // a directory that is not there: nothing written, no panic
        assert_eq!(write_misses("/nonexistent/iris-miss", &[vec![0.0]], 1), 0);
        std::fs::remove_dir_all(&dir).unwrap();
    }

    static EVENTS: Mutex<Vec<String>> = Mutex::new(Vec::new());

    /// The thread each event was logged from.
    static LOGGERS: std::sync::Mutex<Vec<std::thread::ThreadId>> =
        std::sync::Mutex::new(Vec::new());

    fn record_event(line: &str) {
        LOGGERS.lock().unwrap().push(std::thread::current().id());
        EVENTS.lock().unwrap().push(line.to_string());
    }

    #[test]
    fn the_writer_thread_writes_and_prunes_while_the_caller_goes_on() {
        let dir = scratch("writer");
        let writer = MissWriter::start(dir.clone(), 2, record_event);
        let clip = vec![0.25f32; 1600];
        // nothing to hand over: nothing sent, nothing logged
        writer.send(1.0, Vec::new());
        writer.send(7.5, vec![clip.clone(), clip.clone(), clip]);
        let start = std::time::Instant::now();
        while !EVENTS
            .lock()
            .unwrap()
            .iter()
            .any(|e| e == "t=7.5 MISS kept=3")
        {
            assert!(
                start.elapsed() < std::time::Duration::from_secs(5),
                "no MISS event"
            );
            std::thread::sleep(std::time::Duration::from_millis(10));
        }
        let files = listing(&dir);
        assert_eq!(files.len(), 2, "pruned to the newest two: {files:?}");
        assert!(
            LOGGERS
                .lock()
                .unwrap()
                .iter()
                .all(|t| *t != std::thread::current().id()),
            "written on the writer thread, not the caller's"
        );
        assert!(!EVENTS
            .lock()
            .unwrap()
            .iter()
            .any(|e| e.starts_with("t=1.0")));
        std::fs::remove_dir_all(&dir).unwrap();
    }
}
