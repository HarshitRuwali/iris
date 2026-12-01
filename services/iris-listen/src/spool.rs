//! Placing one session in the spool directory for the relay: `<ms>.wav`, then `<ms>.json`.
//!
//! The relay takes a session when its `.json` shows up and reads the `.wav` the json names, so
//! the `.json` must come last and must be whole. Both files are therefore written under a temp
//! name and then given their real name with a hard link ([`link_new`]), which fails when the
//! name is taken and never replaces the file that has it. Nothing asks "does this name exist?"
//! first, so there is no gap for another writer to slip into: if the name is taken the session
//! moves on to the next millisecond.
//!
//! The temp name is `.<pid>-<n>.<ext>.tmp`, this process's alone. The other programs that write
//! in the spool use `.<ms>.json.tmp`, and two writers that pick the same millisecond would
//! otherwise write the same temp file and send each other's text.

use crate::now_ms;
use std::fs::OpenOptions;
use std::io::{self, Write};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};

/// Most milliseconds tried for one session before giving up. A thousand names taken in a row is
/// not another writer, it is a spool that does not work.
const MAX_TRIES: u64 = 1000;

/// Counts the temp files of this process, so that two writes in one millisecond never share a name.
static TEMP_COUNT: AtomicU64 = AtomicU64::new(0);

/// How a temp file is written: `write_new` in the listener, something that fails in a test.
pub type WriteFile = fn(&Path, &[u8]) -> io::Result<()>;

/// A spool file that was not written: which one (`wav` or `json`) and why.
#[derive(Debug)]
pub struct SpoolError {
    /// `wav` for the recording, `json` for the session itself.
    pub what: &'static str,
    /// What the file system said.
    pub error: io::Error,
}

impl std::fmt::Display for SpoolError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "{}: {}", self.what, self.error)
    }
}

/// A session that reached the relay.
#[derive(Debug)]
pub struct Placed {
    /// The milliseconds in the file names: `<ms>.json` is in the spool.
    pub ms: u64,
    /// Why `<ms>.wav` is not there, when it is not. The relay acts on the json without it.
    pub wav_error: Option<SpoolError>,
}

/// What became of the recording while the session looks for a free name.
enum Wav {
    /// Written under this temp name, waiting for its real name.
    Temp(PathBuf),
    /// Not written, or could not be given a name.
    Lost(SpoolError),
}

/// What claiming `<ms>.wav` came to.
enum Claim {
    /// The recording has the name.
    Held,
    /// Another writer has the name.
    Taken,
    /// There is no recording to name.
    Absent,
}

