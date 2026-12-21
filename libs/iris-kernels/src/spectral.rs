//! One-dimensional convolutions computed in the frequency domain.
//!
//! The signal is cut into overlapping tiles of `n` steps. Each tile is transformed by a small
//! real FFT, every frequency becomes one matrix product over the channels, and the inverse FFT
//! gives `n - kernel + 1` finished steps (overlap-save). For 11 taps and `n = 32` that is 47
//! real products per 22 steps instead of 242, and the transforms cost little because every
//! channel is transformed once but used by all output channels.
//!
//! A complex product takes three real ones (Gauss): with `x = a + ib` and `w = c + id`,
//! `ac`, `bd` and `(a + b)(c + d)` give `ac - bd` and `(a + b)(c + d) - ac - bd`.
//!
//! A dilation of `d` is the same convolution on `d` interleaved signals, so a tile of residue
//! `r` simply reads every `d`-th step.

use crate::buf::{Buf, Shared};
use crate::fft::{forward16, forward32, forward8, inverse16, inverse32, inverse8, Spectrum};
use crate::gemm::{multiply, Base, Packed, Rows};
use crate::pool::Pool;
use std::arch::x86_64::{
    __m256, _mm256_add_ps, _mm256_fmadd_ps, _mm256_loadu_ps, _mm256_set1_ps, _mm256_setzero_ps,
    _mm256_storeu_ps, _mm256_sub_ps,
};
use std::ops::Range;

/// Tiles a task aims for: many, so that each pass over the weights serves many rows, but few
/// enough that the spectra of one task stay near the L2 cache. With 256 channels the weights
/// weigh more (measured: 48 beats 24 by a third there, and loses at 128 channels).
fn tiles_wanted(channels: usize) -> usize {
    if channels > 128 {
        48
    } else {
        24
    }
}
/// Floats between the spectra of two frequencies, on top of their size: without it they would
/// all start in the same cache set.
const SKEW: usize = 16;

/// The form of a convolution: `cin` channels in, `cout` out, "same" padding.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Shape {
    pub cin: usize,
    pub cout: usize,
    pub kernel: usize,
    pub dilation: usize,
    /// FFT length: 8, 16 or 32, longer than the kernel.
    pub tile: usize,
}

/// A convolution with its weights in the frequency domain.
pub struct Conv {
    shape: Shape,
    /// One matrix per real product: bin 0, bin n/2, then re, im and re + im of each bin; in
    /// half precision, scaled so that the largest weight of all is between 1 and 2.
    weights: Vec<Packed>,
    /// Undoes that scale, and the factor `n` of the inverse FFT.
    scale: f32,
    bias: Buf,
}

/// Where a convolution puts its result.
pub struct Sink<'a> {
    /// `time` rows of `cout` channels.
    pub out: &'a mut [f32],
    /// Added to the result, as the shortcut of a residual block.
    pub shortcut: Option<&'a [f32]>,
    /// Add to `out` instead of overwriting it.
    pub accumulate: bool,
    /// Mean and variance over time of each channel of what `out` holds in the end.
    pub moments: &'a mut Moments,
}

/// Per-channel mean and variance over time.
#[derive(Default)]
pub struct Moments {
    pub mean: Vec<f32>,
    pub variance: Vec<f32>,
}

/// Reused memory of [`Conv::run`].
#[derive(Default)]
pub struct Scratch {
    work: Buf,
    sums: Buf,
}

impl Conv {
    /// `weight` is `[cout][cin][kernel]`, `bias` has `cout` values.
    pub fn new(shape: Shape, weight: &[f32], bias: &[f32]) -> Self {
        let Shape {
            cin,
            cout,
            kernel,
            tile,
            ..
        } = shape;
        assert_eq!(weight.len(), cin * cout * kernel);
        assert!(kernel < tile && cin % 8 == 0 && cout % 8 == 0);
        let taps: Vec<Packed> = (0..kernel)
            .map(|k| Packed::new(cin, cout, |i, o| weight[(o * cin + i) * kernel + k]))
            .collect();
        // The conjugate spectrum turns the product into a correlation, which is what the
        // networks call a convolution.
        let part = |f: usize, k: usize| {
            let p = std::f64::consts::TAU * (f * k) as f64 / tile as f64;
            (p.cos(), p.sin())
        };
        let mix = |c: &dyn Fn(usize) -> f64| {
            let c: Vec<f32> = (0..kernel).map(|k| c(k) as f32).collect();
            Packed::combine(&taps, &c)
        };
        let mut weights = vec![mix(&|k| part(0, k).0), mix(&|k| part(tile / 2, k).0)];
        for f in 1..tile / 2 {
            weights.push(mix(&|k| part(f, k).0));
            weights.push(mix(&|k| part(f, k).1));
            weights.push(mix(&|k| part(f, k).0 + part(f, k).1));
        }
        let largest = weights.iter().map(Packed::largest).fold(0.0, f32::max);
        let scale = (-largest.max(f32::MIN_POSITIVE).log2().floor()).exp2();
        Self {
            shape,
            weights: weights.iter().map(|w| w.halved(scale)).collect(),
            scale: 1.0 / (scale * tile as f32),
            bias: bias.into(),
        }
    }

