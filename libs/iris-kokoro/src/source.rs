//! The excitation of the vocoder: nine harmonics of the pitch plus noise, as a short-time
//! spectrum. And the way back: from the vocoder's spectrum to samples.

use crate::parts::{Grid, Result};
use iris_kernels::buf::Shared;
use iris_kernels::gemm::{multiply, Base, Packed, Rows};
use iris_kernels::math;
use iris_kernels::onnx::Weights;
use iris_kernels::pool::Pool;
use std::arch::x86_64::{
    _mm256_add_ps, _mm256_fmadd_ps, _mm256_loadu_ps, _mm256_mul_ps, _mm256_set1_ps, _mm256_setr_ps,
    _mm256_sqrt_ps, _mm256_storeu_ps,
};

/// Samples per value of the pitch curve.
const FRAME: usize = 300;
/// Length and hop of the spectrum, and its bins.
const WINDOW: usize = 20;
const HOP: usize = 5;
const BINS: usize = 11;
/// Channels of a spectrum row: magnitudes, then phases, padded to whole registers.
pub const SPECTRUM: usize = 24;
const RATE: f64 = 24_000.0;
/// Pitch (Hz) above which a frame is voiced.
const VOICED: f32 = 10.0;
/// Level of the harmonics, and of the noise in voiced and unvoiced frames.
const HARMONICS: f32 = 0.1;
const NOISE_VOICED: f32 = 0.003;
const NOISE_UNVOICED: f32 = 0.1 / 3.0;

/// Normally distributed values, made once and read from a random place for every frame.
pub struct Noise {
    table: Vec<f32>,
    state: u64,
    level: f32,
}

impl Noise {
    const LEN: usize = 1 << 16;

    /// `level` 1 is the model's own noise; 0 makes the output reproducible.
    pub fn new(seed: u64, level: f32) -> Self {
        let mut noise = Self {
            table: Vec::new(),
            state: seed | 1,
            level,
        };
        noise.table = (0..Self::LEN + FRAME)
            .map(|_| {
                let (a, b) = (noise.unit(), noise.unit());
                ((-2.0 * a.max(1e-300).ln()).sqrt() * (std::f64::consts::TAU * b).cos()) as f32
            })
            .collect();
        noise
    }

    fn next(&mut self) -> u64 {
        // SplitMix64.
        self.state = self.state.wrapping_add(0x9e37_79b9_7f4a_7c15);
        let mut z = self.state;
        z = (z ^ (z >> 30)).wrapping_mul(0xbf58_476d_1ce4_e5b9);
        z = (z ^ (z >> 27)).wrapping_mul(0x94d0_49bb_1331_11eb);
        z ^ (z >> 31)
    }

    fn unit(&mut self) -> f64 {
        (self.next() >> 11) as f64 / (1u64 << 53) as f64
    }

    fn place(&mut self) -> usize {
        self.next() as usize % Self::LEN
    }
}

pub struct Source {
    /// Weight of each harmonic, and the bias, of the linear layer that mixes them.
    mix: Vec<f32>,
    bias: f32,
    analysis: Packed,
}

/// The phase of one harmonic over half a frame: `start + slope * samples`, in half turns.
#[derive(Clone, Copy, Default)]
struct Ramp {
    start: f32,
    slope: f32,
}

impl Source {
    pub fn load(w: &Weights) -> Result<Self> {
        let mixer = "/decoder/generator/m_source/l_linear";
        let real = w.of("/decoder/generator/Conv", 1)?.data;
        let imaginary = w.of("/decoder/generator/Conv_1", 1)?.data;
        let analysis = Packed::new(WINDOW, 2 * BINS, |k, bin| {
            if bin < BINS {
                real[bin * WINDOW + k]
            } else {
                imaginary[(bin - BINS) * WINDOW + k]
            }
        });
        Ok(Self {
            mix: w.of(&format!("{mixer}/MatMul"), 1)?.data,
            bias: w.of(&format!("{mixer}/Add"), 0)?.data[0],
            analysis,
        })
    }

    /// The ramps of every half frame. The model sums the per-frame frequencies and then
    /// interpolates between frame centres; the sums are kept in `f64` and wrapped, so a long
    /// text does not lose phase precision.
    fn ramps(&self, pitch: &[f32]) -> Vec<Ramp> {
        let harmonics = self.mix.len();
        let turns = |frame: usize, h: usize| {
            let x = f64::from(pitch[frame]) * (h + 1) as f64 / RATE;
            x - x.floor()
        };
        let mut ramps = vec![Ramp::default(); 2 * pitch.len() * harmonics];
        for h in 0..harmonics {
            let mut centre = 0.0f64;
            for frame in 0..pitch.len() {
                let slope = turns(frame, h);
                let before = centre;
                centre = (centre + FRAME as f64 * slope).fract();
                let first = &mut ramps[2 * frame * harmonics + h];
                // First half: from the previous centre towards this one. The first sample
                // lies half a frame and half a sample after the previous centre.
                *first = if frame == 0 {
                    Ramp {
                        start: 2.0 * centre as f32,
                        slope: 0.0,
                    }
                } else {
                    let start = (before + (FRAME as f64 / 2.0 + 0.5) * slope).fract();
                    Ramp {
                        start: 2.0 * start as f32,
                        slope: 2.0 * slope as f32,
                    }
                };
                let next = if frame + 1 < pitch.len() {
                    turns(frame + 1, h)
                } else {
                    0.0
                };
                ramps[(2 * frame + 1) * harmonics + h] = Ramp {
                    start: 2.0 * (centre + 0.5 * next).fract() as f32,
                    slope: 2.0 * next as f32,
                };
            }
        }
        ramps
    }

