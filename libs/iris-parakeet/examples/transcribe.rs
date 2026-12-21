//! `transcribe <model dir>`: the protocol of `iris-listen --transcribe` on stdin and stdout, for
//! `tools/asr-bench`. A request is a line with a byte count and that many bytes of 16 kHz mono
//! s16le; the answer is a line `TEXT <transcript>`. The environment variables HOTWORDS_FILE,
//! HOTWORDS_SCORE and BPE_VOCAB are the listener's. An empty result is tried once more with half
//! a second of silence on both sides, as the listener does. A line `wake` gets no answer: it
//! announces a request, as the listener does in the silence that ends an utterance.

use iris_parakeet::{Boost, Recogniser};
use std::io::{BufRead, Read, Write};
use std::path::PathBuf;
use std::time::Duration;

fn main() -> Result<(), String> {
    let dir = std::env::args().nth(1);
    let dir = PathBuf::from(dir.ok_or("usage: transcribe <model dir>")?);
    let path = |name: &str| std::env::var_os(name).map(PathBuf::from);
    let score = std::env::var("HOTWORDS_SCORE").ok();
    let score = score.and_then(|s| s.parse().ok()).unwrap_or(2.5);
    let recogniser = match (path("HOTWORDS_FILE"), path("BPE_VOCAB")) {
        (Some(phrases), Some(vocabulary)) => {
            let boost = Boost {
                phrases: &phrases,
                vocabulary: &vocabulary,
                score,
            };
            Recogniser::load(&dir, Some(boost))?
        }
        _ => Recogniser::load(&dir, None)?,
    };
    serve(recogniser).map_err(|e| e.to_string())
}

fn serve(mut recogniser: Recogniser) -> std::io::Result<()> {
    let mut out = std::io::stdout().lock();
    writeln!(out, "READY {}", recogniser.device())?;
    out.flush()?;
    let mut input = std::io::stdin().lock();
    let mut header = String::new();
    while input.read_line(&mut header)? > 0 {
        let line = std::mem::take(&mut header);
        if line.trim() == "wake" {
            recogniser.wake(Duration::from_secs(1));
            continue;
        }
        let mut pcm = vec![0u8; line.trim().parse().map_err(std::io::Error::other)?];
        input.read_exact(&mut pcm)?;
        let samples = pcm.as_chunks::<2>().0.iter();
        let mut audio: Vec<f32> = samples
            .map(|b| f32::from(i16::from_le_bytes(*b)) / 32768.0)
            .collect();
        let mut text = recogniser.transcribe(&audio);
        if text.as_ref().is_ok_and(|t| t.trim().is_empty()) {
            audio.splice(0..0, [0.0; 8000]);
            audio.extend([0.0; 8000]);
            text = recogniser.transcribe(&audio);
        }
        writeln!(out, "TEXT {}", text.map_err(std::io::Error::other)?)?;
        out.flush()?;
    }
    Ok(())
}
