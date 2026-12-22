//! The players: Spotify Soloist through its own command, anything else through `playerctl`.
//! Soloist is used when it is the active Spotify Connect device.

use std::sync::{Arc, OnceLock};

use iris_core::text::{lines, trim};

use crate::effects::{Commands, Ran};
use crate::fault::{Fault, Outcome};
use crate::text::squash;

/// One player command gets this long.
pub const PLAYER_S: f64 = 3.0;
/// "Louder" and "quieter" move the volume by this many percent.
const STEP: i64 = 10;

/// What is loaded in a player.
#[derive(Clone, Debug, PartialEq)]
pub struct Now {
    pub playing: bool,
    pub title: String,
    pub artist: String,
    /// In percent, when the player says.
    pub volume: Option<i64>,
}

/// Which way "louder" and "quieter" go.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Step {
    Up,
    Down,
}

/// A failure whose kind says which sentence is spoken for it.
fn refused(kind: &'static str, ran: &Ran, name: &str) -> Fault {
    let text = trim(&ran.stderr);
    if text.is_empty() {
        return Fault::new(kind, format!("{name} exit {}", ran.code));
    }
    Fault::new(kind, text)
}

/// What `soloist ctl now` prints, `None` when nothing is loaded.
fn parse_now(text: &str) -> Option<Now> {
    let mut rows = lines(text).into_iter().map(trim).filter(|l| !l.is_empty());
    let (track, state) = (rows.next()?, rows.next()?);
    let (status, _) = state.split_once('|')?;
    let (title, artist) = match track.rsplit_once(" - ") {
        Some((title, artist)) if !title.is_empty() => (title, artist),
        _ => (track, ""),
    };
    let volume = crate::rx!(r"\bvol\s+(\d+)\s*%").and_then(|p| p.captures(state));
    Some(Now {
        playing: trim(status).eq_ignore_ascii_case("playing"),
        title: title.to_string(),
        artist: artist.to_string(),
        volume: volume.and_then(|v| v[1].parse().ok()),
    })
}

/// Spotify Soloist.
#[derive(Clone)]
pub struct Soloist {
    commands: Arc<dyn Commands>,
    bin: String,
    timeout: f64,
}

impl Soloist {
    pub fn new(commands: Arc<dyn Commands>, bin: String, timeout: f64) -> Soloist {
        Soloist {
            commands,
            bin,
            timeout,
        }
    }

    pub fn ctl(&self, args: &[&str]) -> Outcome<String> {
        let mut argv = vec![self.bin.as_str(), "ctl"];
        argv.extend(args);
        let ran = self.commands.run(&argv, self.timeout)?;
        if ran.code != 0 {
            return Err(refused("SoloistError", &ran, "soloist"));
        }
        Ok(ran.stdout)
    }

    /// Whether it runs and is the active device. Any failure is no.
    fn active(&self) -> bool {
        let status = self.ctl(&["status"]).unwrap_or_default();
        crate::text::has(crate::rx!(r"(?i)active device:\s*yes"), &status)
    }

    pub fn now(&self) -> Outcome<Option<Now>> {
        Ok(parse_now(&self.ctl(&["now"])?))
    }

    /// Whether it has a track playing; any failure is no.
    pub fn is_playing(&self) -> bool {
        matches!(self.now(), Ok(Some(now)) if now.playing)
    }

    pub fn pause(&self) -> Outcome<()> {
        self.ctl(&["pause"]).map(drop)
    }

    fn set_volume(&self, percent: i64) -> Outcome<()> {
        let level = percent.clamp(0, 100).to_string();
        self.ctl(&["volume", &level]).map(drop)
    }

    /// Become the active device and set its own volume back: activating can carry over the
    /// other device's.
    fn activate(&self, now: Option<&Now>) -> Outcome<()> {
        self.ctl(&["activate"])?;
        match now.and_then(|n| n.volume) {
            Some(volume) => self.set_volume(volume),
            None => Ok(()),
        }
    }

    /// Resume the loaded track although another device is active; false when nothing is loaded
    /// or it is down.
    pub fn take_over(&self) -> bool {
        let taken = self.now().and_then(|now| {
            let Some(now) = now else {
                return Ok(false);
            };
            self.activate(Some(&now))?;
            self.ctl(&["play"]).map(|_| true)
        });
        taken.unwrap_or(false)
    }

    /// Play `uri` from its start; false when it is down or refuses.
    pub fn start(&self, uri: &str) -> bool {
        let ready = if self.active() {
            Ok(())
        } else {
            self.now().and_then(|now| self.activate(now.as_ref()))
        };
        ready.and_then(|()| self.ctl(&["play", uri])).is_ok()
    }
}