    pub fn shape(&self) -> Shape {
        self.shape
    }

    /// Memory of the weights in bytes.
    pub fn bytes(&self) -> usize {
        self.weights.iter().map(Packed::bytes).sum()
    }

    /// Finished steps per tile.
    fn valid(&self) -> usize {
        self.shape.tile - self.shape.kernel + 1
    }

    /// Tile groups per task. One group is `dilation` tiles, which together finish
    /// `dilation * valid` consecutive steps.
    fn groups_per_task(&self, groups: usize, threads: usize) -> usize {
        let d = self.shape.dilation;
        let wanted = tiles_wanted(self.shape.cin).div_ceil(d);
        let rounds = (groups as f32 / (threads * wanted) as f32).round().max(1.0);
        let per_task = groups.div_ceil(threads * rounds as usize);
        // Whole strips of six rows keep the micro-kernel full.
        (per_task..per_task + 6)
            .find(|g| (g * d).is_multiple_of(6))
            .unwrap_or(per_task)
    }

    /// Convolve `time` steps. `load(rows, dst)` writes the input rows (within `0..time`, `cin`
    /// channels each) to `dst`; it runs inside the tasks, so an activation can be applied there
    /// while the data is in cache.
    pub fn run<L>(&self, pool: &mut Pool, scratch: &mut Scratch, time: usize, load: L, sink: Sink)
    where
        L: Fn(Range<usize>, &mut [f32]) + Sync,
    {
        let Shape { cin, cout, .. } = self.shape;
        assert!(sink.out.len() >= time * cout);
        assert!(sink.shortcut.is_none_or(|s| s.len() >= time * cout));
        assert!(time > 0, "nothing to convolve");
        let step = self.valid() * self.shape.dilation;
        let groups = time.div_ceil(step);
        let per_task = self.groups_per_task(groups, pool.threads());
        let tasks = groups.div_ceil(per_task);
        let layout = Layout::new(self, per_task);
        let threads = pool.threads();
        scratch.work.grow(layout.total * threads);
        scratch.sums.grow(tasks * 2 * cout);
        let work = Shared::new(&mut scratch.work);
        let sums = Shared::new(&mut scratch.sums);
        let out = Shared::new(sink.out);
        let _ = cin;
        pool.run(tasks, |task, worker| {
            let first = task * per_task;
            let part = Part {
                groups: first..groups.min(first + per_task),
                time,
                out: out.get(),
                shortcut: sink.shortcut,
                accumulate: sink.accumulate,
            };
            // SAFETY: every worker has its own piece of `work` and every task its own sums
            // and its own rows of `out`; the CPU was checked when the engine was built.
            unsafe {
                let work = std::slice::from_raw_parts_mut(
                    work.get().add(worker * layout.total),
                    layout.total,
                );
                let sums =
                    std::slice::from_raw_parts_mut(sums.get().add(task * 2 * cout), 2 * cout);
                self.task(&layout, &part, work, sums, &load);
            }
        });
        sink.moments.collect(&scratch.sums, tasks, cout, time);
    }

