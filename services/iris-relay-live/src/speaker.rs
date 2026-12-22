//! Whether the desk speaker can be heard: the sink's volume from `wpctl`, then the card's own
//! mixer through libasound (`iris_speaker.py`). Some speakerphones report a bogus dB range, and
//! PipeWire then sets the hardware to silence while it says 95 %. Everything here only reads,
//! and whatever cannot be read counts as audible: the check never holds up or repeats a reply
//! on a guess.

use std::ffi::{c_char, c_int, c_long, c_void, CStr, CString};
use std::sync::{mpsc, Mutex};
use std::time::{Duration, Instant};

use crate::clock::lock;
use crate::effects::{Commands, Shell, Sink};
use crate::text::has;

/// A volume below this is as good as mute.
const QUIET_BELOW: f64 = 0.05;
/// How long one answer is used, so a streamed reply asks once.
const FRESH: Duration = Duration::from_secs(10);
/// How long the ids of a node and its card are used.
const IDS_FRESH: Duration = Duration::from_secs(300);
/// Mixers are left alone for this long after one hung.
const BLOCKED: Duration = Duration::from_secs(300);
const WPCTL_S: f64 = 0.5;
const MIXER_WAIT: Duration = Duration::from_millis(300);
/// A dB range under 1 dB (in 1/100 dB) is bogus, and a minimum at this value is mute.
const BOGUS_SPAN: c_long = 100;
const DB_MUTE: c_long = -9_999_999;

/// The output element of a card.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
struct Level {
    value: c_long,
    min: c_long,
    max: c_long,
    /// The playback switch, `None` when there is none.
    on: Option<bool>,
    /// The dB range, `None` when the card gives none.
    db: Option<(c_long, c_long)>,
}

impl Level {
    /// Whether the hardware makes no sound: switched off, or at a minimum that is silence.
    fn silent(&self) -> bool {
        let at_min = self.max > self.min && self.value <= self.min;
        let min_is_mute = self
            .db
            .is_none_or(|(low, high)| high - low < BOGUS_SPAN || low <= DB_MUTE);
        self.on == Some(false) || (at_min && min_is_mute)
    }
}

/// Whether `wpctl get-volume` printed a volume that is muted or nearly nothing.
fn is_quiet(text: &str) -> bool {
    let found = crate::rx!(r"Volume:\s*([0-9]*\.?[0-9]+)").and_then(|p| p.captures(text));
    let volume = found.and_then(|c| c.get(1)?.as_str().parse::<f64>().ok());
    volume.is_some_and(|v| v < QUIET_BELOW || text.contains("[MUTED]"))
}

/// The id of the node called `name` in `wpctl status -n`.
fn node_id(text: &str, name: &str) -> Option<String> {
    text.lines().find_map(|line| {
        let found = crate::rx!(r"\b(\d+)\.\s+(\S+)")?.captures(line)?;
        (found.get(2)?.as_str() == name).then(|| found[1].to_string())
    })
}

/// The ALSA card number in `wpctl inspect`.
fn card_of(text: &str) -> Option<c_int> {
    ["alsa.card", "api.alsa.pcm.card"].iter().find_map(|key| {
        let line = text
            .lines()
            .map(|l| l.trim().trim_start_matches(['*', ' ']))
            .find_map(|l| l.strip_prefix(key)?.strip_prefix(" = \""))?;
        line.trim_end_matches('"').parse().ok()
    })
}

#[derive(Default)]
struct Known {
    answer: Option<(Instant, bool)>,
    node: Option<(Instant, String)>,
    card: Option<(Instant, c_int)>,
    blocked: Option<Instant>,
}

/// Watches the sink `name` (empty is the default sink).
pub struct SinkWatch {
    name: String,
    known: Mutex<Known>,
}

impl SinkWatch {
    pub fn new(name: String) -> SinkWatch {
        SinkWatch {
            name,
            known: Mutex::new(Known::default()),
        }
    }

    /// The id `wpctl` takes for the sink: it knows no names.
    fn target(&self, known: &mut Known) -> Option<String> {
        if self.name.is_empty() {
            return Some("@DEFAULT_AUDIO_SINK@".to_string());
        }
        let alias = self.name.starts_with('@') && self.name.ends_with('@');
        if alias || self.name.bytes().all(|b| b.is_ascii_digit()) {
            return Some(self.name.clone());
        }
        if let Some((_, id)) = known
            .node
            .as_ref()
            .filter(|(at, _)| at.elapsed() < IDS_FRESH)
        {
            return Some(id.clone());
        }
        let id = node_id(&wpctl(&["status", "-n"])?, &self.name)?;
        known.node = Some((Instant::now(), id.clone()));
        Some(id)
    }