/// The temp name of a file with extension `ext` in `dir`: `.<pid>-<n>.<ext>.tmp`.
fn temp_path(dir: &str, ext: &str) -> PathBuf {
    let n = TEMP_COUNT.fetch_add(1, Ordering::Relaxed);
    PathBuf::from(format!("{dir}/.{}-{n}.{ext}.tmp", std::process::id()))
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
fn link_new(tmp: &Path, dest: &str) -> io::Result<bool> {
    match std::fs::hard_link(tmp, dest) {
        Ok(()) => Ok(true),
        Err(e) if e.kind() == io::ErrorKind::AlreadyExists => Ok(false),
        Err(e) => Err(e),
    }
}

/// Claim `dest` for the recording. A recording that cannot be given its name is lost: the
/// session goes on without it.
fn claim_wav(recording: &mut Wav, dest: &str) -> Claim {
    let Wav::Temp(tmp) = recording else {
        return Claim::Absent;
    };
    match link_new(tmp, dest) {
        Ok(true) => Claim::Held,
        Ok(false) => Claim::Taken,
        Err(error) => {
            *recording = Wav::Lost(SpoolError { what: "wav", error });
            Claim::Absent
        }
    }
}

/// Write `body` as the json for `dest`, under a temp name of its own that is gone again when this
/// returns. `Ok(false)` when the name is taken.
fn publish_json(dir: &str, dest: &str, body: &str, write: WriteFile) -> io::Result<bool> {
    let tmp = temp_path(dir, "json");
    write(&tmp, body.as_bytes())?;
    let linked = link_new(&tmp, dest);
    let _ = std::fs::remove_file(&tmp);
    linked
}

/// One try at the names for `ms`: the recording first, then the json. `Ok(true)` when the json is
/// in place; `Ok(false)` when a name was taken (a name this try had claimed is given back);
/// `Err` when the json could not be written.
fn try_ms(
    dir: &str,
    ms: u64,
    recording: &mut Wav,
    render: &impl Fn(u64) -> String,
    write: WriteFile,
) -> Result<bool, SpoolError> {
    let wav_dest = format!("{dir}/{ms}.wav");
    let held = match claim_wav(recording, &wav_dest) {
        Claim::Taken => return Ok(false),
        Claim::Held => true,
        Claim::Absent => false,
    };
    let json = publish_json(dir, &format!("{dir}/{ms}.json"), &render(ms), write);
    if held && !matches!(json, Ok(true)) {
        let _ = std::fs::remove_file(&wav_dest);
    }
    json.map_err(|error| SpoolError {
        what: "json",
        error,
    })
}

/// Look for the first millisecond, from now on, whose names are both free, and put the session
/// there ([`try_ms`]).
fn find_ms(
    dir: &str,
    recording: &mut Wav,
    render: &impl Fn(u64) -> String,
    write: WriteFile,
) -> Result<u64, SpoolError> {
    let first = now_ms() as u64;
    for ms in first..first + MAX_TRIES {
        if try_ms(dir, ms, recording, render, write)? {
            return Ok(ms);
        }
    }
    let error = io::Error::new(io::ErrorKind::AlreadyExists, "no free file name");
    Err(SpoolError {
        what: "json",
        error,
    })
}

/// Put one session in `dir`: the recording `wav` (the bytes of a WAV file) as `<ms>.wav`, then
/// the json that `render(ms)` gives as `<ms>.json`, for the first millisecond `ms` from now on
/// for which neither name exists. `render` is called once for every millisecond tried, because
/// the json names the recording. A recording that cannot be written does not stop the json
/// (`wav_error` says why it is missing); a json that cannot be written fails the call, and then
/// the recording is not left behind.
pub fn place_with(
    dir: &str,
    wav: &[u8],
    render: impl Fn(u64) -> String,
    write: WriteFile,
) -> Result<Placed, SpoolError> {
    let tmp = temp_path(dir, "wav");
    let mut recording = match write(&tmp, wav) {
        Ok(()) => Wav::Temp(tmp),
        Err(error) => Wav::Lost(SpoolError { what: "wav", error }),
    };
    let placed = find_ms(dir, &mut recording, &render, write);
    let wav_error = match recording {
        Wav::Temp(tmp) => {
            let _ = std::fs::remove_file(tmp);
            None
        }
        Wav::Lost(error) => Some(error),
    };
    placed.map(|ms| Placed { ms, wav_error })
}

/// [`place_with`] writing the files for real.
pub fn place(dir: &str, wav: &[u8], render: impl Fn(u64) -> String) -> Result<Placed, SpoolError> {
    place_with(dir, wav, render, write_new)
}

#[cfg(test)]
mod tests {
    use super::{place, place_with, temp_path, write_new, SpoolError};
    use crate::now_ms;
    use std::io;
    use std::path::{Path, PathBuf};

    /// A fresh, empty directory for a test.
    fn dir(name: &str) -> PathBuf {
        let tag = format!("iris-spool-{name}-{}", std::process::id());
        let d = std::env::temp_dir().join(tag);
        std::fs::remove_dir_all(&d).ok();
        std::fs::create_dir_all(&d).expect("a scratch directory");
        d
    }

    /// The names of the files in `dir`, sorted.
    fn names(dir: &Path) -> Vec<String> {
        let mut all: Vec<String> = std::fs::read_dir(dir)
            .unwrap()
            .map(|e| e.unwrap().file_name().to_string_lossy().to_string())
            .collect();
        all.sort();
        all
    }

    /// The json a test session has: its own milliseconds and the recording it names.
    fn body(ms: u64) -> String {
        format!("{{\"audio\":\"{ms}.wav\"}}\n")
    }

    fn no_space(_: &Path, _: &[u8]) -> io::Result<()> {
        Err(io::Error::other("no space left on device"))
    }

    /// Writes like [`write_new`], except that a recording fails.
    fn wav_fails(path: &Path, bytes: &[u8]) -> io::Result<()> {
        match path.to_string_lossy().ends_with(".wav.tmp") {
            true => no_space(path, bytes),
            false => write_new(path, bytes),
        }
    }

    /// Writes like [`write_new`], except that a json fails.
    fn json_fails(path: &Path, bytes: &[u8]) -> io::Result<()> {
        match path.to_string_lossy().ends_with(".json.tmp") {
            true => no_space(path, bytes),
            false => write_new(path, bytes),
        }
    }

    #[test]
    fn a_session_is_a_wav_and_a_whole_json_with_the_same_milliseconds_and_nothing_else() {
        let d = dir("pair");
        let before = now_ms() as u64;
        let placed = place(d.to_str().unwrap(), b"RIFF", body).unwrap();
        assert!(placed.ms >= before && placed.wav_error.is_none());
        let ms = placed.ms;
        assert_eq!(names(&d), [format!("{ms}.json"), format!("{ms}.wav")]);
        assert_eq!(
            std::fs::read_to_string(d.join(format!("{ms}.json"))).unwrap(),
            body(ms)
        );
        assert_eq!(std::fs::read(d.join(format!("{ms}.wav"))).unwrap(), b"RIFF");
        std::fs::remove_dir_all(&d).unwrap();
    }

    #[test]
    fn a_recording_that_cannot_be_written_does_not_stop_the_json() {
        let d = dir("wav-fails");
        let placed = place_with(d.to_str().unwrap(), b"RIFF", body, wav_fails).unwrap();
        let ms = placed.ms;
        let error = placed.wav_error.expect("the recording is reported missing");
        assert_eq!(error.what, "wav");
        assert_eq!(error.to_string(), "wav: no space left on device");
        assert_eq!(names(&d), [format!("{ms}.json")]);
        std::fs::remove_dir_all(&d).unwrap();
    }

    #[test]
    fn a_json_that_cannot_be_written_is_an_error_and_leaves_nothing_behind() {
        let d = dir("json-fails");
        let error = place_with(d.to_str().unwrap(), b"RIFF", body, json_fails).unwrap_err();
        assert_eq!(error.what, "json");
        assert_eq!(error.to_string(), "json: no space left on device");
        assert_eq!(names(&d), Vec::<String>::new());
        std::fs::remove_dir_all(&d).unwrap();
    }

    #[test]
    fn a_spool_directory_that_is_not_there_is_an_error_not_a_panic() {
        let error: SpoolError = place("/nonexistent-dir/iris-spool", b"RIFF", body)
            .expect_err("nothing can be written");
        assert_eq!(error.what, "json");
        assert!(error.to_string().starts_with("json: "), "{error}");
    }

    #[test]
    fn a_name_that_is_taken_is_never_replaced_and_the_session_moves_on() {
        let d = dir("taken");
        let start = now_ms() as u64;
        // the next 30 milliseconds: some have a json of another writer, some only a recording
        for ms in start..start + 30 {
            let name = if ms % 2 == 0 { "json" } else { "wav" };
            std::fs::write(d.join(format!("{ms}.{name}")), "theirs").unwrap();
        }
        let placed = place(d.to_str().unwrap(), b"RIFF", body).unwrap();
        assert!(
            placed.ms >= start + 30,
            "{} is one of the taken names",
            placed.ms
        );
        let ms = placed.ms;
        for taken in start..start + 30 {
            let name = if taken % 2 == 0 { "json" } else { "wav" };
            let kept = std::fs::read_to_string(d.join(format!("{taken}.{name}"))).unwrap();
            assert_eq!(kept, "theirs", "{taken}.{name} was replaced");
        }
        // the milliseconds with a json of another writer have no recording of ours either
        for taken in (start..start + 30).filter(|m| m % 2 == 0 && *m != ms) {
            assert!(
                !d.join(format!("{taken}.wav")).exists(),
                "{taken}.wav left behind"
            );
        }
        assert!(d.join(format!("{ms}.json")).exists() && d.join(format!("{ms}.wav")).exists());
        let leftovers: Vec<String> = names(&d)
            .into_iter()
            .filter(|n| n.ends_with(".tmp"))
            .collect();
        assert!(leftovers.is_empty(), "{leftovers:?}");
        std::fs::remove_dir_all(&d).unwrap();
    }

    #[test]
    fn a_temp_name_is_this_writers_own() {
        let (a, b) = (temp_path("/spool", "json"), temp_path("/spool", "json"));
        assert_ne!(a, b);
        let pid = std::process::id().to_string();
        for p in [&a, &b] {
            let name = p.file_name().unwrap().to_string_lossy().to_string();
            // `.<ms>.json.tmp` is the other programs' scheme, and has no pid in it
            assert!(
                name.starts_with(&format!(".{pid}-")) && name.ends_with(".json.tmp"),
                "{name}"
            );
        }
    }

    #[test]
    fn a_temp_file_is_never_written_over() {
        let d = dir("create-new");
        let p = d.join("x.tmp");
        write_new(&p, b"first").unwrap();
        assert_eq!(
            write_new(&p, b"second").unwrap_err().kind(),
            io::ErrorKind::AlreadyExists
        );
        assert_eq!(std::fs::read(&p).unwrap(), b"first");
        std::fs::remove_dir_all(&d).unwrap();
    }

    #[test]
    fn writers_racing_for_the_same_milliseconds_each_get_their_own_names() {
        let d = dir("race");
        let dir_name = d.to_str().unwrap();
        let ms_of: Vec<u64> = std::thread::scope(|scope| {
            let writers: Vec<_> = (0..8)
                .map(|_| {
                    scope.spawn(|| {
                        (0..60)
                            .map(|_| place(dir_name, b"RIFF", body).unwrap().ms)
                            .collect::<Vec<u64>>()
                    })
                })
                .collect();
            writers
                .into_iter()
                .flat_map(|w| w.join().unwrap())
                .collect()
        });
        let mut unique = ms_of.clone();
        unique.sort_unstable();
        unique.dedup();
        assert_eq!(
            unique.len(),
            ms_of.len(),
            "two sessions were given one name"
        );
        for ms in &ms_of {
            let json = std::fs::read_to_string(d.join(format!("{ms}.json"))).unwrap();
            assert_eq!(json, body(*ms));
        }
        assert_eq!(names(&d).len(), 2 * ms_of.len());
        std::fs::remove_dir_all(&d).unwrap();
    }
}