    #[target_feature(enable = "avx2,fma")]
    unsafe fn task<L>(
        &self,
        layout: &Layout,
        part: &Part,
        work: &mut [f32],
        sums: &mut [f32],
        load: &L,
    ) where
        L: Fn(Range<usize>, &mut [f32]),
    {
        let Shape {
            cin,
            kernel,
            dilation,
            tile,
            ..
        } = self.shape;
        let (input, spectra) = work.split_at_mut(layout.input);
        let (x, y) = spectra.split_at_mut(layout.x_stride * self.weights.len());
        // The input rows this task needs, zeros outside the signal.
        let count = part.groups.len();
        let first = part.groups.start * self.valid() * dilation;
        let rows = count * self.valid() * dilation + (kernel - 1) * dilation;
        let pad = (kernel - 1) / 2 * dilation;
        let from = first.saturating_sub(pad);
        let to = (first + rows - pad).min(part.time);
        let lead = (pad + from - first) * cin;
        let filled = lead + (to - from) * cin;
        input[..lead].fill(0.0);
        input[filled..rows * cin].fill(0.0);
        load(from..to, &mut input[lead..filled]);
        // SAFETY: `x` and `y` hold one block of `tiles` rows per product (see `Layout`).
        unsafe {
            match tile {
                8 => forward_all_8(self, count, input, x, layout.x_stride),
                16 => forward_all_16(self, count, input, x, layout.x_stride),
                _ => forward_all_32(self, count, input, x, layout.x_stride),
            }
            for (p, weights) in self.weights.iter().enumerate() {
                let rows = Rows {
                    count: count * dilation,
                    a: x[p * layout.x_stride..].as_ptr(),
                    a_stride: cin,
                    out: y[p * layout.y_stride..].as_mut_ptr(),
                    out_stride: weights.width(),
                };
                multiply(rows, weights, 0..weights.panels(), Base::Zero);
            }
            sums.fill(0.0);
            match tile {
                8 => inverse_all_8(self, part, y, layout.y_stride, sums),
                16 => inverse_all_16(self, part, y, layout.y_stride, sums),
                _ => inverse_all_32(self, part, y, layout.y_stride, sums),
            }
        }
    }
}

/// How a worker's memory is divided for tasks of a given size.
struct Layout {
    input: usize,
    x_stride: usize,
    y_stride: usize,
    total: usize,
}

impl Layout {
    fn new(conv: &Conv, groups: usize) -> Self {
        let s = conv.shape;
        let tiles = groups * s.dilation;
        let rows = tiles * conv.valid() + (s.kernel - 1) * s.dilation;
        let input = rows * s.cin + SKEW;
        let x_stride = tiles * s.cin + SKEW;
        let y_stride = tiles * conv.weights[0].width() + SKEW;
        let total = input + (x_stride + y_stride) * conv.weights.len();
        Self {
            input,
            x_stride,
            y_stride,
            total: total.next_multiple_of(1024) + SKEW,
        }
    }
}

/// The share of one task in the output.
struct Part<'a> {
    groups: Range<usize>,
    time: usize,
    out: *mut f32,
    shortcut: Option<&'a [f32]>,
    accumulate: bool,
}

impl Moments {
    /// Combine the sums of the tasks. The totals are `f64`: a mean far from zero would
    /// otherwise eat the digits of the variance.
    fn collect(&mut self, sums: &[f32], tasks: usize, channels: usize, time: usize) {
        self.mean.resize(channels, 0.0);
        self.variance.resize(channels, 0.0);
        for c in 0..channels {
            let (mut sum, mut square) = (0.0f64, 0.0f64);
            for task in 0..tasks {
                sum += f64::from(sums[task * 2 * channels + c]);
                square += f64::from(sums[(task * 2 + 1) * channels + c]);
            }
            let mean = sum / time as f64;
            self.mean[c] = mean as f32;
            self.variance[c] = (square / time as f64 - mean * mean).max(0.0) as f32;
        }
    }
}

