//! The vocoder: two upsampling stages of residual blocks with long, dilated convolutions, by
//! far the largest part of the model's work.
//!
//! Each block alternates a style-dependent normalisation, a snake activation and a
//! convolution. All three run in one pass here: the convolution's tasks normalise and activate
//! the steps they are about to transform, and gather the mean and the variance the next
//! normalisation needs while they write their result.

use crate::parts::{Grid, Result, Style};
use crate::source::{Synthesis, SPECTRUM};
use iris_kernels::buf::{Buf, Shared};
use iris_kernels::gemm::{multiply, Base, Packed, Rows, PANEL};
use iris_kernels::math;
use iris_kernels::onnx::{Tensor, Weights};
use iris_kernels::pool::Pool;
use iris_kernels::spectral::{Conv, Moments, Scratch, Shape, Sink};
use std::arch::x86_64::{
    _mm256_fmadd_ps, _mm256_loadu_ps, _mm256_mul_ps, _mm256_set1_ps, _mm256_storeu_ps,
};
use std::ops::Range;

const EPS: f32 = 1e-5;
const DILATIONS: [usize; 3] = [1, 3, 5];
/// Residual blocks per stage; their outputs are averaged.
const BLOCKS: usize = 3;
/// Working memory is kept for sentences up to this many values in the last stage: 12 seconds.
const KEPT: usize = 12 * 4800 * 128;

/// FFT length for a convolution of `channels` and `kernel`, by measurement: longer tiles need
/// fewer products per step but more weights and larger spectra.
fn tile(channels: usize, kernel: usize) -> usize {
    match kernel {
        ..=3 => 8,
        4..=7 if channels <= 128 => 16,
        _ => 32,
    }
}

/// Normalise, style, activate, convolve.
struct Layer {
    norm: Style,
    /// Frequency of the snake over pi, and its inverse, per channel.
    turns: Vec<f32>,
    inverse: Vec<f32>,
    conv: Conv,
}

/// The per-channel constants of a layer for one utterance.
struct Entry<'a> {
    gain: Vec<f32>,
    shift: Vec<f32>,
    layer: &'a Layer,
}

impl Entry<'_> {
    /// The activated input: `z = gain x + shift`, then `z + sin(a z)^2 / a`.
    #[target_feature(enable = "avx2,fma")]
    fn load(&self, from: &[f32], to: &mut [f32]) {
        let width = self.gain.len();
        assert!(from.len() == to.len() && width.is_multiple_of(8));
        assert!(self.layer.turns.len() == width && self.layer.inverse.len() == width);
        for (from, to) in from.chunks_exact(width).zip(to.chunks_exact_mut(width)) {
            for c in (0..width).step_by(8) {
                // SAFETY: `c + 8 <= width`, the length of every slice here.
                unsafe {
                    let get = |x: &[f32]| _mm256_loadu_ps(x.as_ptr().add(c));
                    let z = _mm256_fmadd_ps(get(from), get(&self.gain), get(&self.shift));
                    let y = math::snake(z, get(&self.layer.turns), get(&self.layer.inverse));
                    _mm256_storeu_ps(to.as_mut_ptr().add(c), y);
                }
            }
        }
    }
}

impl Layer {
    /// Layer `half` (1 or 2) of pair `pair` in the block called `name`.
    fn node(w: &Weights, name: &str, half: usize, pair: usize) -> Result<Self> {
        let node = format!("/decoder/generator/{name}/convs{half}.{pair}/Conv");
        let weight = w.of(&node, 1)?;
        let alpha = w.named(&format!(
            "kmodel.decoder.generator.{name}.alpha{half}.{pair}"
        ))?;
        let (channels, kernel) = (weight.dims[0], weight.dims[2]);
        let shape = Shape {
            cin: channels,
            cout: channels,
            kernel,
            dilation: if half == 1 { DILATIONS[pair] } else { 1 },
            tile: tile(channels, kernel),
        };
        let norm = format!("/decoder/generator/{name}/adain{half}.{pair}/fc/Gemm");
        Ok(Self {
            norm: Style::node(w, &norm)?,
            turns: alpha
                .data
                .iter()
                .map(|a| a * std::f32::consts::FRAC_1_PI)
                .collect(),
            inverse: alpha.data.iter().map(|a| 1.0 / a).collect(),
            conv: Conv::new(shape, &weight.data, &w.of(&node, 2)?.data),
        })
    }

