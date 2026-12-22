//! Is the desk speaker silent? The verdict of the relay's `iris_speaker.diagnose`: the sink's
//! mute and volume from `wpctl`, and the card's own playback switch and volume read through
//! libasound, loaded at run time (no build dependency). It only reads, never changes anything,
//! and answers [`State::Unknown`] when it cannot tell.

use crate::command;
use iris_core::text::lines;
use std::ffi::{c_char, c_int, c_long, c_void, CStr, CString};
use std::sync::mpsc;
use std::thread;
use std::time::{Duration, Instant};

const ELEMENT_ORDER: [&str; 2] = ["PCM", "Master"];
const BOGUS_DB_SPAN: i64 = 100;
const DB_MUTE: i64 = -9_999_999;
const QUIET_BELOW: f64 = 0.05;
const DEFAULT_SINK: &str = "@DEFAULT_AUDIO_SINK@";
const RULE_FIX: &str = "run install.sh speaker, then systemctl --user restart wireplumber once \
(the listener drops and returns by itself within about 30 s)";

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum State {
    Ok,
    Silent,
    Risk,
    Unknown,
}

/// The verdict and, for a problem, the line that says what and how to fix it.
#[derive(Debug, PartialEq, Eq)]
pub struct Diagnosis {
    pub state: State,
    pub text: String,
}

/// The playback element of a card.
#[derive(Debug, Clone)]
pub struct Speaker {
    pub card: u32,
    pub element: String,
    pub value: i64,
    pub vmin: i64,
    pub vmax: i64,
    pub switch: Option<bool>,
    pub db: Option<(i64, i64)>,
    pub soft_mixer: Option<bool>,
}

impl Speaker {
    fn bogus_db(&self) -> bool {
        self.db.is_some_and(|(min, max)| max - min < BOGUS_DB_SPAN)
    }

    fn silent_at_minimum(&self) -> bool {
        self.vmax > self.vmin
            && self.value <= self.vmin
            && (self.bogus_db() || self.db.is_none_or(|(min, _)| min <= DB_MUTE))
    }

    fn describe(&self) -> String {
        let switch = match self.switch {
            Some(true) => "on",
            Some(false) => "off",
            None => "none",
        };
        format!(
            "{} {}/{} (card {}, switch {switch})",
            self.element, self.value, self.vmax, self.card
        )
    }
}

type Problem = (String, String);

/// `(silent now, silent at a lower sink volume)`.
fn hardware_problems(hw: &Speaker, target: &str) -> (Vec<Problem>, Vec<Problem>) {
    let (mut silent, mut risk) = (Vec::new(), Vec::new());
    if hw.switch == Some(false) {
        silent.push((
            format!("the card's playback switch is off ({})", hw.describe()),
            format!("wpctl set-mute {target} 0"),
        ));
    }
    if hw.silent_at_minimum() {
        let mut fix = format!("wpctl set-volume {target} 0.5");
        if hw.bogus_db() && hw.soft_mixer != Some(true) {
            fix = format!("{RULE_FIX}; until then wpctl set-volume {target} 1.0");
        }
        silent.push((
            format!(
                "the card's playback volume is at its minimum ({})",
                hw.describe()
            ),
            fix,
        ));
    } else if hw.bogus_db() && hw.soft_mixer == Some(false) {
        risk.push((
            "the card reports a bogus dB range and has no soft-mixer rule, so any sink volume \
under 100 % would silence it"
                .to_owned(),
            RULE_FIX.to_owned(),
        ));
    }
    (silent, risk)
}

/// `what; what. Fix: fix; fix`, each fix once.
fn describe_problems(found: &[Problem]) -> String {
    let whats: Vec<&str> = found.iter().map(|p| p.0.as_str()).collect();
    let mut fixes: Vec<&str> = Vec::new();
    for (_, fix) in found {
        if !fixes.contains(&fix.as_str()) {
            fixes.push(fix);
        }
    }
    format!("{}. Fix: {}", whats.join("; "), fixes.join("; "))
}