macro_rules! tiles {
    ($forward_all:ident, $forward:ident, $inverse_all:ident, $inverse:ident, $n:literal) => {
        /// Transform every tile of a task and lay the products' left-hand sides out by
        /// frequency.
        #[target_feature(enable = "avx2,fma")]
        unsafe fn $forward_all(
            conv: &Conv,
            groups: usize,
            input: &[f32],
            x: &mut [f32],
            stride: usize,
        ) {
            let Shape { cin, dilation, .. } = conv.shape;
            let step = conv.valid() * dilation;
            for tile in 0..groups * dilation {
                let row = tile / dilation * step + tile % dilation;
                for c in (0..cin).step_by(8) {
                    let from = &input[row * cin + c..][..($n - 1) * dilation * cin + 8];
                    let to = &mut x[tile * cin + c..][..(3 * ($n / 2) - 2) * stride + 8];
                    // SAFETY: the two slices above cover every read and every write.
                    unsafe {
                        let s = $forward(from.as_ptr(), dilation * cin);
                        let to = to.as_mut_ptr();
                        _mm256_storeu_ps(to, s.re[0]);
                        _mm256_storeu_ps(to.add(stride), s.re[$n / 2]);
                        for f in 1..$n / 2 {
                            let to = to.add((3 * f - 1) * stride);
                            _mm256_storeu_ps(to, s.re[f]);
                            _mm256_storeu_ps(to.add(stride), s.im[f]);
                            _mm256_storeu_ps(to.add(2 * stride), _mm256_add_ps(s.re[f], s.im[f]));
                        }
                    }
                }
            }
        }

        /// Put the products together, transform back and write the finished steps.
        #[target_feature(enable = "avx2,fma")]
        unsafe fn $inverse_all(
            conv: &Conv,
            part: &Part,
            y: &[f32],
            stride: usize,
            sums: &mut [f32],
        ) {
            let Shape { cout, dilation, .. } = conv.shape;
            let (valid, width) = (conv.valid(), conv.weights[0].width());
            let step = valid * dilation;
            let (sum, square) = sums.split_at_mut(cout);
            for tile in 0..part.groups.len() * dilation {
                let row = (part.groups.start + tile / dilation) * step + tile % dilation;
                // Steps of this tile that lie inside the signal.
                let steps = part.time.saturating_sub(row).div_ceil(dilation).min(valid);
                for c in (0..cout).step_by(8) {
                    let from = &y[tile * width + c..][..(3 * ($n / 2) - 2) * stride + 8];
                    // SAFETY: `from` covers every load of this tile.
                    let samples = unsafe {
                        let load = |p: usize| _mm256_loadu_ps(from.as_ptr().add(p * stride));
                        let zero = _mm256_setzero_ps();
                        let mut s = Spectrum {
                            re: [zero; $n / 2 + 1],
                            im: [zero; $n / 2 + 1],
                        };
                        s.re[0] = load(0);
                        s.re[$n / 2] = load(1);
                        for f in 1..$n / 2 {
                            let (ac, bd) = (load(3 * f - 1), load(3 * f));
                            s.re[f] = _mm256_sub_ps(ac, bd);
                            s.im[f] = _mm256_sub_ps(load(3 * f + 1), _mm256_add_ps(ac, bd));
                        }
                        $inverse(&s)
                    };
                    // SAFETY: rows below `time` of the output belong to this task alone, and
                    // `c + 8 <= cout`.
                    unsafe {
                        let at = Column {
                            out: part.out.add(row * cout + c),
                            shortcut: part.shortcut.map(|s| s[row * cout + c..].as_ptr()),
                            stride: dilation * cout,
                            accumulate: part.accumulate,
                            bias: _mm256_loadu_ps(conv.bias[c..][..8].as_ptr()),
                            scale: _mm256_set1_ps(conv.scale),
                        };
                        at.write(&samples[..steps], &mut sum[c..][..8], &mut square[c..][..8]);
                    }
                }
            }
        }
    };
}

tiles!(forward_all_8, forward8, inverse_all_8, inverse8, 8);
tiles!(forward_all_16, forward16, inverse_all_16, inverse16, 16);
tiles!(forward_all_32, forward32, inverse_all_32, inverse32, 32);

/// Eight channels of the output, every `stride` floats a step.
struct Column {
    out: *mut f32,
    shortcut: Option<*const f32>,
    stride: usize,
    accumulate: bool,
    bias: __m256,
    scale: __m256,
}

