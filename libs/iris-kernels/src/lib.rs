//! Hand-written AVX2 kernels for running small speech models on a CPU without a general
//! runtime: a fork-join [`pool`], packed matrix products ([`gemm`]), products with
//! byte weights ([`bytes`]), convolutions in the frequency domain ([`spectral`]), vector maths ([`math`]) and a reader for the weights of an
//! ONNX file ([`onnx`]).
//!
//! Everything here needs AVX2, FMA and F16C; call [`supported`] once before using any of it. On
//! other processors than x86-64 the crate is empty.
#![cfg(target_arch = "x86_64")]

pub mod buf;
pub mod bytes;
pub mod fft;
pub mod gemm;
pub mod math;
pub mod onnx;
pub mod pool;
pub mod spectral;

/// Whether this CPU has the instructions the kernels are written for.
pub fn supported() -> bool {
    is_x86_feature_detected!("avx2")
        && is_x86_feature_detected!("fma")
        && is_x86_feature_detected!("f16c")
}

#[cfg(test)]
mod testing {
    pub use super::supported;

    /// Reproducible values in -1 to 1.
    pub fn noise(len: usize, seed: u64) -> Vec<f32> {
        let mut state = seed.wrapping_mul(0x9e37_79b9_7f4a_7c15) | 1;
        (0..len)
            .map(|_| {
                state ^= state << 13;
                state ^= state >> 7;
                state ^= state << 17;
                (state >> 40) as f32 / (1u32 << 23) as f32 - 1.0
            })
            .collect()
    }
}