/// Any other player, through MPRIS: a Spotify one when there is one, else the default.
#[derive(Clone)]
pub struct Playerctl {
    commands: Arc<dyn Commands>,
    timeout: f64,
    /// The player to control, listed once for one command of his.
    target: OnceLock<Option<String>>,
}

impl Playerctl {
    /// The names listed and the one to control (`None` is playerctl's default).
    fn players(&self) -> Outcome<(bool, Option<String>)> {
        let ran = self.commands.run(&["playerctl", "-l"], self.timeout)?;
        let listed = if ran.code == 0 {
            ran.stdout
        } else {
            String::new()
        };
        let mut names = listed.split_whitespace().peekable();
        let any = names.peek().is_some();
        let spotify = names.find(|n| n.starts_with("spotify"));
        Ok((any, spotify.map(str::to_string)))
    }

    fn ctl(&self, player: Option<&str>, args: &[&str]) -> Outcome<String> {
        let mut argv = vec!["playerctl"];
        argv.extend(player.iter().flat_map(|p| ["-p", p]));
        argv.extend(args);
        let ran = self.commands.run(&argv, self.timeout)?;
        if ran.code != 0 {
            return Err(refused("PlayerError", &ran, "playerctl"));
        }
        Ok(trim(&ran.stdout).to_string())
    }

    /// Run `args` on the player to control; an error when there is none.
    fn on_target(&self, args: &[&str]) -> Outcome<String> {
        if self.target.get().is_none() {
            let (any, chosen) = self.players()?;
            if !any {
                return Err(Fault::new("PlayerError", "no players"));
            }
            let _ = self.target.set(chosen);
        }
        let target = self.target.get().and_then(Option::as_deref);
        self.ctl(target, args)
    }

    /// Play what `player` has loaded; false when nothing is or it refused.
    fn play_loaded(&self, player: Option<&str>) -> Outcome<bool> {
        let played = self
            .ctl(player, &["metadata", "xesam:title"])
            .and_then(|title| {
                if title.is_empty() {
                    return Ok(false);
                }
                self.ctl(player, &["play"]).map(|_| true)
            });
        match played {
            Err(e) if e.kind == "PlayerError" => Ok(false),
            other => other,
        }
    }

    /// 0 to 1, `None` when it cannot be read as a number.
    fn volume(&self) -> Outcome<Option<f64>> {
        Ok(self.on_target(&["volume"])?.parse().ok())
    }
}

/// The player a command goes to.
pub enum Player {
    Soloist(Soloist),
    Other(Playerctl),
}

impl Player {
    /// Soloist when it is the active device, else playerctl.
    pub fn pick(soloist: Soloist) -> Player {
        if soloist.active() {
            return Player::Soloist(soloist);
        }
        Player::Other(Playerctl {
            commands: Arc::clone(&soloist.commands),
            timeout: soloist.timeout,
            target: OnceLock::new(),
        })
    }

    pub fn is_soloist(&self) -> bool {
        matches!(self, Player::Soloist(_))
    }

    /// `pause`, `next` or `previous`.
    pub fn press(&self, button: &str) -> Outcome<()> {
        let done = match self {
            Player::Soloist(s) if button == "previous" => s.ctl(&["prev"]),
            Player::Soloist(s) => s.ctl(&[button]),
            Player::Other(p) => p.on_target(&[button]),
        };
        done.map(drop)
    }

    /// Play what is loaded; `generic` ("play music") wants a Spotify player for it. False when
    /// nothing is loaded.
    pub fn play(&self, generic: bool) -> Outcome<bool> {
        match self {
            Player::Soloist(s) => {
                if s.now()?.is_none() {
                    return Ok(false);
                }
                s.ctl(&["play"]).map(|_| true)
            }
            Player::Other(p) => {
                let (any, chosen) = p.players()?;
                if (generic && chosen.is_none()) || !any {
                    return Ok(false);
                }
                p.play_loaded(chosen.as_deref())
            }
        }
    }

    pub fn now(&self) -> Outcome<Option<Now>> {
        let p = match self {
            Player::Soloist(s) => return s.now(),
            Player::Other(p) => p,
        };
        let row = p.on_target(&["metadata", "--format", "{{status}}\t{{title}}\t{{artist}}"])?;
        let mut parts = row.split('\t');
        let mut next = || parts.next().unwrap_or("").to_string();
        let (status, title, artist) = (next(), next(), next());
        Ok((!title.is_empty()).then(|| Now {
            playing: status == "Playing",
            title,
            artist,
            volume: None,
        }))
    }

