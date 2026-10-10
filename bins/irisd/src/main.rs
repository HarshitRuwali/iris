//! irisd stub: reports whether the audio device and the Gochi serial port are
//! reachable, then exits 0. No product logic yet.

use std::fs::{self, OpenOptions};
use std::path::Path;

fn open_audio(path: &str) -> Result<usize, std::io::Error> {
    Ok(fs::read_dir(path)?.count())
}

fn open_serial(path: &str) -> Result<(), std::io::Error> {
    OpenOptions::new()
        .read(true)
        .write(true)
        .open(path)
        .map(drop)
}

fn main() {
    println!("irisd stub");
    let audio = std::env::var("IRIS_AUDIO_DEVICE").unwrap_or_else(|_| "/dev/snd".into());
    let serial = std::env::var("IRIS_SERIAL_DEVICE").unwrap_or_else(|_| "/dev/ttyACM0".into());
    if !Path::new(&audio).exists() {
        println!("irisd: audio device {audio} not present");
    } else {
        match open_audio(&audio) {
            Ok(n) => println!("irisd: opened audio device {audio} ({n} nodes)"),
            Err(e) => println!("irisd: audio device {audio} not usable: {e}"),
        }
    }
    if !Path::new(&serial).exists() {
        println!("irisd: serial port {serial} not present");
    } else {
        match open_serial(&serial) {
            Ok(()) => println!("irisd: opened serial port {serial}"),
            Err(e) => println!("irisd: serial port {serial} not usable: {e}"),
        }
    }
}
