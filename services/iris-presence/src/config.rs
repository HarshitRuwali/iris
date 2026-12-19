//! Settings: environment variables, then `~/.config/iris/env` for the keys the environment does
//! not set, with the defaults the Python program had.

use crate::net::Cidr;
use iris_core::text::{lines, trim};
use iris_spool::python_float;
use std::collections::HashMap;
use std::path::{Path, PathBuf};

/// Everything the program reads from its settings.
#[derive(Debug, Clone)]
pub struct Config {
    /// `IRIS_DATA_DIR`, else `~/.local/share/iris`.
    pub data: PathBuf,
    /// `IRIS_PRESENCE_PHONE`: the phone's tailnet name; empty when not set.
    pub phone: String,
    /// `IRIS_PRESENCE_LAN`: the home network.
    pub lan: Cidr,
    pub use_lamp: bool,
    pub use_matrix: bool,
    pub use_dusk: bool,
    pub greet: bool,
    pub pause_corpus: bool,
    /// `IRIS_PRESENCE_VOICE_MIN`: the lowest voiceprint score of a relay `his voice` line that
    /// counts as his speaker-verified voice (the relay's own mark is lower).
    pub voice_min: f64,
    /// `IRIS_WEATHER_LATLON`: the place, for sunset.
    pub latlon: Option<(f64, f64)>,
    pub tailscale: String,
    pub journalctl: String,
    pub ip: String,
    pub ping: String,
    pub lamp_bin: String,
    pub matrix_bin: String,
    pub corpus_index: PathBuf,
    pub pause_file: PathBuf,
}

/// Fill `env` from a `KEY=VALUE` file without overriding a key that is already set. A line
/// counts when its key is `[A-Z][A-Z0-9_]*`; the value is stripped and loses its quotes.
pub fn load_env_file(path: &Path, env: &mut HashMap<String, String>) {
    let Ok(bytes) = std::fs::read(path) else {
        return;
    };
    for line in lines(&String::from_utf8_lossy(&bytes)) {
        let Some((key, value)) = trim(line).split_once('=') else {
            continue;
        };
        let mut chars = key.chars();
        let shaped = chars.next().is_some_and(|c| c.is_ascii_uppercase())
            && chars.all(|c| c.is_ascii_uppercase() || c.is_ascii_digit() || c == '_');
        if shaped && !env.contains_key(key) {
            env.insert(
                key.to_owned(),
                trim(value).trim_matches(['\'', '"']).to_owned(),
            );
        }
    }
}

/// A switch: `1`, `true`, `yes` or `on` in any case, with the default when it is not set.
fn flag(env: &HashMap<String, String>, key: &str, default: bool) -> bool {
    let value = env
        .get(key)
        .map_or(if default { "1" } else { "0" }, String::as_str);
    ["1", "true", "yes", "on"].contains(&trim(value).to_lowercase().as_str())
}

/// The default of [`Config::voice_min`]: a gate score below this is no proof it was him.
pub const VOICE_MIN: f64 = 0.30;

/// `text` as a finite number, or `default` when it is missing, empty or no number.
fn parse_float(text: Option<&String>, default: f64) -> f64 {
    text.and_then(|t| python_float(t))
        .filter(|v| v.is_finite())
        .unwrap_or(default)
}

/// `(lat, lon)` from `lat,lon`; `None` for anything else.
pub fn parse_latlon(text: &str) -> Option<(f64, f64)> {
    let (lat, lon) = text.split_once(',')?;
    let (lat, lon) = (python_float(lat)?, python_float(lon)?);
    ((-90.0..=90.0).contains(&lat) && (-180.0..=180.0).contains(&lon)).then_some((lat, lon))
}