    /// The constants for a style and the moments of the input.
    fn entry(&self, style: &[f32], of: &Moments) -> Entry<'_> {
        let mut scale = self.norm.at(style);
        for (c, (gain, shift)) in scale.gain.iter_mut().zip(&mut scale.shift).enumerate() {
            *gain /= (of.variance[c] + EPS).sqrt();
            *shift -= *gain * of.mean[c];
        }
        Entry {
            gain: scale.gain,
            shift: scale.shift,
            layer: self,
        }
    }
}

struct ResBlock {
    pairs: Vec<[Layer; 2]>,
}

/// Memory reused between blocks and utterances.
#[derive(Default)]
pub struct Work {
    scratch: Scratch,
    /// The stage's input, the running sum of a block, and the step between its two
    /// convolutions.
    input: Buf,
    running: Buf,
    between: Buf,
    /// The input of the noise block, which runs first; then the sum of the other blocks.
    total: Buf,
}

impl ResBlock {
    fn node(w: &Weights, name: &str) -> Result<Self> {
        Ok(Self {
            pairs: (0..DILATIONS.len())
                .map(|pair| {
                    Ok([
                        Layer::node(w, name, 1, pair)?,
                        Layer::node(w, name, 2, pair)?,
                    ])
                })
                .collect::<Result<_>>()?,
        })
    }

    /// Add this block of `x` to `sink.out`, or write it there.
    fn run(
        &self,
        pool: &mut Pool,
        style: &[f32],
        x: (&[f32], &Moments),
        room: (&mut Scratch, &mut Buf, &mut Buf),
        sink: Sink,
    ) {
        let (scratch, running, between) = room;
        let width = self.pairs[0][0].conv.shape().cin;
        let len = x.0.len();
        let time = len / width;
        let (mut inner, mut outer) = (Moments::default(), Moments::default());
        for (pair, [first, second]) in self.pairs.iter().enumerate() {
            let (from, of) = if pair == 0 {
                x
            } else {
                (&running[..len], &outer)
            };
            let entry = first.entry(style, of);
            let to = Sink {
                out: &mut between[..len],
                shortcut: None,
                accumulate: false,
                moments: &mut inner,
            };
            entry.convolve(pool, scratch, from, time, to);
            let entry = second.entry(style, &inner);
            let last = pair + 1 == self.pairs.len();
            let to = if last {
                Sink {
                    out: &mut *sink.out,
                    shortcut: Some(&running[..len]),
                    accumulate: sink.accumulate,
                    moments: &mut *sink.moments,
                }
            } else {
                Sink {
                    out: &mut running[..len],
                    shortcut: (pair == 0).then_some(x.0),
                    accumulate: pair > 0,
                    moments: &mut outer,
                }
            };
            entry.convolve(pool, scratch, &between[..len], time, to);
        }
    }
}

impl Entry<'_> {
    fn convolve(
        &self,
        pool: &mut Pool,
        scratch: &mut Scratch,
        from: &[f32],
        time: usize,
        to: Sink,
    ) {
        let width = self.gain.len();
        let load = |rows: Range<usize>, to: &mut [f32]| {
            // SAFETY: AVX2 was checked when the engine was built.
            unsafe { self.load(&from[rows.start * width..rows.end * width], to) };
        };
        self.layer.conv.run(pool, scratch, time, load, to);
    }
}

/// A transposed convolution whose kernel is twice its stride: every output step is a product
/// of two neighbouring input steps.
struct Upsample {
    /// One matrix per output step of a stride.
    phases: Vec<Packed>,
    bias: Buf,
    pad: usize,
    width: usize,
}

impl Upsample {
    fn node(w: &Weights, node: &str) -> Result<Self> {
        Ok(Self::new(&w.of(node, 1)?, &w.of(node, 2)?.data))
    }

    /// `weight` is `[in][out][kernel]`.
    fn new(weight: &Tensor, bias: &[f32]) -> Self {
        let (cin, cout, kernel) = (weight.dims[0], weight.dims[1], weight.dims[2]);
        let stride = kernel / 2;
        let phases = (0..stride)
            .map(|phase| {
                Packed::new(2 * cin, cout, |at, o| {
                    // The earlier step meets the later half of the kernel.
                    let (i, tap) = (at % cin, if at < cin { phase + stride } else { phase });
                    weight.data[(i * cout + o) * kernel + tap]
                })
            })
            .collect();
        Self {
            phases,
            bias: Buf::from(bias),
            pad: stride / 2,
            width: cout,
        }
    }