/// The verdict from what was read: the sink's `(volume, muted)` and the card.
pub fn judge(volume: Option<(f64, bool)>, hw: Option<&Speaker>, target: &str) -> Diagnosis {
    if volume.is_none() && hw.is_none() {
        return Diagnosis {
            state: State::Unknown,
            text: String::new(),
        };
    }
    let (mut silent, mut risk) = (Vec::new(), Vec::new());
    if let Some((level, muted)) = volume {
        if muted {
            silent.push((
                "the sink is muted".to_owned(),
                format!("wpctl set-mute {target} 0"),
            ));
        }
        if level < QUIET_BELOW {
            silent.push((
                format!("the sink volume is {} %", (level * 100.0).round_ties_even()),
                format!("wpctl set-volume {target} 0.5"),
            ));
        }
    }
    if let Some(hw) = hw {
        let (hw_silent, hw_risk) = hardware_problems(hw, target);
        silent.extend(hw_silent);
        risk = hw_risk;
    }
    let state = if !silent.is_empty() {
        State::Silent
    } else if !risk.is_empty() {
        State::Risk
    } else {
        State::Ok
    };
    silent.extend(risk);
    Diagnosis {
        state,
        text: if silent.is_empty() {
            String::new()
        } else {
            describe_problems(&silent)
        },
    }
}

/// `(volume, muted)` of `wpctl get-volume` output.
fn parse_volume(text: &str) -> Option<(f64, bool)> {
    let rest = text.split_once("Volume:")?.1.trim_start();
    let number: String = rest
        .chars()
        .take_while(|c| c.is_ascii_digit() || *c == '.')
        .collect();
    Some((number.parse().ok()?, text.contains("[MUTED]")))
}

/// The id of the node called `name` in `wpctl status -n`.
fn source_id(text: &str, name: &str) -> Option<String> {
    lines(text).into_iter().find_map(|line| {
        // `\b(\d+)\.\s+(\S+)`: the first number followed by a dot, white space and a word.
        let mut words = line.split_whitespace().peekable();
        while let Some(word) = words.next() {
            let Some(head) = word.strip_suffix('.') else {
                continue;
            };
            let id: String = head
                .chars()
                .rev()
                .take_while(char::is_ascii_digit)
                .collect::<Vec<_>>()
                .into_iter()
                .rev()
                .collect();
            if !id.is_empty() {
                return (words.peek() == Some(&name)).then_some(id);
            }
        }
        None
    })
}

/// The `key = "value"` lines of `wpctl inspect`.
fn property<'a>(text: &'a str, key: &str) -> Option<&'a str> {
    text.lines().rev().find_map(|line| {
        let line = line.trim_start();
        let line = line.strip_prefix('*').unwrap_or(line).trim_start();
        line.strip_prefix(key)?
            .strip_prefix(" = \"")?
            .trim_end()
            .strip_suffix('"')
    })
}

fn wpctl(args: &[&str], deadline: Instant, least: Duration) -> Option<String> {
    let left = deadline
        .saturating_duration_since(Instant::now())
        .max(least);
    let mut argv = vec!["wpctl"];
    argv.extend_from_slice(args);
    let done = command::run(&argv, None, left).ok()?;
    (done.code == 0).then_some(done.stdout)
}

/// The diagnosis of the speaker behind `sink` (a node name, an id or an alias; empty is the
/// default sink) within about `timeout`.
pub fn diagnose(sink: &str, timeout: Duration) -> Diagnosis {
    let deadline = Instant::now() + timeout;
    let least = Duration::from_millis(50);
    let sink = sink.trim();
    let target = if sink.is_empty() {
        Some(DEFAULT_SINK.to_owned())
    } else if sink.bytes().all(|b| b.is_ascii_digit())
        || (sink.starts_with('@') && sink.ends_with('@'))
    {
        Some(sink.to_owned())
    } else {
        wpctl(&["status", "-n"], Instant::now() + timeout / 3, least)
            .and_then(|text| source_id(&text, sink))
    };
    let Some(target) = target else {
        let name = if sink.is_empty() { DEFAULT_SINK } else { sink };
        return judge(None, None, name);
    };
    let volume = wpctl(
        &["get-volume", &target],
        Instant::now() + timeout / 3,
        least,
    )
    .and_then(|text| parse_volume(&text));
    let hw = read(&target, deadline);
    judge(volume, hw.as_ref(), &target)
}