    fn look(&self, known: &mut Known) -> Option<bool> {
        let target = self.target(known)?;
        let Some(volume) = wpctl(&["get-volume", &target]) else {
            known.node = None; // PipeWire may have restarted: the id is stale
            return None;
        };
        if is_quiet(&volume) {
            return Some(true);
        }
        if known.blocked.is_some_and(|at| at.elapsed() < BLOCKED) {
            return Some(false);
        }
        let card = match known.card.filter(|(at, _)| at.elapsed() < IDS_FRESH) {
            Some((_, card)) => card,
            None => card_of(&wpctl(&["inspect", &target])?)?,
        };
        known.card = Some((Instant::now(), card));
        let (tx, rx) = mpsc::channel();
        crate::clock::spawn("mixer", move || {
            let _ = tx.send(mixer::read(card));
        });
        match rx.recv_timeout(MIXER_WAIT) {
            Ok(level) => {
                if level.is_none() {
                    known.card = None;
                }
                Some(level.is_some_and(|l| l.silent()))
            }
            Err(_) => {
                known.blocked = Some(Instant::now());
                Some(false)
            }
        }
    }
}

fn wpctl(args: &[&str]) -> Option<String> {
    let mut argv = vec!["wpctl"];
    argv.extend(args);
    let ran = Shell.run(&argv, WPCTL_S).ok()?;
    (ran.code == 0).then_some(ran.stdout)
}

impl Sink for SinkWatch {
    fn silent(&self) -> bool {
        let mut known = lock(&self.known);
        if let Some((_, silent)) = known.answer.filter(|(at, _)| at.elapsed() < FRESH) {
            return silent;
        }
        let silent = self.look(&mut known).unwrap_or(false);
        known.answer = Some((Instant::now(), silent));
        silent
    }
}

mod mixer {
    //! libasound's mixer, opened by name when it is needed: the relay must run on a machine
    //! that has none. Only `get` calls are made.
    use super::*;

    type Handle = *mut c_void;

    struct Library(Handle);

    impl Library {
        fn open() -> Option<Library> {
            // SAFETY: the name is a C string; a library that is not there is a null handle.
            let lib = unsafe { libc::dlopen(c"libasound.so.2".as_ptr(), libc::RTLD_LAZY) };
            (!lib.is_null()).then_some(Library(lib))
        }

        /// The address of the mixer function `name`.
        fn find(&self, name: &str) -> Option<Handle> {
            let name = CString::new(format!("snd_mixer_{name}")).ok()?;
            // SAFETY: the library is open (it is never closed) and the name is a C string.
            let at = unsafe { libc::dlsym(self.0, name.as_ptr()) };
            (!at.is_null()).then_some(at)
        }
    }

    /// `lib`'s function `name` as the C function type `$kind`.
    macro_rules! function {
        ($lib:expr, $name:expr, $kind:ty) => {
            // SAFETY: the type is the function's signature in alsa/mixer.h.
            unsafe { std::mem::transmute::<Handle, $kind>($lib.find($name)?) }
        };
    }

    type Attach = unsafe extern "C" fn(Handle, *const c_char) -> c_int;
    type Close = unsafe extern "C" fn(Handle) -> c_int;
    type Get = unsafe extern "C" fn(Handle, c_int, *mut c_long) -> c_int;
    type GetSwitch = unsafe extern "C" fn(Handle, c_int, *mut c_int) -> c_int;
    type Has = unsafe extern "C" fn(Handle) -> c_int;
    type Name = unsafe extern "C" fn(Handle) -> *const c_char;
    type Next = unsafe extern "C" fn(Handle) -> Handle;
    type Open = unsafe extern "C" fn(*mut Handle, c_int) -> c_int;
    type Range = unsafe extern "C" fn(Handle, *mut c_long, *mut c_long) -> c_int;
    type Register = unsafe extern "C" fn(Handle, Handle, Handle) -> c_int;