    /// `x.steps * stride` steps into `out`.
    fn run(&self, pool: &mut Pool, x: &Grid, out: &mut [f32]) {
        let stride = self.phases.len();
        assert!(
            out.len() >= x.steps * stride * self.width && x.width == self.phases[0].inner() / 2
        );
        let to = Shared::new(out);
        // Each phase is split in as many pieces of its panels as keeps all threads busy.
        let split = (2 * pool.threads()).div_ceil(stride).min(4);
        pool.run(stride * split, |task, _| {
            let (phase, piece) = (task / split, task % split);
            let weights = &self.phases[phase];
            let panels = weights.panels();
            let part = piece * panels / split..(piece + 1) * panels / split;
            // Output step `q * stride + phase - pad` reads the input steps `q - 1` and `q`.
            let first = usize::from(phase < self.pad);
            let at = first * stride + phase - self.pad;
            // SAFETY: the rows start at input step `first - 1`, at least -1, and end at most
            // one step past the last, inside the padded grid; each task writes its own panels
            // of its own output steps.
            unsafe {
                let rows = Rows {
                    count: x.steps,
                    a: x.before(1)[first * x.width..].as_ptr(),
                    a_stride: x.width,
                    out: to.get().add(at * self.width),
                    out_stride: stride * self.width,
                };
                multiply(rows, weights, part, Base::Bias(&self.bias));
            }
        });
    }
}

/// A plain convolution of the excitation spectrum, `stride` spectrum rows a step.
struct Inlet {
    weights: Packed,
    bias: Buf,
    stride: usize,
    pad: usize,
}

impl Inlet {
    fn node(w: &Weights, node: &str, stride: usize) -> Result<Self> {
        Ok(Self::new(&w.of(node, 1)?, &w.of(node, 2)?.data, stride))
    }

    /// `weight` is `[out][in][kernel]`.
    fn new(weight: &Tensor, bias: &[f32], stride: usize) -> Self {
        let (cout, cin, kernel) = (weight.dims[0], weight.dims[1], weight.dims[2]);
        let weights = Packed::new(kernel * SPECTRUM, cout, |at, o| {
            let (k, i) = (at / SPECTRUM, at % SPECTRUM);
            if i < cin {
                weight.data[(o * cin + i) * kernel + k]
            } else {
                0.0
            }
        });
        Self {
            weights,
            bias: Buf::from(bias),
            stride,
            pad: (kernel - stride) / 2,
        }
    }

    /// Writes `steps` rows and returns their moments.
    fn run(&self, pool: &mut Pool, x: &Grid, steps: usize, out: &mut [f32]) -> Moments {
        let width = self.weights.width();
        let panels = self.weights.panels();
        let mut moments = Moments {
            mean: vec![0.0; width],
            variance: vec![0.0; width],
        };
        assert!(out.len() >= steps * width);
        let to = Shared::new(out);
        let (mean, variance) = (
            Shared::new(&mut moments.mean),
            Shared::new(&mut moments.variance),
        );
        pool.run(panels, |panel, _| {
            let rows = Rows {
                count: steps,
                a: x.before(self.pad).as_ptr(),
                a_stride: self.stride * SPECTRUM,
                out: to.get(),
                out_stride: width,
            };
            let base = Base::Bias(&self.bias);
            // SAFETY: the last row ends within the padding after the grid; each task writes
            // one panel of the output and of the moments.
            unsafe {
                multiply(rows, &self.weights, panel..panel + 1, base);
                for c in panel * PANEL..(panel + 1) * PANEL {
                    let (mut sum, mut square) = (0.0f64, 0.0f64);
                    for step in 0..steps {
                        let v = f64::from(*to.get().add(step * width + c));
                        sum += v;
                        square += v * v;
                    }
                    let average = sum / steps as f64;
                    *mean.get().add(c) = average as f32;
                    let spread = square / steps as f64 - average * average;
                    *variance.get().add(c) = spread.max(0.0) as f32;
                }
            }
        });
        moments
    }
}

struct Stage {
    up: Upsample,
    inlet: Inlet,
    noise: ResBlock,
    blocks: Vec<ResBlock>,
    /// Steps the last stage repeats, mirrored, before the first one.
    lead: usize,
}

impl Stage {
    fn node(w: &Weights, index: usize, stride: usize, lead: usize) -> Result<Self> {
        let g = "/decoder/generator";
        Ok(Self {
            up: Upsample::node(w, &format!("{g}/ups.{index}/ConvTranspose"))?,
            inlet: Inlet::node(w, &format!("{g}/noise_convs.{index}/Conv"), stride)?,
            noise: ResBlock::node(w, &format!("noise_res.{index}"))?,
            blocks: (0..BLOCKS)
                .map(|i| ResBlock::node(w, &format!("resblocks.{}", index * BLOCKS + i)))
                .collect::<Result<_>>()?,
            lead,
        })
    }

