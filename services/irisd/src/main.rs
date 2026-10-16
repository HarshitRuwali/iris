//! irisd stub: reports whether the audio device and the Gochi serial port are
//! present, then exits 0. It does not open them (opening a serial port can
//! toggle DTR and reset the Gochi). No product logic yet.

use std::fs;
use std::os::unix::fs::FileTypeExt;

/// Describe `path` as present (with its kind) or not present.
fn probe(path: &str, want_dir: bool) -> String {
    match fs::metadata(path) {
        Ok(m) if want_dir && m.is_dir() => format!("{path} present (directory)"),
        Ok(m) if !want_dir && m.file_type().is_char_device() => {
            format!("{path} present (char device)")
        }
        Ok(_) => format!("{path} present but not the expected type"),
        Err(_) => format!("{path} not present"),
    }
}

fn main() {
    println!("irisd stub");
    // Container paths. compose maps the host devices onto these defaults.
    let audio = std::env::var("IRISD_AUDIO_PATH").unwrap_or_else(|_| "/dev/snd".into());
    let serial = std::env::var("IRISD_SERIAL_PATH").unwrap_or_else(|_| "/dev/ttyACM0".into());
    println!("irisd: audio {}", probe(&audio, true));
    println!("irisd: serial {}", probe(&serial, false));
}
