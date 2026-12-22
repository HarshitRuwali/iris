//! The Parakeet Unified recogniser (0.6B, int8) with its encoder on an integrated GPU.
//!
//! It reads the files sherpa-onnx uses and does what sherpa-onnx does with them: the same
//! features, the same byte weights, the same search with boosted hotwords. Only the rounding of
//! the activations differs (see the README, "How close it is to sherpa-onnx"). The encoder, nine tenths of the work, runs in Vulkan compute
//! shaders; the CPU only prepares its input and searches its output.

#[cfg(target_arch = "x86_64")]
mod awake;
#[cfg(target_arch = "x86_64")]
pub mod encoder;
#[cfg(target_arch = "x86_64")]
pub mod features;
#[cfg(target_arch = "x86_64")]
mod gpu;
#[cfg(target_arch = "x86_64")]
pub mod hotwords;
#[cfg(target_arch = "x86_64")]
mod recogniser;
#[cfg(not(target_arch = "x86_64"))]
#[path = "elsewhere.rs"]
mod recogniser;
#[cfg(target_arch = "x86_64")]
pub mod search;
#[cfg(all(test, target_arch = "x86_64"))]
mod shader_tests;

pub use recogniser::Recogniser;
use std::path::Path;

/// Which words to boost, and by how much.
pub struct Boost<'a> {
    /// A phrase a line.
    pub phrases: &'a Path,
    /// The pieces of the model's vocabulary with their scores.
    pub vocabulary: &'a Path,
    pub score: f32,
}