    /// Leaves the sum of the blocks in `work.total` and returns the number of steps.
    fn run(
        &self,
        pool: &mut Pool,
        x: &Grid,
        spectrum: &Grid,
        style: &[f32],
        work: &mut Work,
    ) -> usize {
        let width = self.up.width;
        let steps = x.steps * self.up.phases.len() + self.lead;
        let len = steps * width;
        for buf in [
            &mut work.input,
            &mut work.running,
            &mut work.between,
            &mut work.total,
        ] {
            buf.grow(len);
        }
        self.up.run(pool, x, &mut work.input[self.lead * width..]);
        if self.lead > 0 {
            work.input.copy_within(2 * width..3 * width, 0);
        }
        let of = self.inlet.run(pool, spectrum, steps, &mut work.total);
        let mut moments = Moments::default();
        let sink = Sink {
            out: &mut work.input[..len],
            shortcut: None,
            accumulate: true,
            moments: &mut moments,
        };
        let room = (&mut work.scratch, &mut work.running, &mut work.between);
        self.noise
            .run(pool, style, (&work.total[..len], &of), room, sink);
        let mut unused = Moments::default();
        for (index, block) in self.blocks.iter().enumerate() {
            let sink = Sink {
                out: &mut work.total[..len],
                shortcut: None,
                accumulate: index > 0,
                moments: &mut unused,
            };
            let room = (&mut work.scratch, &mut work.running, &mut work.between);
            block.run(pool, style, (&work.input[..len], &moments), room, sink);
        }
        steps
    }
}

pub struct Vocoder {
    stages: Vec<Stage>,
    last: Conv,
    synthesis: Synthesis,
}

/// `leaky_relu(scale x)`.
#[target_feature(enable = "avx2,fma")]
fn soften(from: &[f32], to: &mut [f32], scale: f32, slope: f32) {
    let (scale, slope) = (_mm256_set1_ps(scale), _mm256_set1_ps(slope));
    for (from, to) in from
        .as_chunks::<8>()
        .0
        .iter()
        .zip(to.as_chunks_mut::<8>().0.iter_mut())
    {
        // SAFETY: both chunks have eight elements.
        unsafe {
            let v = _mm256_mul_ps(_mm256_loadu_ps(from.as_ptr()), scale);
            _mm256_storeu_ps(to.as_mut_ptr(), math::leaky_relu(v, slope));
        }
    }
}

impl Vocoder {
    pub fn load(w: &Weights) -> Result<Self> {
        let node = "/decoder/generator/conv_post/Conv";
        let weight = w.of(node, 1)?;
        let (cout, cin, kernel) = (weight.dims[0], weight.dims[1], weight.dims[2]);
        // The 22 outputs are padded to the spectrum's 24 with zero weights.
        let mut wide = vec![0.0; SPECTRUM * cin * kernel];
        wide[..cout * cin * kernel].copy_from_slice(&weight.data);
        let mut bias = w.of(node, 2)?.data;
        bias.resize(SPECTRUM, 0.0);
        let shape = Shape {
            cin,
            cout: SPECTRUM,
            kernel,
            dilation: 1,
            tile: 32,
        };
        Ok(Self {
            stages: vec![Stage::node(w, 0, 6, 0)?, Stage::node(w, 1, 1, 1)?],
            last: Conv::new(shape, &wide, &bias),
            synthesis: Synthesis::load(w)?,
        })
    }

    pub fn run(
        &self,
        pool: &mut Pool,
        x: &Grid,
        spectrum: &Grid,
        style: &[f32],
        work: &mut Work,
    ) -> Vec<f32> {
        let mut input = Grid::new(x.steps, x.width);
        // SAFETY (both calls of `soften`): AVX2 was checked when the engine was built.
        unsafe { soften(x.rows(), input.rows_mut(), 1.0, 0.1) };
        let scale = 1.0 / BLOCKS as f32;
        let mut steps = 0;
        for (index, stage) in self.stages.iter().enumerate() {
            steps = stage.run(pool, &input, spectrum, style, work);
            if index + 1 < self.stages.len() {
                let width = stage.up.width;
                input = Grid::new(steps, width);
                // SAFETY: as above.
                unsafe { soften(&work.total[..steps * width], input.rows_mut(), scale, 0.1) };
            }
        }
        let width = self.last.shape().cin;
        let mut out = Grid::exact(steps, SPECTRUM);
        let total = &work.total;
        let load = |rows: Range<usize>, to: &mut [f32]| {
            // SAFETY: as above.
            unsafe {
                soften(
                    &total[rows.start * width..rows.end * width],
                    to,
                    scale,
                    0.01,
                )
            };
        };
        let sink = Sink {
            out: out.rows_mut(),
            shortcut: None,
            accumulate: false,
            moments: &mut Moments::default(),
        };
        self.last.run(pool, &mut work.scratch, steps, load, sink);
        for buf in [
            &mut work.input,
            &mut work.running,
            &mut work.between,
            &mut work.total,
        ] {
            buf.release_beyond(KEPT);
        }
        self.synthesis.run(pool, &mut out)
    }
}