/// The card behind the sink `target`, or `None`.
fn read(target: &str, deadline: Instant) -> Option<Speaker> {
    let props = wpctl(&["inspect", target], deadline, Duration::from_millis(50))?;
    let card: u32 = ["alsa.card", "api.alsa.pcm.card"].iter().find_map(|key| {
        let value = property(&props, key)?;
        value
            .bytes()
            .all(|b| b.is_ascii_digit())
            .then(|| value.parse().ok())?
    })?;
    let device = property(&props, "device.id").unwrap_or_default().to_owned();
    // A hung device costs one thread, left behind when the program ends.
    let (send, receive) = mpsc::channel();
    thread::spawn(move || {
        let _ = send.send(read_mixer(card));
    });
    let left = deadline.saturating_duration_since(Instant::now());
    let mut speaker = receive
        .recv_timeout(left.max(Duration::from_millis(50)))
        .ok()??;
    let is_id = !device.is_empty() && device.bytes().all(|b| b.is_ascii_digit());
    if is_id && Instant::now() < deadline {
        speaker.soft_mixer =
            wpctl(&["inspect", &device], deadline, Duration::from_millis(50)).map(|text| {
                let value = property(&text, "api.alsa.soft-mixer").unwrap_or_default();
                matches!(value.to_lowercase().as_str(), "true" | "1")
            });
    }
    Some(speaker)
}

/// A function of the loaded library.
///
/// # Safety
/// `T` must be the function pointer type of the symbol.
unsafe fn symbol<T: Copy>(lib: *mut c_void, name: &CStr) -> Option<T> {
    let found = libc::dlsym(lib, name.as_ptr());
    (!found.is_null()).then(|| std::mem::transmute_copy::<*mut c_void, T>(&found))
}

type Handle = *mut c_void;

/// The playback element of ALSA card `card`, or `None`. Only get calls are made.
fn read_mixer(card: u32) -> Option<Speaker> {
    // SAFETY: the symbols are looked up in libasound with their documented C signatures; the
    // handle is opened here, used only here and closed before returning.
    unsafe {
        let lib = libc::dlopen(c"libasound.so.2".as_ptr(), libc::RTLD_NOW);
        if lib.is_null() {
            return None;
        }
        let open: unsafe extern "C" fn(*mut Handle, c_int) -> c_int =
            symbol(lib, c"snd_mixer_open")?;
        let close: unsafe extern "C" fn(Handle) -> c_int = symbol(lib, c"snd_mixer_close")?;
        let mut handle: Handle = std::ptr::null_mut();
        if open(&mut handle, 0) < 0 {
            return None;
        }
        let found = pick_element(lib, handle, card);
        close(handle);
        found
    }
}

/// # Safety
/// `lib` is libasound and `handle` an open mixer of it.
unsafe fn pick_element(lib: *mut c_void, handle: Handle, card: u32) -> Option<Speaker> {
    let attach: unsafe extern "C" fn(Handle, *const c_char) -> c_int =
        symbol(lib, c"snd_mixer_attach")?;
    let register: unsafe extern "C" fn(Handle, Handle, Handle) -> c_int =
        symbol(lib, c"snd_mixer_selem_register")?;
    let load: unsafe extern "C" fn(Handle) -> c_int = symbol(lib, c"snd_mixer_load")?;
    let hw = CString::new(format!("hw:{card}")).ok()?;
    if attach(handle, hw.as_ptr()) < 0
        || register(handle, std::ptr::null_mut(), std::ptr::null_mut()) < 0
        || load(handle) < 0
    {
        return None;
    }
    let found = volume_elements(lib, handle)?;
    let chosen = ELEMENT_ORDER
        .iter()
        .find_map(|wanted| found.iter().find(|f| f.0 == *wanted))
        .or_else(|| (found.len() == 1).then(|| found.first()).flatten())?;
    element_state(lib, chosen.1, card, &chosen.0)
}

/// The playback elements that have a volume, by name, the first of each name.
///
/// # Safety
/// `lib` is libasound and `handle` a loaded mixer of it.
unsafe fn volume_elements(lib: *mut c_void, handle: Handle) -> Option<Vec<(String, Handle)>> {
    let first: unsafe extern "C" fn(Handle) -> Handle = symbol(lib, c"snd_mixer_first_elem")?;
    let next: unsafe extern "C" fn(Handle) -> Handle = symbol(lib, c"snd_mixer_elem_next")?;
    let name_of: unsafe extern "C" fn(Handle) -> *const c_char =
        symbol(lib, c"snd_mixer_selem_get_name")?;
    let has_volume: unsafe extern "C" fn(Handle) -> c_int =
        symbol(lib, c"snd_mixer_selem_has_playback_volume")?;
    let mut found: Vec<(String, Handle)> = Vec::new();
    let mut elem = first(handle);
    while !elem.is_null() {
        if has_volume(elem) != 0 {
            let raw = name_of(elem);
            let name = if raw.is_null() {
                String::new()
            } else {
                CStr::from_ptr(raw).to_string_lossy().into_owned()
            };
            if !found.iter().any(|f| f.0 == name) {
                found.push((name, elem));
            }
        }
        elem = next(elem);
    }
    Some(found)
}

