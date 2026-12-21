//! Log-mel features as kaldi-native-fbank makes them for this model: 25 ms windows every 10 ms,
//! pre-emphasis, the "povey" window, 128 bands up to 7600 Hz on the Slaney mel scale, and every
//! band normalised over the clip.
//!
//! Eight frames go through one FFT at a time, one per lane.

use std::arch::x86_64::{
    __m256, _mm256_add_ps, _mm256_fmadd_ps, _mm256_fmsub_ps, _mm256_loadu_ps, _mm256_mul_ps,
    _mm256_set1_ps, _mm256_setzero_ps, _mm256_storeu_ps, _mm256_sub_ps,
};

/// Values of a frame.
pub const BANDS: usize = 128;
pub const SAMPLE_RATE: usize = 16_000;
const SHIFT: usize = 160;
const WINDOW: usize = 400;
const FFT: usize = 512;
const BINS: usize = FFT / 2 + 1;
const HIGH_HZ: f64 = 7600.0;
const EMPHASIS: f32 = 0.97;

pub struct Features {
    window: Vec<f32>,
    /// Cosine and sine of `2 pi k / 512`.
    turns: Vec<(f32, f32)>,
    /// First bin and weights of every band.
    bands: Vec<(usize, Vec<f32>)>,
}

/// The mel scale of Slaney's Auditory Toolbox: linear to 1 kHz, logarithmic above.
fn mel(hz: f64) -> f64 {
    if hz < 1000.0 {
        hz * 3.0 / 200.0
    } else {
        15.0 + 27.0 * (hz / 1000.0).ln() / 6.4f64.ln()
    }
}

fn hertz(mel: f64) -> f64 {
    if mel < 15.0 {
        mel * 200.0 / 3.0
    } else {
        1000.0 * ((mel - 15.0) * 6.4f64.ln() / 27.0).exp()
    }
}

impl Default for Features {
    fn default() -> Self {
        let phase = |i: usize, n: usize| std::f64::consts::TAU * i as f64 / n as f64;
        let window = (0..WINDOW)
            .map(|i| (0.5 - 0.5 * phase(i, WINDOW - 1).cos()).powf(0.85) as f32)
            .collect();
        let turns = (0..FFT)
            .map(|k| (phase(k, FFT).cos() as f32, phase(k, FFT).sin() as f32))
            .collect();
        let top = mel(HIGH_HZ);
        let edge = |i: usize| hertz(top * i as f64 / (BANDS + 1) as f64);
        let bands = (0..BANDS)
            .map(|band| {
                let (low, middle, high) = (edge(band), edge(band + 1), edge(band + 2));
                let weight = |bin: usize| {
                    let hz = bin as f64 * SAMPLE_RATE as f64 / FFT as f64;
                    let rise = (hz - low) / (middle - low);
                    let fall = (high - hz) / (high - middle);
                    (rise.min(fall).max(0.0) * 2.0 / (high - low)) as f32
                };
                let inside: Vec<usize> = (0..BINS).filter(|b| weight(*b) > 0.0).collect();
                let first = inside.first().copied().unwrap_or(0);
                (first, inside.iter().map(|b| weight(*b)).collect())
            })
            .collect();
        Self {
            window,
            turns,
            bands,
        }
    }
}

/// Sample `at` of the clip, which is mirrored at both ends.
fn mirrored(audio: &[f32], at: isize) -> f32 {
    let len = audio.len() as isize;
    let mut at = at;
    while at < 0 || at >= len {
        at = if at < 0 { -at - 1 } else { 2 * len - 1 - at };
    }
    audio[at as usize]
}

type Lanes = [f32; 8];

impl Features {
    /// Frames of a clip of `samples`.
    pub fn frames(samples: usize) -> usize {
        (samples + SHIFT / 2) / SHIFT
    }