    /// The excitation for a pitch curve, [`FRAME`] samples per value.
    pub fn wave(&self, pool: &mut Pool, pitch: &[f32], noise: &mut Noise) -> Vec<f32> {
        let ramps = self.ramps(pitch);
        let places: Vec<usize> = pitch.iter().map(|_| noise.place()).collect();
        let norm = self.mix.iter().map(|w| w * w).sum::<f32>().sqrt() * noise.level;
        let mut wave = vec![0.0f32; pitch.len() * FRAME];
        let to = Shared::new(&mut wave);
        pool.run(pitch.len().div_ceil(16), |task, _| {
            for frame in task * 16..pitch.len().min((task + 1) * 16) {
                let voiced = pitch[frame] > VOICED;
                let level = if voiced { NOISE_VOICED } else { NOISE_UNVOICED } * norm;
                let hiss = &noise.table[places[frame]..][..FRAME];
                let ramps = &ramps[2 * frame * self.mix.len()..][..2 * self.mix.len()];
                // SAFETY: each task writes the samples of its own frames.
                unsafe {
                    let out = std::slice::from_raw_parts_mut(to.get().add(frame * FRAME), FRAME);
                    self.frame(voiced.then_some(ramps), hiss, level, out);
                }
            }
        });
        wave
    }

    /// The short-time spectrum of the excitation, whose ends are held.
    pub fn spectrum(&self, pool: &mut Pool, wave: &[f32]) -> Grid {
        let pad = WINDOW / 2;
        let mut held = vec![wave[0]; pad];
        held.extend_from_slice(wave);
        held.resize(wave.len() + 2 * pad, wave[wave.len() - 1]);
        self.analyse(pool, &held, wave.len() / HOP + 1)
    }

    #[target_feature(enable = "avx2,fma")]
    fn frame(&self, ramps: Option<&[Ramp]>, hiss: &[f32], level: f32, out: &mut [f32]) {
        const HALF: usize = FRAME / 2;
        let count = _mm256_setr_ps(0.0, 1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0);
        for (half, out) in out.as_chunks_mut::<HALF>().0.iter_mut().enumerate() {
            let mut line = [0.0f32; HALF.next_multiple_of(8)];
            line[..HALF].copy_from_slice(&hiss[half * HALF..][..HALF]);
            for (block, line) in line.as_chunks_mut::<8>().0.iter_mut().enumerate() {
                let k = _mm256_add_ps(count, _mm256_set1_ps(8.0 * block as f32));
                let bias = _mm256_set1_ps(self.bias);
                // SAFETY: the chunk has eight elements.
                let hiss = unsafe { _mm256_loadu_ps(line.as_ptr()) };
                let mut sum = _mm256_fmadd_ps(hiss, _mm256_set1_ps(level), bias);
                let ramps = ramps.map_or(&[][..], |r| &r[half * self.mix.len()..]);
                for (ramp, mix) in ramps.iter().zip(&self.mix) {
                    let phase =
                        _mm256_fmadd_ps(k, _mm256_set1_ps(ramp.slope), _mm256_set1_ps(ramp.start));
                    sum =
                        _mm256_fmadd_ps(math::sin_pi(phase), _mm256_set1_ps(mix * HARMONICS), sum);
                }
                // SAFETY: as above.
                unsafe { _mm256_storeu_ps(line.as_mut_ptr(), math::tanh(sum)) };
            }
            out.copy_from_slice(&line[..HALF]);
        }
    }

    fn analyse(&self, pool: &mut Pool, wave: &[f32], steps: usize) -> Grid {
        let mut out = Grid::exact(steps, SPECTRUM);
        let to = Shared::new(out.rows_mut());
        let tasks = pool.threads() * 2;
        pool.run(tasks, |task, _| {
            let (from, end) = (task * steps / tasks, (task + 1) * steps / tasks);
            let mut raw = vec![0.0f32; (end - from) * self.analysis.width()];
            let rows = Rows {
                count: end - from,
                a: wave[from * HOP..].as_ptr(),
                a_stride: HOP,
                out: raw.as_mut_ptr(),
                out_stride: self.analysis.width(),
            };
            assert!((end - 1) * HOP + WINDOW <= wave.len());
            // SAFETY: the windows lie inside `wave` (checked above); each task writes its own
            // rows of the output.
            unsafe {
                multiply(rows, &self.analysis, 0..self.analysis.panels(), Base::Zero);
                let to = to.get().add(from * SPECTRUM);
                let out = std::slice::from_raw_parts_mut(to, (end - from) * SPECTRUM);
                polar(&raw, self.analysis.width(), out);
            }
        });
        out
    }
}