#[cfg(test)]
mod tests {
    use super::{Inlet, Upsample, SPECTRUM};
    use crate::parts::Grid;
    use iris_kernels::onnx::Tensor;
    use iris_kernels::pool::Pool;

    fn wave(len: usize, rate: f32) -> Vec<f32> {
        (0..len).map(|i| (i as f32 * rate + 0.3).sin()).collect()
    }

    fn grid(steps: usize, width: usize) -> Grid {
        let mut x = Grid::exact(steps, width);
        x.rows_mut().copy_from_slice(&wave(steps * width, 0.7));
        x
    }

    #[test]
    fn upsampling_matches_a_transposed_convolution() {
        if !iris_kernels::supported() {
            return;
        }
        let (cin, cout) = (32, 16);
        for (stride, steps) in [(10, 7), (6, 1), (6, 23)] {
            let kernel = 2 * stride;
            let weight = Tensor {
                dims: vec![cin, cout, kernel],
                data: wave(cin * cout * kernel, 0.31),
            };
            let bias = wave(cout, 1.1);
            let x = grid(steps, cin);
            let mut out = vec![9.0; steps * stride * cout];
            Upsample::new(&weight, &bias).run(&mut Pool::new(3), &x, &mut out);
            for (at, got) in out.iter().enumerate() {
                let (n, o) = (at / cout, at % cout);
                let mut want = bias[o];
                for t in 0..steps {
                    // Input step t reaches the output steps from t * stride - pad on.
                    let tap = (n + stride / 2).wrapping_sub(t * stride);
                    if tap < kernel {
                        let row = x.row(t).iter().enumerate();
                        want += row
                            .map(|(i, x)| x * weight.data[(i * cout + o) * kernel + tap])
                            .sum::<f32>();
                    }
                }
                assert!((got - want).abs() < 1e-3, "stride {stride} at {n},{o}");
            }
        }
    }

    /// Output `(n, o)` of a strided convolution by its definition.
    fn strided(x: &Grid, weight: &Tensor, stride: usize, (n, o): (usize, usize)) -> f32 {
        let (cin, kernel) = (weight.dims[1], weight.dims[2]);
        let first = (n * stride).wrapping_sub((kernel - stride) / 2);
        let steps = (0..kernel).map(|k| (k, first.wrapping_add(k)));
        let inside = steps.filter(|(_, t)| *t < x.steps);
        let row = |(k, t): (usize, usize)| -> f32 {
            let taps = (0..cin).map(|i| weight.data[(o * cin + i) * kernel + k]);
            x.row(t).iter().zip(taps).map(|(x, w)| x * w).sum()
        };
        inside.map(row).sum()
    }

    #[test]
    fn the_inlet_matches_a_strided_convolution_and_its_moments() {
        if !iris_kernels::supported() {
            return;
        }
        let (cin, cout) = (22, 32);
        for (kernel, stride, steps, len) in [(12, 6, 20, 121), (1, 1, 121, 121)] {
            let weight = Tensor {
                dims: vec![cout, cin, kernel],
                data: wave(cin * cout * kernel, 0.17),
            };
            let bias = wave(cout, 0.9);
            let x = grid(len, SPECTRUM);
            let inlet = Inlet::new(&weight, &bias, stride);
            let mut out = vec![9.0; steps * cout];
            let moments = inlet.run(&mut Pool::new(3), &x, steps, &mut out);
            for (at, got) in out.iter().enumerate() {
                let (n, o) = (at / cout, at % cout);
                let want = bias[o] + strided(&x, &weight, stride, (n, o));
                assert!((got - want).abs() < 1e-3, "kernel {kernel} at {n},{o}");
            }
            for (o, (mean, variance)) in moments.mean.iter().zip(&moments.variance).enumerate() {
                let column = || out.iter().skip(o).step_by(cout);
                let want = column().sum::<f32>() / steps as f32;
                assert!((mean - want).abs() < 1e-3);
                let spread = column().map(|x| (x - want).powi(2)).sum::<f32>() / steps as f32;
                assert!((variance - spread).abs() < 1e-2 * (1.0 + spread));
            }
        }
    }
}