    /// The output element of `card`: `PCM`, else `Master`, else its only playback volume.
    pub fn read(card: c_int) -> Option<Level> {
        let lib = Library::open()?;
        let open = function!(lib, "open", Open);
        let close = function!(lib, "close", Close);
        let mut mixer: Handle = std::ptr::null_mut();
        // SAFETY: `mixer` is a valid place for the handle.
        if unsafe { open(&mut mixer, 0) } < 0 {
            return None;
        }
        let level = load(&lib, mixer, card);
        // SAFETY: the handle was opened above and is closed once.
        unsafe { close(mixer) };
        level
    }

    fn load(lib: &Library, mixer: Handle, card: c_int) -> Option<Level> {
        let attach = function!(lib, "attach", Attach);
        let register = function!(lib, "selem_register", Register);
        let load = function!(lib, "load", Close);
        let first = function!(lib, "first_elem", Next);
        let next = function!(lib, "elem_next", Next);
        let has_volume = function!(lib, "selem_has_playback_volume", Has);
        let name_of = function!(lib, "selem_get_name", Name);
        let device = CString::new(format!("hw:{card}")).ok()?;
        let null = std::ptr::null_mut();
        let mut found: Vec<(String, Handle)> = Vec::new();
        // SAFETY: the mixer is open; the elements belong to it and are read before it is closed.
        unsafe {
            if attach(mixer, device.as_ptr()) < 0
                || register(mixer, null, null) < 0
                || load(mixer) < 0
            {
                return None;
            }
            let mut elem = first(mixer);
            while !elem.is_null() {
                if has_volume(elem) != 0 {
                    let name = name_of(elem);
                    let name = if name.is_null() {
                        String::new()
                    } else {
                        CStr::from_ptr(name).to_string_lossy().into_owned()
                    };
                    found.push((name, elem));
                }
                elem = next(elem);
            }
        }
        let known = |name: &str| found.iter().find(|(n, _)| n == name);
        let only = found.first().filter(|_| found.len() == 1);
        let (_, elem) = known("PCM").or_else(|| known("Master")).or(only)?;
        level(lib, *elem)
    }

    fn level(lib: &Library, elem: Handle) -> Option<Level> {
        let range = function!(lib, "selem_get_playback_volume_range", Range);
        let volume = function!(lib, "selem_get_playback_volume", Get);
        let has_switch = function!(lib, "selem_has_playback_switch", Has);
        let switch = function!(lib, "selem_get_playback_switch", GetSwitch);
        let db_range = function!(lib, "selem_get_playback_dB_range", Range);
        let (mut min, mut max, mut value, mut on) = (0, 0, 0, 0);
        let (mut low, mut high) = (0, 0);
        // SAFETY: `elem` is a simple element of an open mixer, and every pointer is a local.
        unsafe {
            if range(elem, &mut min, &mut max) != 0 || volume(elem, 0, &mut value) < 0 {
                return None;
            }
            let read_on = has_switch(elem) != 0 && switch(elem, 0, &mut on) >= 0;
            let read_db = db_range(elem, &mut low, &mut high) >= 0;
            Some(Level {
                value,
                min,
                max,
                on: read_on.then_some(on != 0),
                db: read_db.then_some((low, high)),
            })
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_bogus_range_at_its_minimum_is_silence_and_a_real_one_is_not() {
        let level = Level {
            value: 0,
            min: 0,
            max: 100,
            on: Some(true),
            db: Some((0, 39)),
        };
        assert!(level.silent());
        assert!(!Level { value: 40, ..level }.silent());
        assert!(!Level {
            db: Some((-5100, 0)),
            ..level
        }
        .silent());
        assert!(Level {
            db: Some((DB_MUTE, 0)),
            ..level
        }
        .silent());
        assert!(Level { db: None, ..level }.silent());
        let off = Level {
            value: 90,
            on: Some(false),
            ..level
        };
        assert!(off.silent());
    }

    #[test]
    fn what_wpctl_prints_is_read_and_anything_else_is_audible() {
        assert!(is_quiet("Volume: 0.40 [MUTED]") && is_quiet("Volume: 0.04"));
        assert!(!is_quiet("Volume: 0.40") && !is_quiet("") && !is_quiet("[MUTED]"));
        let status = " │      45. other\n │  *   52. my.sink [vol: 0.40]";
        assert_eq!(node_id(status, "my.sink").as_deref(), Some("52"));
        assert_eq!(node_id(status, "gone"), None);
        assert_eq!(card_of("  * alsa.card = \"2\"\n"), Some(2));
        assert_eq!(card_of("    api.alsa.pcm.card = \"x\"\n"), None);
        assert!(!has(None, "x"));
    }
}