impl Config {
    /// The settings in `env`, with paths that default under `home`.
    pub fn from_env(env: &HashMap<String, String>, home: &Path) -> Result<Config, String> {
        let get = |key: &str, default: &str| {
            env.get(key)
                .map_or_else(|| default.to_owned(), Clone::clone)
        };
        let set = |key: &str| env.get(key).filter(|v| !v.is_empty());
        let data =
            set("IRIS_DATA_DIR").map_or_else(|| home.join(".local/share/iris"), PathBuf::from);
        let lan = get("IRIS_PRESENCE_LAN", "192.168.0.0/24");
        let bin =
            |key: &str, name: &str| get(key, &home.join(".local/bin").join(name).to_string_lossy());
        Ok(Config {
            phone: trim(set("IRIS_PRESENCE_PHONE").map_or("", String::as_str)).to_owned(),
            lan: Cidr::parse(&lan).map_err(|e| format!("IRIS_PRESENCE_LAN: {e}"))?,
            use_lamp: flag(env, "IRIS_PRESENCE_LAMP", true),
            use_matrix: flag(env, "IRIS_PRESENCE_MATRIX", true),
            use_dusk: flag(env, "IRIS_PRESENCE_DUSK", true),
            greet: flag(env, "IRIS_PRESENCE_GREET", false),
            pause_corpus: flag(env, "IRIS_PRESENCE_PAUSE_CORPUS", false),
            voice_min: parse_float(env.get("IRIS_PRESENCE_VOICE_MIN"), VOICE_MIN),
            latlon: parse_latlon(&get("IRIS_WEATHER_LATLON", "")),
            tailscale: get("IRIS_PRESENCE_TAILSCALE", "tailscale"),
            journalctl: get("IRIS_PRESENCE_JOURNALCTL", "journalctl"),
            ip: get("IRIS_PRESENCE_IP", "ip"),
            ping: get("IRIS_PRESENCE_PING", "ping"),
            lamp_bin: bin("IRIS_PRESENCE_LAMP_BIN", "iris-lamp"),
            matrix_bin: bin("IRIS_MATRIX_SEND", "iris-matrix-send"),
            corpus_index: set("IRIS_PRESENCE_CORPUS_INDEX")
                .map_or_else(|| data.join("corpus/index.jsonl"), PathBuf::from),
            pause_file: set("CORPUS_PAUSE_FILE")
                .map_or_else(|| home.join(".config/iris/corpus-paused"), PathBuf::from),
            data,
        })
    }

    /// `presence.json` in the data directory.
    pub fn state_file(&self) -> PathBuf {
        self.data.join("presence.json")
    }
}

#[cfg(test)]
mod tests {
    use super::{load_env_file, parse_latlon, Config};
    use iris_core::scratch::Scratch;
    use std::collections::HashMap;
    use std::path::Path;

    fn env(pairs: &[(&str, &str)]) -> HashMap<String, String> {
        pairs
            .iter()
            .map(|(k, v)| ((*k).to_owned(), (*v).to_owned()))
            .collect()
    }

    #[test]
    fn latlon_parsing() {
        assert_eq!(parse_latlon("51.48,0.0"), Some((51.48, 0.0)));
        assert_eq!(parse_latlon(" 1.5 , -2 "), Some((1.5, -2.0)));
        for bad in ["", "x,y", "95,0", "1,2,3", "0,181", "nan,0", "1"] {
            assert_eq!(parse_latlon(bad), None, "{bad:?}");
        }
    }

    #[test]
    fn the_voice_mark_is_a_finite_number_or_its_default() {
        for (value, want) in [
            (None, 0.30),
            (Some("0.15"), 0.15),
            (Some(""), 0.30),
            (Some("loud"), 0.30),
            (Some("nan"), 0.30),
            (Some("inf"), 0.30),
        ] {
            let pairs: Vec<(&str, &str)> = value
                .map(|v| ("IRIS_PRESENCE_VOICE_MIN", v))
                .into_iter()
                .collect();
            let cfg = Config::from_env(&env(&pairs), Path::new("/h")).unwrap();
            assert_eq!(cfg.voice_min, want, "{value:?}");
        }
    }