/// # Safety
/// `lib` is libasound and `elem` a playback element of an open mixer.
// `c_long` is 32 bits on some targets.
#[allow(clippy::useless_conversion)]
unsafe fn element_state(lib: *mut c_void, elem: Handle, card: u32, name: &str) -> Option<Speaker> {
    type Range = unsafe extern "C" fn(Handle, *mut c_long, *mut c_long) -> c_int;
    type Get = unsafe extern "C" fn(Handle, c_int, *mut c_long) -> c_int;
    let range: Range = symbol(lib, c"snd_mixer_selem_get_playback_volume_range")?;
    let volume: Get = symbol(lib, c"snd_mixer_selem_get_playback_volume")?;
    let has_switch: unsafe extern "C" fn(Handle) -> c_int =
        symbol(lib, c"snd_mixer_selem_has_playback_switch")?;
    let switch_of: unsafe extern "C" fn(Handle, c_int, *mut c_int) -> c_int =
        symbol(lib, c"snd_mixer_selem_get_playback_switch")?;
    let db_range: Range = symbol(lib, c"snd_mixer_selem_get_playback_dB_range")?;
    let (mut vmin, mut vmax, mut value): (c_long, c_long, c_long) = (0, 0, 0);
    if range(elem, &mut vmin, &mut vmax) != 0 || volume(elem, 0, &mut value) < 0 {
        return None;
    }
    let mut switch = None;
    if has_switch(elem) != 0 {
        let mut on: c_int = 0;
        if switch_of(elem, 0, &mut on) >= 0 {
            switch = Some(on != 0);
        }
    }
    let (mut low, mut high): (c_long, c_long) = (0, 0);
    let db = (db_range(elem, &mut low, &mut high) >= 0).then(|| (i64::from(low), i64::from(high)));
    Some(Speaker {
        card,
        element: name.to_owned(),
        value: i64::from(value),
        vmin: i64::from(vmin),
        vmax: i64::from(vmax),
        switch,
        db,
        soft_mixer: None,
    })
}

#[cfg(test)]
mod tests {
    use super::{judge, parse_volume, property, source_id, Speaker, State};

    fn card(value: i64, db: (i64, i64), soft_mixer: bool) -> Speaker {
        Speaker {
            card: 2,
            element: "PCM".into(),
            value,
            vmin: 0,
            vmax: 100,
            switch: Some(true),
            db: Some(db),
            soft_mixer: Some(soft_mixer),
        }
    }

    #[test]
    fn muted_quiet_minimum_and_bogus_range_are_told_apart() {
        let bogus = (0, 39);
        let at = |v, hw: Option<&Speaker>| judge(v, hw, "5");
        assert_eq!(at(None, None).state, State::Unknown);
        assert_eq!(at(Some((0.5, false)), None).state, State::Ok);
        assert_eq!(
            at(Some((0.02, true)), None).text,
            "the sink is muted; the sink volume is 2 %. Fix: wpctl set-mute 5 0; wpctl set-volume 5 0.5"
        );
        assert_eq!(at(None, Some(&card(40, bogus, false))).state, State::Risk);
        assert_eq!(at(None, Some(&card(40, bogus, true))).state, State::Ok);
        assert_eq!(at(None, Some(&card(0, bogus, true))).state, State::Silent);
        assert_eq!(at(None, Some(&card(0, (-5100, 0), true))).state, State::Ok);
    }

    #[test]
    fn wpctl_output_is_read() {
        assert_eq!(parse_volume("Volume: 0.95 [MUTED]\n"), Some((0.95, true)));
        assert_eq!(parse_volume("nothing"), None);
        let status = " |  *   52. alsa_output.x  [vol: 1.00]\n  60. other\n";
        assert_eq!(source_id(status, "alsa_output.x").as_deref(), Some("52"));
        assert_eq!(source_id(status, "alsa_output"), None);
        let inspect = "  * device.id = \"40\"\n    alsa.card = \"2\"\n";
        assert_eq!(property(inspect, "device.id"), Some("40"));
        assert_eq!(property(inspect, "alsa.card"), Some("2"));
    }
}