/// Real and imaginary parts to magnitude and angle.
#[target_feature(enable = "avx2,fma")]
fn polar(raw: &[f32], width: usize, out: &mut [f32]) {
    for (raw, out) in raw
        .chunks_exact(width)
        .zip(out.as_chunks_mut::<SPECTRUM>().0.iter_mut())
    {
        // Two overlapping registers cover the eleven bins.
        for at in [0, BINS - 8] {
            // SAFETY: `at + 8 <= BINS` and `2 * BINS <= SPECTRUM <= width`.
            unsafe {
                let re = _mm256_loadu_ps(raw.as_ptr().add(at));
                let im = _mm256_loadu_ps(raw.as_ptr().add(BINS + at));
                let square = _mm256_fmadd_ps(re, re, _mm256_mul_ps(im, im));
                let size = _mm256_sqrt_ps(_mm256_add_ps(square, _mm256_set1_ps(1e-14)));
                _mm256_storeu_ps(out.as_mut_ptr().add(at), size);
                _mm256_storeu_ps(out.as_mut_ptr().add(BINS + at), math::atan2(im, re));
            }
        }
    }
}

/// The inverse short-time transform: four overlapping windows per hop, as one product.
pub struct Synthesis {
    frames: Packed,
}

impl Synthesis {
    pub fn load(w: &Weights) -> Result<Self> {
        let real = w.of("/decoder/generator/ConvTranspose", 1)?.data;
        let imaginary = w.of("/decoder/generator/ConvTranspose_1", 1)?.data;
        // Hop `m` sums sample `5 l + q` of window `m - l`; the rows start at window `m - 3`.
        let frames = Packed::new(4 * SPECTRUM, HOP, |at, q| {
            let (back, channel) = (3 - at / SPECTRUM, at % SPECTRUM);
            let sample = back * HOP + q;
            match channel {
                0..BINS => real[channel * WINDOW + sample],
                BINS..22 => -imaginary[(channel - BINS) * WINDOW + sample],
                _ => 0.0,
            }
        });
        Ok(Self { frames })
    }

    /// Samples from rows of log magnitude and phase; overwrites `x`.
    pub fn run(&self, pool: &mut Pool, x: &mut Grid) -> Vec<f32> {
        let steps = x.steps - 1;
        let rows = Shared::new(x.rows_mut());
        let mut audio = vec![0.0f32; steps * HOP];
        let to = Shared::new(&mut audio);
        let tasks = pool.threads() * 2;
        let count = x.steps;
        pool.run(tasks, |task, _| {
            for step in task * count / tasks..(task + 1) * count / tasks {
                // SAFETY: each task changes its own rows.
                unsafe {
                    let row = rows.get().add(step * SPECTRUM);
                    cartesian(std::slice::from_raw_parts_mut(row, SPECTRUM));
                }
            }
        });
        let x = &*x;
        pool.run(tasks, |task, _| {
            let (from, end) = (task * steps / tasks, (task + 1) * steps / tasks);
            let mut raw = vec![0.0f32; (end - from) * self.frames.width()];
            let rows = Rows {
                count: end - from,
                a: x.before(1)[from * SPECTRUM..].as_ptr(),
                a_stride: SPECTRUM,
                out: raw.as_mut_ptr(),
                out_stride: self.frames.width(),
            };
            // SAFETY: sample row `i` is hop `i + 2` (the first two are trimmed), so it reads
            // the windows `i - 1` to `i + 2`, inside the padded grid; tasks write their own
            // samples.
            unsafe {
                multiply(rows, &self.frames, 0..self.frames.panels(), Base::Zero);
                let to = to.get().add(from * HOP);
                let out = std::slice::from_raw_parts_mut(to, (end - from) * HOP);
                let raw = raw.chunks_exact(self.frames.width());
                for (out, raw) in out.as_chunks_mut::<HOP>().0.iter_mut().zip(raw) {
                    out.copy_from_slice(&raw[..HOP]);
                }
            }
        });
        audio
    }
}

/// Log magnitude and phase input to real and imaginary parts, in place.
#[target_feature(enable = "avx2,fma")]
fn cartesian(row: &mut [f32]) {
    let mut out = [0.0f32; SPECTRUM];
    for at in [0, BINS - 8] {
        // SAFETY: `BINS + at + 8 <= SPECTRUM`.
        unsafe {
            let size = math::exp(_mm256_loadu_ps(row.as_ptr().add(at)));
            let phase = math::sin(_mm256_loadu_ps(row.as_ptr().add(BINS + at)));
            let (re, im) = (math::cos(phase), math::sin(phase));
            _mm256_storeu_ps(out.as_mut_ptr().add(at), _mm256_mul_ps(size, re));
            _mm256_storeu_ps(out.as_mut_ptr().add(BINS + at), _mm256_mul_ps(size, im));
        }
    }
    row.copy_from_slice(&out);
}