    /// [`BANDS`] values a frame.
    pub fn of(&self, audio: &[f32]) -> Vec<f32> {
        let frames = Self::frames(audio.len());
        let mut out = vec![0.0; frames * BANDS];
        for first in (0..frames).step_by(8) {
            let mut lines = [[0.0f32; 8]; FFT];
            for lane in 0..8.min(frames - first) {
                self.window(audio, first + lane, lane, &mut lines);
            }
            // SAFETY: AVX2 was checked when the recogniser was loaded.
            let bands = unsafe { self.bands(&mut lines) };
            for (lane, out) in out[first * BANDS..].chunks_mut(BANDS).take(8).enumerate() {
                for (out, band) in out.iter_mut().zip(&bands) {
                    *out = band[lane].max(f32::EPSILON).ln();
                }
            }
        }
        normalise(&mut out);
        out
    }

    /// One windowed frame into one lane.
    fn window(&self, audio: &[f32], frame: usize, lane: usize, lines: &mut [Lanes; FFT]) {
        let start = (frame * SHIFT + SHIFT / 2) as isize - (WINDOW / 2) as isize;
        let mut before = mirrored(audio, start);
        for (i, window) in self.window.iter().enumerate() {
            let now = mirrored(audio, start + i as isize);
            lines[i][lane] = (now - EMPHASIS * before) * window;
            before = now;
        }
    }

    /// Band energies of eight frames.
    #[target_feature(enable = "avx2,fma")]
    fn bands(&self, lines: &mut [Lanes; FFT]) -> Vec<Lanes> {
        let zero = _mm256_setzero_ps();
        let (mut re, mut im) = ([zero; FFT], [zero; FFT]);
        for (i, line) in lines.iter().enumerate() {
            let to = i.reverse_bits() >> (usize::BITS - FFT.trailing_zeros());
            // SAFETY: a line has eight elements.
            re[to] = unsafe { _mm256_loadu_ps(line.as_ptr()) };
        }
        self.transform(&mut re, &mut im);
        self.bands
            .iter()
            .map(|(first, weights)| {
                let mut sum = zero;
                for (i, weight) in weights.iter().enumerate() {
                    let (re, im) = (re[first + i], im[first + i]);
                    let power = _mm256_fmadd_ps(re, re, _mm256_mul_ps(im, im));
                    sum = _mm256_fmadd_ps(power, _mm256_set1_ps(*weight), sum);
                }
                let mut out = [0.0; 8];
                // SAFETY: `out` has eight elements.
                unsafe { _mm256_storeu_ps(out.as_mut_ptr(), sum) };
                out
            })
            .collect()
    }

    /// Radix-2 FFT of input in bit-reversed order.
    #[target_feature(enable = "avx2,fma")]
    fn transform(&self, re: &mut [__m256; FFT], im: &mut [__m256; FFT]) {
        let mut half = 1;
        while half < FFT {
            for start in (0..FFT).step_by(2 * half) {
                for k in 0..half {
                    let (cos, sin) = self.turns[k * (FFT / 2 / half)];
                    let (c, s) = (_mm256_set1_ps(cos), _mm256_set1_ps(sin));
                    let (a, b) = (start + k, start + k + half);
                    // b times exp(-i phase)
                    let r = _mm256_fmadd_ps(re[b], c, _mm256_mul_ps(im[b], s));
                    let i = _mm256_fmsub_ps(im[b], c, _mm256_mul_ps(re[b], s));
                    re[b] = _mm256_sub_ps(re[a], r);
                    im[b] = _mm256_sub_ps(im[a], i);
                    re[a] = _mm256_add_ps(re[a], r);
                    im[a] = _mm256_add_ps(im[a], i);
                }
            }
            half *= 2;
        }
    }
}

/// Zero mean and unit deviation over the clip, band by band.
fn normalise(x: &mut [f32]) {
    let frames = (x.len() / BANDS) as f64;
    for band in 0..BANDS {
        let column = || x.iter().skip(band).step_by(BANDS).map(|v| f64::from(*v));
        let mean = column().sum::<f64>() / frames;
        let deviation = (column().map(|v| (v - mean).powi(2)).sum::<f64>() / frames).sqrt();
        for v in x.iter_mut().skip(band).step_by(BANDS) {
            *v = ((f64::from(*v) - mean) / (deviation + 1e-5)) as f32;
        }
    }
}
