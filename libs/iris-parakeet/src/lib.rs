//! The Parakeet Unified recogniser (0.6B, int8) with its encoder on an integrated GPU.
//!
//! It reads the files sherpa-onnx uses and gives the text sherpa-onnx gives, up to the
//! rounding noise of the quantised graph: the same features, the same byte weights, the same
//! search with boosted hotwords. The encoder, nine tenths of the work, runs in Vulkan compute
//! shaders; the CPU only prepares its input and searches its output.

mod awake;
pub mod encoder;
pub mod features;
mod gpu;
pub mod hotwords;
pub mod search;
#[cfg(test)]
mod shader_tests;

use encoder::{Encoder, MAX_STEPS};
use features::Features;
use hotwords::Hotwords;
use iris_kernels::buf::release_free_memory;
use iris_kernels::onnx::Weights;
use search::{Search, BLANK};
use std::collections::HashMap;
use std::path::Path;
use std::time::Duration;

/// The loaded recogniser.
pub struct Recogniser {
    features: Features,
    encoder: Encoder,
    search: Search,
    hotwords: Hotwords,
    tokens: Vec<String>,
}

/// Which words to boost, and by how much.
pub struct Boost<'a> {
    /// A phrase a line.
    pub phrases: &'a Path,
    /// The pieces of the model's vocabulary with their scores.
    pub vocabulary: &'a Path,
    pub score: f32,
}

fn text(path: &Path) -> Result<String, String> {
    std::fs::read_to_string(path).map_err(|e| format!("cannot read {}: {e}", path.display()))
}

/// The pieces of `tokens.txt`, by their number.
fn read_tokens(dir: &Path) -> Result<Vec<String>, String> {
    let mut tokens = vec![String::new(); BLANK + 1];
    for line in text(&dir.join("tokens.txt"))?.lines() {
        let Some((piece, id)) = line.rsplit_once(' ') else {
            continue;
        };
        let id: usize = id
            .parse()
            .map_err(|_| "tokens.txt has a line without a number")?;
        *tokens.get_mut(id).ok_or("tokens.txt has too many tokens")? = piece.to_string();
    }
    Ok(tokens)
}

impl Recogniser {
    /// Load `encoder.int8.onnx`, `decoder.int8.onnx`, `joiner.int8.onnx` and `tokens.txt` from
    /// `dir`. Fails without a Vulkan GPU that can do half precision, on a CPU without AVX2, FMA
    /// and F16C, and on another model.
    pub fn load(dir: &Path, boost: Option<Boost>) -> Result<Self, String> {
        if !iris_kernels::supported() {
            return Err("this CPU lacks AVX2, FMA or F16C".into());
        }
        let tokens = read_tokens(dir)?;
        let ids: HashMap<String, usize> = tokens
            .iter()
            .enumerate()
            .map(|(i, t)| (t.clone(), i))
            .collect();
        let hotwords = match boost {
            Some(b) => Hotwords::new(&text(b.phrases)?, &text(b.vocabulary)?, &ids, b.score)?,
            None => Hotwords::default(),
        };
        let part = |name: &str| Weights::open(&dir.join(format!("{name}.int8.onnx")));
        let (encoder, joiner) = (part("encoder")?, part("joiner")?);
        let recogniser = Self {
            features: Features::default(),
            encoder: Encoder::load(&encoder, &joiner)?,
            search: Search::load(&part("decoder")?, &joiner)?,
            hotwords,
            tokens,
        };
        release_free_memory();
        Ok(recogniser)
    }

    /// The name of the GPU.
    pub fn device(&self) -> &str {
        self.encoder.device()
    }

    /// A clip will come within `time`: keep the GPU at speed until then. About 200 ms of notice
    /// make the decode three times as fast as from a GPU that has gone idle.
    pub fn wake(&self, time: Duration) {
        self.encoder.wake(time);
    }

    /// Longest clip in samples.
    pub const MAX_SAMPLES: usize = (MAX_STEPS * 8 - 1) * features::SAMPLE_RATE / 100;

    /// What is said in `audio`, 16 kHz samples in -1 to 1.
    pub fn transcribe(&mut self, audio: &[f32]) -> Result<String, String> {
        if Features::frames(audio.len()) == 0 {
            return Ok(String::new());
        }
        let features = self.features.of(audio);
        let x = self.encoder.run(&features)?;
        let tokens = self.search.run(&x, &self.hotwords);
        let text: String = tokens.iter().map(|t| self.tokens[*t].as_str()).collect();
        let text = text.replace('\u{2581}', " ");
        Ok(text.strip_prefix(' ').unwrap_or(&text).to_string())
    }
}
