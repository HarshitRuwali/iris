//! The Kokoro speech model (kokoro-multi-lang-v1_0, 24 kHz) on hand-written AVX2 kernels.
//!
//! It computes the same network from the same `model.onnx` as ONNX Runtime does, in `f32`; only
//! the way is different. The vocoder's long convolutions run in the frequency domain, and the
//! normalisation, the style and the activation around each one are part of the same pass over
//! the data. See `libs/iris-kernels` for the kernels.
//!
//! Text is not handled here: [`Kokoro::speak`] takes the token ids and the style vector.

mod bert;
mod decoder;
mod lstm;
mod parts;
mod prosody;
mod source;
mod vocoder;

use decoder::Decoder;
use iris_kernels::buf::release_free_memory;
use iris_kernels::onnx::Weights;
use iris_kernels::pool::Pool;
use prosody::{Prosody, TextEncoder};
use source::{Noise, Source};
use std::path::Path;
use vocoder::{Vocoder, Work};

/// Samples per second of the output.
pub const SAMPLE_RATE: u32 = 24_000;
/// Length of a style vector: the first half shapes the voice, the second the prosody.
pub const STYLE: usize = 256;

/// The loaded model with its threads and working memory.
pub struct Kokoro {
    pool: Pool,
    text: TextEncoder,
    prosody: Prosody,
    decoder: Decoder,
    source: Source,
    vocoder: Vocoder,
    noise: Noise,
    work: Work,
    metadata: Vec<(String, String)>,
}

impl Kokoro {
    /// Load `model` (the ONNX file) to run on `threads` threads. Fails on a CPU without AVX2,
    /// FMA and F16C and on a file that is not this model.
    pub fn load(model: &Path, threads: usize) -> Result<Self, String> {
        if !iris_kernels::supported() {
            return Err("this CPU lacks AVX2, FMA or F16C".into());
        }
        let w = Weights::open(model)?;
        let engine = Self {
            pool: Pool::new(threads),
            text: TextEncoder::load(&w)?,
            prosody: Prosody::load(&w)?,
            decoder: Decoder::load(&w)?,
            source: Source::load(&w)?,
            vocoder: Vocoder::load(&w)?,
            noise: Noise::new(seed(), 1.0),
            work: Work::default(),
            metadata: w.metadata().to_vec(),
        };
        release_free_memory();
        Ok(engine)
    }

    /// What the exporter wrote beside the model: sample rate, number of speakers and so on.
    pub fn metadata(&self) -> &[(String, String)] {
        &self.metadata
    }

    /// Replace the model's random breath noise by silence, so equal input gives equal output.
    pub fn without_noise(mut self) -> Self {
        self.noise = Noise::new(1, 0.0);
        self
    }

    /// Samples for `tokens` (with the padding token at both ends) in the voice of `style`.
    pub fn speak(&mut self, tokens: &[i64], style: &[f32], speed: f32) -> Result<Vec<f32>, String> {
        self.speak_traced(tokens, style, speed, &mut |_, _, _| {})
    }

    /// [`Kokoro::speak`], showing `see` the values between the parts: a name, the values step
    /// by step, and the number of values per step. `see` may change them, so a test can feed
    /// one part with reference values.
    pub fn speak_traced(
        &mut self,
        tokens: &[i64],
        style: &[f32],
        speed: f32,
        see: &mut dyn FnMut(&str, &mut [f32], usize),
    ) -> Result<Vec<f32>, String> {
        let (known, longest) = self.prosody.bert.limits();
        let tokens: Vec<usize> = tokens
            .iter()
            .map(|t| usize::try_from(*t).ok().filter(|t| *t < known))
            .collect::<Option<_>>()
            .ok_or("a token is outside the model's table")?;
        if tokens.is_empty() || tokens.len() > longest {
            return Err(format!(
                "{} tokens; the model takes 1 to {longest}",
                tokens.len()
            ));
        }
        if style.len() != STYLE || !(speed.is_finite() && speed > 0.0) {
            return Err("the style or the speed is not valid".into());
        }
        let (voice, manner) = style.split_at(STYLE / 2);
        let pool = &mut self.pool;
        let (counts, features) = self.prosody.timing(pool, &tokens, manner, speed);
        let mut lengths: Vec<f32> = counts.iter().map(|c| *c as f32).collect();
        see("durations", &mut lengths, 1);
        let mut curves = self.prosody.curves(pool, &features, &counts, manner);
        see("f0", &mut curves.pitch, 1);
        see("n", &mut curves.energy, 1);
        let content = self.text.run(pool, &tokens).repeat(&counts);
        let mut x = self.decoder.run(pool, &content, &curves, voice);
        let width = x.width;
        see("gen_in", x.rows_mut(), width);
        let mut wave = self.source.wave(pool, &curves.pitch, &mut self.noise);
        see("source", &mut wave, 1);
        let mut spectrum = self.source.spectrum(pool, &wave);
        let width = spectrum.width;
        see("har", spectrum.rows_mut(), width);
        Ok(self.vocoder.run(pool, &x, &spectrum, voice, &mut self.work))
    }
}

/// A seed that differs between runs of the program.
fn seed() -> u64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map_or(1, |d| d.as_nanos() as u64)
}
