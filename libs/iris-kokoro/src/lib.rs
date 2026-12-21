//! The Kokoro speech model (kokoro-multi-lang-v1_0, 24 kHz) on hand-written AVX2 kernels.
//!
//! It computes the same network from the same `model.onnx` as ONNX Runtime does, in `f32`; only
//! the way is different. The vocoder's long convolutions run in the frequency domain, and the
//! normalisation, the style and the activation around each one are part of the same pass over
//! the data. See `libs/iris-kernels` for the kernels.
//!
//! Text is not handled here: [`Kokoro::speak`] takes the token ids and the style vector.

#[cfg(target_arch = "x86_64")]
mod bert;
#[cfg(target_arch = "x86_64")]
mod decoder;
#[cfg(target_arch = "x86_64")]
mod engine;
#[cfg(not(target_arch = "x86_64"))]
#[path = "elsewhere.rs"]
mod engine;
#[cfg(target_arch = "x86_64")]
mod lstm;
#[cfg(target_arch = "x86_64")]
mod parts;
#[cfg(target_arch = "x86_64")]
mod prosody;
#[cfg(target_arch = "x86_64")]
mod source;
#[cfg(target_arch = "x86_64")]
mod vocoder;

pub use engine::Kokoro;

/// Samples per second of the output.
pub const SAMPLE_RATE: u32 = 24_000;
/// Length of a style vector: the first half shapes the voice, the second the prosody.
pub const STYLE: usize = 256;