    #[test]
    fn the_defaults_are_the_documented_ones() {
        let cfg = Config::from_env(&env(&[]), Path::new("/h")).unwrap();
        assert_eq!(cfg.data, Path::new("/h/.local/share/iris"));
        assert_eq!(cfg.phone, "");
        assert_eq!(
            (
                cfg.use_lamp,
                cfg.use_matrix,
                cfg.use_dusk,
                cfg.greet,
                cfg.pause_corpus
            ),
            (true, true, true, false, false)
        );
        assert_eq!(cfg.lamp_bin, "/h/.local/bin/iris-lamp");
        assert_eq!(cfg.matrix_bin, "/h/.local/bin/iris-matrix-send");
        assert_eq!(
            (
                cfg.tailscale.as_str(),
                cfg.journalctl.as_str(),
                cfg.ip.as_str(),
                cfg.ping.as_str()
            ),
            ("tailscale", "journalctl", "ip", "ping")
        );
        assert_eq!(
            cfg.corpus_index,
            Path::new("/h/.local/share/iris/corpus/index.jsonl")
        );
        assert_eq!(cfg.pause_file, Path::new("/h/.config/iris/corpus-paused"));
        assert_eq!(
            cfg.state_file(),
            Path::new("/h/.local/share/iris/presence.json")
        );
        assert_eq!(cfg.latlon, None);
    }

    #[test]
    fn every_setting_is_read_from_its_variable() {
        let cfg = Config::from_env(
            &env(&[
                ("IRIS_DATA_DIR", "/d"),
                ("IRIS_PRESENCE_PHONE", "  my-phone "),
                ("IRIS_PRESENCE_LAMP", "off"),
                ("IRIS_PRESENCE_MATRIX", "No"),
                ("IRIS_PRESENCE_DUSK", "0"),
                ("IRIS_PRESENCE_GREET", " On "),
                ("IRIS_PRESENCE_PAUSE_CORPUS", "true"),
                ("IRIS_WEATHER_LATLON", "1.5,2.5"),
                ("IRIS_PRESENCE_LAN", "10.0.0.0/8"),
                ("IRIS_PRESENCE_LAMP_BIN", "/x/lamp"),
                ("IRIS_MATRIX_SEND", "/x/send"),
                ("IRIS_PRESENCE_CORPUS_INDEX", "/x/index"),
                ("CORPUS_PAUSE_FILE", "/x/paused"),
            ]),
            Path::new("/h"),
        )
        .unwrap();
        assert_eq!(
            (cfg.phone.as_str(), cfg.data.to_str(), cfg.latlon),
            ("my-phone", Some("/d"), Some((1.5, 2.5)))
        );
        assert_eq!(
            (
                cfg.use_lamp,
                cfg.use_matrix,
                cfg.use_dusk,
                cfg.greet,
                cfg.pause_corpus
            ),
            (false, false, false, true, true)
        );
        assert_eq!(
            (cfg.lamp_bin.as_str(), cfg.matrix_bin.as_str()),
            ("/x/lamp", "/x/send")
        );
        assert_eq!(
            (cfg.corpus_index.to_str(), cfg.pause_file.to_str()),
            (Some("/x/index"), Some("/x/paused"))
        );
    }

    #[test]
    fn an_empty_path_setting_is_the_default_and_a_bad_network_is_an_error() {
        let cfg = Config::from_env(
            &env(&[("IRIS_DATA_DIR", ""), ("CORPUS_PAUSE_FILE", "")]),
            Path::new("/h"),
        )
        .unwrap();
        assert_eq!(cfg.data, Path::new("/h/.local/share/iris"));
        assert_eq!(cfg.pause_file, Path::new("/h/.config/iris/corpus-paused"));
        assert!(Config::from_env(
            &env(&[("IRIS_PRESENCE_LAN", "192.168.0.1/24")]),
            Path::new("/h")
        )
        .is_err());
    }

    #[test]
    fn the_env_file_fills_only_missing_keys() {
        let dir = Scratch::new("presence-env").unwrap();
        let path = dir.join("env");
        std::fs::write(&path, "# c\nIRIS_WEATHER_LATLON=1.5,2.5\nIRIS_PLACE='Town'\nIRIS_PRESENCE_PHONE=other\nlower=x\n 1BAD=y\nNOEQUALS\n").unwrap();
        let mut got = env(&[("IRIS_PRESENCE_PHONE", "mine")]);
        load_env_file(&path, &mut got);
        assert_eq!(
            got,
            env(&[
                ("IRIS_PRESENCE_PHONE", "mine"),
                ("IRIS_WEATHER_LATLON", "1.5,2.5"),
                ("IRIS_PLACE", "Town")
            ])
        );
        let mut none = env(&[]);
        load_env_file(&dir.join("absent"), &mut none);
        assert!(none.is_empty());
    }
}