    /// The volume in percent, `None` when it cannot be read.
    pub fn volume(&self) -> Outcome<Option<f64>> {
        match self {
            Player::Soloist(s) => Ok(s.now()?.and_then(|n| n.volume).map(|v| v as f64)),
            Player::Other(p) => Ok(p.volume()?.map(|v| v * 100.0)),
        }
    }

    pub fn set_volume(&self, percent: f64) -> Outcome<()> {
        match self {
            Player::Soloist(s) => s.set_volume(percent.round_ties_even() as i64),
            Player::Other(p) => {
                let level = format!("{:.2}", percent / 100.0);
                p.on_target(&["volume", &level]).map(drop)
            }
        }
    }

    /// One step from `base` (percent, else the volume now); the new volume, `None` when the
    /// player does not say where it was.
    pub fn step(&self, step: Step, base: Option<i64>) -> Outcome<Option<i64>> {
        let delta = if step == Step::Up { STEP } else { -STEP };
        match self {
            Player::Soloist(s) => {
                let now = match base {
                    Some(base) => Some(base),
                    None => s.now()?.and_then(|n| n.volume),
                };
                let now = now.ok_or_else(|| Fault::new("SoloistError", "volume unreadable"))?;
                let target = (now + delta).clamp(0, 100);
                s.set_volume(target)?;
                Ok(Some(target))
            }
            Player::Other(p) => {
                let before = p.volume()?;
                let sign = if step == Step::Up { "0.1+" } else { "0.1-" };
                p.on_target(&["volume", sign])?;
                let after = |v: f64| (v * 100.0 + delta as f64).round_ties_even() as i64;
                Ok(before.map(after))
            }
        }
    }
}

/// The player's line for a model. A title is untrusted text: no brackets, quotes or line breaks.
pub fn music_sentence(now: Option<&Now>) -> String {
    let Some(now) = now else {
        return String::new();
    };
    if !now.playing {
        return "Music: paused.".to_string();
    }
    let clean = |t: &str| {
        let plain: String = t
            .chars()
            .map(|c| if "[]\r\n\t\"".contains(c) { ' ' } else { c })
            .collect();
        crate::text::clip(&squash(&plain), 80).to_string()
    };
    match (clean(&now.title).as_str(), clean(&now.artist).as_str()) {
        ("", _) => "Music: playing.".to_string(),
        (title, "") => format!("Music: playing \"{title}\"."),
        (title, artist) => format!("Music: playing \"{title}\" by {artist}."),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::effects::fake::{Hands, World};

    const NOW: &str = "A - Song - The Band\n  playing | 0:09 / 4:01 | vol 55% | shuffle:on\n";

    fn soloist(world: &Arc<World>) -> Soloist {
        Soloist::new(Arc::new(Hands(Arc::clone(world))), "soloist".into(), 1.0)
    }

    #[test]
    fn what_is_playing_is_read_from_two_lines() {
        let now = parse_now(NOW).expect("now");
        assert_eq!(
            (now.title.as_str(), now.artist.as_str()),
            ("A - Song", "The Band")
        );
        assert_eq!((now.playing, now.volume), (true, Some(55)));
        assert_eq!(parse_now("Nothing loaded\n"), None);
        assert_eq!(
            music_sentence(Some(&now)),
            "Music: playing \"A - Song\" by The Band."
        );
        let sly = Now {
            title: "x]\n\"y".into(),
            artist: String::new(),
            ..now
        };
        assert_eq!(music_sentence(Some(&sly)), "Music: playing \"x y\".");
    }

    #[test]
    fn soloist_takes_over_with_its_own_volume() {
        let world = Arc::new(World::default());
        world.answer("ctl now", 0, NOW);
        assert!(soloist(&world).start("spotify:x"));
        assert_eq!(
            world.seen("run soloist ctl"),
            ["status", "now", "activate", "volume 55", "play spotify:x"]
        );
    }

    #[test]
    fn another_player_is_stepped_from_where_it_was() {
        let world = Arc::new(World::default());
        world.answer("playerctl -l", 0, "firefox\nspotifyd\n");
        world.answer("spotifyd volume", 0, "0.45\n");
        let player = Player::pick(soloist(&world));
        assert!(!player.is_soloist());
        assert_eq!(player.step(Step::Down, None), Ok(Some(35)));
        world.answer("playerctl -l", 1, "");
        let player = Player::pick(soloist(&world));
        assert_eq!(
            player.press("pause").map_err(|e| e.kind),
            Err("PlayerError")
        );
    }
}
