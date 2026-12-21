//! Products of a vector with a matrix of signed bytes, for layers that run once per token.
//!
//! As floats such a matrix would be four times as large and stream from main memory for every
//! token. The input is rounded to 15 bits, so `vpmaddwd` can multiply and add pairs exactly: the
//! rounding error is about 2^-15 of the largest input, far below that of the bytes themselves.

use crate::buf::Buf;
use std::arch::x86_64::{
    __m128i, __m256i, _mm256_add_epi32, _mm256_cvtepi32_ps, _mm256_cvtepi8_epi16, _mm256_fmadd_ps,
    _mm256_loadu_ps, _mm256_madd_epi16, _mm256_set1_epi32, _mm256_set1_ps, _mm256_setzero_si256,
    _mm256_storeu_ps, _mm_load_si128,
};

/// Outputs made together: two registers of 32-bit sums.
const PANEL: usize = 16;
/// Most inputs a matrix may have: 2048 products of 2^13 and 2^7 stay below 2^31.
const MAX_INPUTS: usize = 2048;
/// The largest input becomes this.
const FULL: f32 = 8191.0;

/// A matrix of bytes times a scale, `inputs` by `outputs`.
pub struct Bytes {
    inputs: usize,
    outputs: usize,
    scale: f32,
    /// `[panel][pair of inputs][output][input of the pair]`, as bytes in an aligned buffer.
    data: Buf,
}

impl Bytes {
    /// The matrix whose element is `at(input, output) * scale`.
    pub fn new(inputs: usize, outputs: usize, scale: f32, at: impl Fn(usize, usize) -> i8) -> Self {
        assert!(inputs <= MAX_INPUTS);
        let pairs = inputs.div_ceil(2);
        let len = outputs.div_ceil(PANEL) * pairs * 2 * PANEL;
        let mut packed = vec![0u8; len];
        for output in 0..outputs {
            for input in 0..inputs {
                let place = (output / PANEL * pairs + input / 2) * 2 * PANEL;
                let place = place + output % PANEL * 2 + input % 2;
                packed[place] = at(input, output).cast_unsigned();
            }
        }
        let mut data = Buf::new(len / 4);
        for (to, from) in data.iter_mut().zip(packed.as_chunks::<4>().0) {
            *to = f32::from_le_bytes(*from);
        }
        Self {
            inputs,
            outputs,
            scale,
            data,
        }
    }

    pub fn inputs(&self) -> usize {
        self.inputs
    }

    /// Room a result needs: the outputs rounded up to whole panels.
    pub fn width(&self) -> usize {
        self.outputs.next_multiple_of(PANEL)
    }

    /// `out += x * self`.
    ///
    /// # Safety
    /// Needs AVX2 and FMA.
    #[target_feature(enable = "avx2,fma")]
    pub unsafe fn add_product(&self, x: &[f32], out: &mut [f32]) {
        assert!(x.len() == self.inputs && out.len() >= self.width());
        let largest = x.iter().fold(0.0f32, |most, x| most.max(x.abs()));
        if largest == 0.0 || !largest.is_finite() {
            return;
        }
        let up = FULL / largest;
        let mut pairs = [0i32; MAX_INPUTS / 2];
        for (pair, x) in pairs.iter_mut().zip(x.chunks(2)) {
            let round = |x: f32| (x * up).round_ties_even() as i32;
            let (low, high) = (round(x[0]), x.get(1).map_or(0, |x| round(*x)));
            *pair = high << 16 | (low & 0xffff);
        }
        let pairs = &pairs[..x.len().div_ceil(2)];
        let factor = _mm256_set1_ps(self.scale / up);
        let panels = out.as_chunks_mut::<PANEL>().0.iter_mut();
        for (panel, out) in panels.take(self.width() / PANEL).enumerate() {
            let from = panel * pairs.len() * 2 * PANEL;
            // SAFETY: a panel holds 32 bytes per pair; `from` is a multiple of 32 in a buffer
            // aligned to 64 bytes. `out` has sixteen elements.
            unsafe {
                let bytes = self.data.as_ptr().cast::<__m128i>().add(from / 16);
                let sums = panel_sums(pairs, bytes);
                for (sum, out) in sums.iter().zip(out.as_chunks_mut::<8>().0) {
                    let old = _mm256_loadu_ps(out.as_ptr());
                    let new = _mm256_fmadd_ps(_mm256_cvtepi32_ps(*sum), factor, old);
                    _mm256_storeu_ps(out.as_mut_ptr(), new);
                }
            }
        }
    }
}

#[inline]
#[target_feature(enable = "avx2,fma")]
unsafe fn panel_sums(pairs: &[i32], bytes: *const __m128i) -> [__m256i; 2] {
    let mut sums = [_mm256_setzero_si256(); 2];
    for (at, pair) in pairs.iter().enumerate() {
        let x = _mm256_set1_epi32(*pair);
        for (half, sum) in sums.iter_mut().enumerate() {
            // SAFETY: the caller passes 32 aligned bytes for every pair.
            let w = unsafe { _mm256_cvtepi8_epi16(_mm_load_si128(bytes.add(2 * at + half))) };
            *sum = _mm256_add_epi32(*sum, _mm256_madd_epi16(x, w));
        }
    }
    sums
}

#[cfg(test)]
mod tests {
    use super::Bytes;
    use crate::testing::{noise, supported};

    #[test]
    fn products_match_the_plain_sum() {
        if !supported() {
            return;
        }
        for (inputs, outputs) in [(1, 1), (7, 16), (640, 1025), (1024, 33), (2048, 16)] {
            let raw = noise(inputs * outputs, 7);
            let byte = |i: usize, o: usize| (raw[i * outputs + o] * 128.0) as i8;
            let matrix = Bytes::new(inputs, outputs, 0.01, byte);
            let x: Vec<f32> = noise(inputs, 8).iter().map(|x| x * 30.0).collect();
            let mut out = vec![1.0; matrix.width()];
            // SAFETY: AVX2 was checked above.
            unsafe { matrix.add_product(&x, &mut out) };
            for (o, got) in out[..outputs].iter().enumerate() {
                let terms = (0..inputs).map(|i| f64::from(x[i]) * f64::from(byte(i, o)) * 0.01);
                let want = 1.0 + terms.sum::<f64>();
                let slack = 1e-3 + inputs as f64 * 30.0 / 16382.0 * 1.28;
                assert!(
                    (f64::from(*got) - want).abs() < slack.min(0.3),
                    "{inputs} {o}"
                );
            }
        }
    }

    #[test]
    fn the_largest_values_do_not_overflow() {
        if !supported() {
            return;
        }
        let matrix = Bytes::new(2048, 16, 1.0, |_, o| if o % 2 == 0 { -128 } else { 127 });
        let mut out = vec![0.0; 16];
        // SAFETY: AVX2 was checked above.
        unsafe { matrix.add_product(&[2.0; 2048], &mut out) };
        assert_eq!(out[0], -2048.0 * 128.0 * 2.0);
        assert_eq!(out[1], 2048.0 * 127.0 * 2.0);
        // Nothing in, nothing added.
        unsafe { matrix.add_product(&[0.0; 2048], &mut out) };
        assert_eq!(out[1], 2048.0 * 127.0 * 2.0);
    }
}