impl Column {
    /// Scale the samples, add bias and shortcut, store them and count them in the sums.
    #[inline]
    #[target_feature(enable = "avx2,fma")]
    unsafe fn write(&self, samples: &[__m256], sum: &mut [f32], square: &mut [f32]) {
        // SAFETY: the caller vouches for `samples.len()` steps of both columns; the sums are
        // eight floats each.
        unsafe {
            let mut total = _mm256_loadu_ps(sum.as_ptr());
            let mut squares = _mm256_loadu_ps(square.as_ptr());
            for (i, y) in samples.iter().enumerate() {
                let mut v = _mm256_fmadd_ps(*y, self.scale, self.bias);
                if let Some(shortcut) = self.shortcut {
                    v = _mm256_add_ps(v, _mm256_loadu_ps(shortcut.add(i * self.stride)));
                }
                let to = self.out.add(i * self.stride);
                if self.accumulate {
                    v = _mm256_add_ps(v, _mm256_loadu_ps(to));
                }
                total = _mm256_add_ps(total, v);
                squares = _mm256_fmadd_ps(v, v, squares);
                _mm256_storeu_ps(to, v);
            }
            _mm256_storeu_ps(sum.as_mut_ptr(), total);
            _mm256_storeu_ps(square.as_mut_ptr(), squares);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::{Conv, Moments, Scratch, Shape, Sink};
    use crate::pool::Pool;
    use crate::testing::{noise, supported};

    /// Output `(t, o)` by the definition, in `f64`: the sum, and the sum of its terms' sizes.
    fn direct(s: Shape, x: &[f32], w: &[f32], bias: &[f32], (t, o): (usize, usize)) -> (f64, f64) {
        let time = x.len() / s.cin;
        let pad = (s.kernel - 1) / 2 * s.dilation;
        let (mut sum, mut size) = (f64::from(bias[o]), 0.0);
        for k in 0..s.kernel {
            let at = (t + k * s.dilation).wrapping_sub(pad);
            if at >= time {
                continue;
            }
            for i in 0..s.cin {
                let w = w[(o * s.cin + i) * s.kernel + k];
                let term = f64::from(w) * f64::from(x[at * s.cin + i]);
                sum += term;
                size += term.abs();
            }
        }
        (sum, size)
    }

    fn check(pool: &mut Pool, s: Shape, time: usize, shortcut: bool, accumulate: bool) {
        let x = noise(time * s.cin, 1);
        let w = noise(s.cin * s.cout * s.kernel, 2);
        let bias = noise(s.cout, 3);
        let add = noise(time * s.cout, 4);
        let (mut want, sizes): (Vec<f64>, Vec<f64>) = (0..time * s.cout)
            .map(|at| direct(s, &x, &w, &bias, (at / s.cout, at % s.cout)))
            .unzip();
        if shortcut {
            want.iter_mut()
                .zip(&add)
                .for_each(|(w, a)| *w += f64::from(*a));
        }
        // What is already in the output: varied, so that it moves the variance as well.
        let mut out = noise(time * s.cout, 5);
        if accumulate {
            want.iter_mut()
                .zip(&out)
                .for_each(|(w, o)| *w += f64::from(*o));
        }
        let conv = Conv::new(s, &w, &bias);
        let mut moments = Moments::default();
        let sink = Sink {
            out: &mut out,
            shortcut: shortcut.then_some(&add[..]),
            accumulate,
            moments: &mut moments,
        };
        let load = |rows: std::ops::Range<usize>, to: &mut [f32]| {
            to.copy_from_slice(&x[rows.start * s.cin..rows.end * s.cin]);
        };
        conv.run(pool, &mut Scratch::default(), time, load, sink);
        let largest = sizes.iter().copied().fold(0.0, f64::max);
        for (i, (got, want)) in out.iter().zip(&want).enumerate() {
            // Half-precision weights are off by up to 2^-12; a tile spreads the error of all its
            // steps over each of them, so the bound looks at the largest sum.
            let error = (f64::from(*got) - want).abs();
            assert!(error < largest / 1024.0, "{s:?} {time} at {i}: {error}");
        }
        for c in 0..s.cout {
            let v: Vec<f64> = (0..time).map(|t| want[t * s.cout + c]).collect();
            let mean = v.iter().sum::<f64>() / time as f64;
            let var = v.iter().map(|x| (x - mean).powi(2)).sum::<f64>() / time as f64;
            assert!((f64::from(moments.mean[c]) - mean).abs() < largest / 1024.0);
            assert!((f64::from(moments.variance[c]) - var).abs() < largest / 256.0 * (1.0 + var));
        }
    }

    #[test]
    fn convolutions_match_the_definition() {
        if !supported() {
            return;
        }
        let mut pool = Pool::new(3);
        for (kernel, tile) in [
            (3, 8),
            (3, 16),
            (3, 32),
            (7, 16),
            (7, 32),
            (11, 16),
            (11, 32),
        ] {
            for dilation in [1, 3, 5] {
                let s = Shape {
                    cin: 16,
                    cout: 24,
                    kernel,
                    dilation,
                    tile,
                };
                for time in [1, 5, 97, 400] {
                    check(&mut pool, s, time, time % 2 == 0, dilation == 3);
                }
            }
        }
    }

    #[test]
    fn the_number_of_threads_does_not_change_the_result() {
        if !supported() {
            return;
        }
        let s = Shape {
            cin: 32,
            cout: 32,
            kernel: 7,
            dilation: 5,
            tile: 32,
        };
        for threads in [1, 2, 5, 8] {
            check(&mut Pool::new(threads), s, 1003, true, false);
        }
    }
}
