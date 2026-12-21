//! Building blocks on activations stored step by step: products and short convolutions, the
//! two kinds of normalisation, and the residual block the decoder and the prosody
//! predictor are made of.

use iris_kernels::buf::{Buf, Shared};
use iris_kernels::gemm::{multiply, Base, Packed, Rows, PANEL};
use iris_kernels::math;
use iris_kernels::onnx::{Tensor, Weights};
use iris_kernels::pool::Pool;
use std::arch::x86_64::{
    _mm256_add_ps, _mm256_fmadd_ps, _mm256_loadu_ps, _mm256_mul_ps, _mm256_set1_ps,
    _mm256_storeu_ps,
};
use std::ops::Range;

pub type Result<T> = std::result::Result<T, String>;

/// Zero rows before the first and after the last step, so a convolution may read past the ends.
const PAD: usize = 4;
/// Columns of one normalisation task.
const COLUMNS: usize = 64;

/// `steps` rows of `width` floats (a multiple of [`PANEL`]).
pub struct Grid {
    pub steps: usize,
    pub width: usize,
    data: Buf,
}

impl Grid {
    pub fn new(steps: usize, channels: usize) -> Self {
        let width = channels.next_multiple_of(PANEL);
        Self {
            steps,
            width,
            data: Buf::new((steps + 2 * PAD) * width),
        }
    }

    /// A grid whose rows are exactly `width` floats, which no product writes to.
    pub fn exact(steps: usize, width: usize) -> Self {
        Self {
            steps,
            width,
            data: Buf::new((steps + 2 * PAD) * width),
        }
    }

    /// The rows from `rows` steps before the first one on, padding included.
    pub fn before(&self, rows: usize) -> &[f32] {
        &self.data[(PAD - rows) * self.width..]
    }

    pub fn row(&self, step: usize) -> &[f32] {
        &self.data[(PAD + step) * self.width..][..self.width]
    }

    pub fn row_mut(&mut self, step: usize) -> &mut [f32] {
        &mut self.data[(PAD + step) * self.width..][..self.width]
    }

    /// All steps, without the padding.
    pub fn rows(&self) -> &[f32] {
        &self.data[PAD * self.width..][..self.steps * self.width]
    }

    pub fn rows_mut(&mut self) -> &mut [f32] {
        &mut self.data[PAD * self.width..][..self.steps * self.width]
    }

    /// `self + other`, element by element.
    pub fn plus(mut self, other: &Self) -> Self {
        assert_eq!((self.steps, self.width), (other.steps, other.width));
        for (to, from) in self.rows_mut().iter_mut().zip(other.rows()) {
            *to += from;
        }
        self
    }

    /// Every row with the same `values` appended.
    pub fn beside(&self, values: &[f32]) -> Self {
        let mut out = Self::new(self.steps, self.width + values.len());
        for step in 0..self.steps {
            let (left, right) = out.row_mut(step).split_at_mut(self.width);
            left.copy_from_slice(self.row(step));
            right[..values.len()].copy_from_slice(values);
        }
        out
    }

    /// Each row of `self` repeated `counts[step]` times.
    pub fn repeat(&self, counts: &[usize]) -> Self {
        let mut out = Self::new(counts.iter().sum(), self.width);
        let from = counts
            .iter()
            .enumerate()
            .flat_map(|(step, n)| std::iter::repeat_n(step, *n));
        for (to, from) in from.enumerate() {
            out.row_mut(to).copy_from_slice(self.row(from));
        }
        out
    }
}

/// What a product applies to its result.
#[derive(Clone, Copy, PartialEq)]
pub enum After {
    Nothing,
    Gelu,
}

/// A linear layer, or a convolution of up to 9 taps with "same" padding, as one product.
pub struct Product {
    weights: Packed,
    bias: Buf,
    pad: usize,
}

impl Product {
    /// From a `[out][in][kernel]` (or `[out][in]`) weight.
    pub fn conv(w: &Tensor, bias: Option<&Tensor>) -> Self {
        let (cout, cin) = (w.dims[0], w.dims[1]);
        let kernel = w.dims.get(2).copied().unwrap_or(1);
        let width = cin.next_multiple_of(PANEL);
        assert!(kernel / 2 <= PAD);
        let weights = Packed::new(kernel * width, cout, |at, o| {
            let (k, i) = (at / width, at % width);
            if i < cin {
                w.data[(o * cin + i) * kernel + k]
            } else {
                0.0
            }
        });
        Self::packed(weights, bias, kernel / 2)
    }

    /// From an `[in][out]` weight, as `MatMul` stores it.
    pub fn matmul(w: &Tensor, bias: Option<&Tensor>) -> Self {
        let (cin, cout) = (w.dims[0], w.dims[1]);
        let width = cin.next_multiple_of(PANEL);
        let weights = Packed::new(width, cout, |i, o| {
            if i < cin {
                w.data[i * cout + o]
            } else {
                0.0
            }
        });
        Self::packed(weights, bias, 0)
    }

    fn packed(weights: Packed, bias: Option<&Tensor>, pad: usize) -> Self {
        let mut own = Buf::new(weights.width());
        if let Some(bias) = bias {
            own[..bias.data.len()].copy_from_slice(&bias.data);
        }
        Self {
            weights,
            bias: own,
            pad,
        }
    }

    /// With its weights in half precision (see [`Packed::halved`]).
    fn halved(self) -> Self {
        Self {
            weights: self.weights.halved(1.0),
            ..self
        }
    }

    /// The convolution node called `node`.
    pub fn conv_node(w: &Weights, node: &str) -> Result<Self> {
        let bias = w.of(node, 2).ok();
        Ok(Self::conv(&w.of(node, 1)?, bias.as_ref()))
    }

    /// The `MatMul` below `node` and the bias its `Add` adds.
    pub fn linear_node(w: &Weights, node: &str) -> Result<Self> {
        let bias = w.of(&format!("{node}/Add"), 0)?;
        Ok(Self::matmul(
            &w.of(&format!("{node}/MatMul"), 1)?,
            Some(&bias),
        ))
    }

    /// Output channels.
    pub fn cols(&self) -> usize {
        self.weights.cols()
    }

    pub fn run(&self, pool: &mut Pool, x: &Grid, after: After) -> Grid {
        let mut out = Grid::new(x.steps, self.weights.cols());
        let panels = self.weights.panels();
        let tasks = (pool.threads() * 2).min(panels);
        let to = Shared::new(out.rows_mut());
        let rows = Rows {
            count: x.steps,
            a: x.data[(PAD - self.pad) * x.width..].as_ptr(),
            a_stride: x.width,
            out: std::ptr::null_mut(),
            out_stride: self.weights.width(),
        };
        assert!(self.weights.inner() == (2 * self.pad + 1) * x.width);
        let rows = SharedRows(rows);
        pool.run(tasks, |task, _| {
            let part = task * panels / tasks..(task + 1) * panels / tasks;
            // SAFETY: row `t` of the product reads `2 * pad + 1` rows from `t - pad` on, all of
            // them inside the padded grid; tasks write different panels of `out`.
            unsafe {
                let rows = Rows {
                    out: to.get(),
                    ..*rows.get()
                };
                multiply(rows, &self.weights, part.clone(), Base::Bias(&self.bias));
                if after == After::Gelu {
                    gelu(rows, part.start * PANEL..part.end * PANEL);
                }
            }
        });
        out
    }
}

/// [`Rows`] holds raw pointers; this says that sharing the input half between tasks is fine.
struct SharedRows(Rows);
// SAFETY: the tasks only read through `a`, and replace `out` with their own.
unsafe impl Sync for SharedRows {}
impl SharedRows {
    fn get(&self) -> &Rows {
        &self.0
    }
}

/// `0.5 x (1 + tanh(sqrt(2 / pi) (x + 0.044715 x^3)))` on some columns of the output rows.
#[target_feature(enable = "avx2,fma")]
unsafe fn gelu(rows: Rows, columns: Range<usize>) {
    let (half, one) = (_mm256_set1_ps(0.5), _mm256_set1_ps(1.0));
    let scale = _mm256_set1_ps((2.0f32 / std::f32::consts::PI).sqrt());
    let cube = _mm256_set1_ps(0.044_715);
    for step in 0..rows.count {
        for c in columns.clone().step_by(8) {
            // SAFETY: the caller owns these columns of the output.
            unsafe {
                let at = rows.out.add(step * rows.out_stride + c);
                let x = _mm256_loadu_ps(at);
                let inner = _mm256_fmadd_ps(_mm256_mul_ps(cube, _mm256_mul_ps(x, x)), x, x);
                let t = math::tanh(_mm256_mul_ps(scale, inner));
                let y = _mm256_mul_ps(_mm256_mul_ps(half, x), _mm256_add_ps(one, t));
                _mm256_storeu_ps(at, y);
            }
        }
    }
}

/// A gain and a shift per channel.
pub struct Scale {
    pub gain: Vec<f32>,
    pub shift: Vec<f32>,
}

/// The linear layer that turns a style vector into a [`Scale`].
pub struct Style {
    weight: Tensor,
    bias: Vec<f32>,
}

impl Style {
    /// The `Gemm` node called `node`.
    pub fn node(w: &Weights, node: &str) -> Result<Self> {
        Ok(Self {
            weight: w.of(node, 1)?,
            bias: w.of(node, 2)?.data,
        })
    }

    pub fn at(&self, style: &[f32]) -> Scale {
        let channels = self.bias.len() / 2;
        let width = channels.next_multiple_of(PANEL);
        let value = |i: usize| {
            let row = &self.weight.data[i * style.len()..][..style.len()];
            let sum: f32 = row.iter().zip(style).map(|(w, s)| w * s).sum();
            sum + self.bias[i]
        };
        let mut scale = Scale {
            gain: vec![0.0; width],
            shift: vec![0.0; width],
        };
        for c in 0..channels {
            scale.gain[c] = 1.0 + value(c);
            scale.shift[c] = value(channels + c);
        }
        scale
    }
}

/// Instance normalisation over time, then the style's gain and shift, then a leaky ReLU.
pub fn instance_norm(pool: &mut Pool, x: &Grid, scale: &Scale, slope: f32) -> Grid {
    let mut out = Grid::new(x.steps, x.width);
    let to = Shared::new(out.rows_mut());
    let from = x.rows();
    pool.run(x.width.div_ceil(COLUMNS), |task, _| {
        let columns = task * COLUMNS..x.width.min((task + 1) * COLUMNS);
        for c in columns.step_by(8) {
            // SAFETY: eight columns per iteration, each written by one task only.
            unsafe { instance_columns(from, to.get(), x.width, c, scale, slope) };
        }
    });
    out
}

#[target_feature(enable = "avx2,fma")]
unsafe fn instance_columns(
    x: &[f32],
    out: *mut f32,
    width: usize,
    c: usize,
    scale: &Scale,
    slope: f32,
) {
    let steps = x.len() / width;
    let (mut sum, mut square) = ([0.0f64; 8], [0.0f64; 8]);
    for row in x.chunks_exact(width) {
        for (lane, x) in row[c..c + 8].iter().enumerate() {
            let x = f64::from(*x);
            sum[lane] += x;
            square[lane] += x * x;
        }
    }
    let (mut gain, mut shift) = ([0.0f32; 8], [0.0f32; 8]);
    for lane in 0..8 {
        let mean = sum[lane] / steps as f64;
        let variance = (square[lane] / steps as f64 - mean * mean).max(0.0);
        let g = f64::from(scale.gain[c + lane]) / (variance + 1e-5).sqrt();
        gain[lane] = g as f32;
        shift[lane] = (f64::from(scale.shift[c + lane]) - g * mean) as f32;
    }
    // SAFETY: `c + 8 <= width`, and the caller hands these columns of `out` to this task.
    unsafe {
        let (gain, shift) = (
            _mm256_loadu_ps(gain.as_ptr()),
            _mm256_loadu_ps(shift.as_ptr()),
        );
        let slope = _mm256_set1_ps(slope);
        for step in 0..steps {
            let at = step * width + c;
            let v = _mm256_fmadd_ps(_mm256_loadu_ps(x[at..].as_ptr()), gain, shift);
            _mm256_storeu_ps(out.add(at), math::leaky_relu(v, slope));
        }
    }
}

/// Normalise every step over its channels, then scale; `slope` below 1 adds a leaky ReLU.
pub fn layer_norm(x: &mut Grid, channels: usize, scale: &Scale, eps: f32, slope: f32) {
    let width = x.width;
    for row in x.rows_mut().chunks_exact_mut(width) {
        // SAFETY: AVX2 was checked when the engine was built.
        unsafe { layer_row(&mut row[..channels], scale, eps, slope) };
    }
}

#[target_feature(enable = "avx2,fma")]
fn layer_row(row: &mut [f32], scale: &Scale, eps: f32, slope: f32) {
    let n = row.len() as f32;
    let mean = row.iter().sum::<f32>() / n;
    let variance = row.iter().map(|x| (x - mean) * (x - mean)).sum::<f32>() / n;
    let inv = 1.0 / (variance + eps).sqrt();
    for ((x, gain), shift) in row.iter_mut().zip(&scale.gain).zip(&scale.shift) {
        let v = (*x - mean) * inv * gain + shift;
        *x = if v < 0.0 { v * slope } else { v };
    }
}

/// The transposed depthwise convolution (3 taps, stride 2) that doubles the steps.
struct Double {
    weight: Tensor,
    bias: Tensor,
}

impl Double {
    #[target_feature(enable = "avx2,fma")]
    fn run(&self, x: &Grid) -> Grid {
        let mut out = Grid::new(2 * x.steps, x.width);
        for step in 0..x.steps {
            let (now, next) = (x.row(step), step + 1);
            let next = if next < x.steps {
                Some(x.row(next))
            } else {
                None
            };
            for (c, b) in self.bias.data.iter().enumerate() {
                let w = &self.weight.data[c * 3..][..3];
                let after = next.map_or(0.0, |row| row[c]);
                out.row_mut(2 * step)[c] = now[c] * w[1] + b;
                out.row_mut(2 * step + 1)[c] = now[c] * w[2] + after * w[0] + b;
            }
        }
        out
    }
}

/// Two styled 3-tap convolutions with a shortcut, optionally doubling the steps.
pub struct Block {
    norm1: Style,
    norm2: Style,
    conv1: Product,
    conv2: Product,
    shortcut: Option<Product>,
    double: Option<Double>,
}

impl Block {
    /// The block whose nodes start with `name`.
    pub fn node(w: &Weights, name: &str) -> Result<Self> {
        let pool = format!("{name}/pool/ConvTranspose");
        let double = match w.of(&pool, 1) {
            Ok(weight) => Some(Double {
                weight,
                bias: w.of(&pool, 2)?,
            }),
            Err(_) => None,
        };
        Ok(Self {
            norm1: Style::node(w, &format!("{name}/norm1/fc/Gemm"))?,
            norm2: Style::node(w, &format!("{name}/norm2/fc/Gemm"))?,
            conv1: Product::conv_node(w, &format!("{name}/conv1/Conv"))?,
            conv2: Product::conv_node(w, &format!("{name}/conv2/Conv"))?,
            shortcut: Product::conv_node(w, &format!("{name}/conv1x1/Conv")).ok(),
            double,
        })
    }

    /// With its convolutions in half precision, for the decoder: a thousand channels make
    /// megabytes of weights that are read once per sentence, straight from memory.
    pub fn halved(self) -> Self {
        Self {
            conv1: self.conv1.halved(),
            conv2: self.conv2.halved(),
            shortcut: self.shortcut.map(Product::halved),
            ..self
        }
    }

    pub fn run(&self, pool: &mut Pool, x: &Grid, style: &[f32]) -> Grid {
        let mut h = instance_norm(pool, x, &self.norm1.at(style), 0.2);
        if let Some(double) = &self.double {
            // SAFETY: AVX2 was checked when the engine was built.
            h = unsafe { double.run(&h) };
        }
        let h = self.conv1.run(pool, &h, After::Nothing);
        let h = instance_norm(pool, &h, &self.norm2.at(style), 0.2);
        let mut out = self.conv2.run(pool, &h, After::Nothing);
        let made = self
            .shortcut
            .as_ref()
            .map(|s| s.run(pool, x, After::Nothing));
        let from = made.as_ref().unwrap_or(x);
        let repeat = out.steps / from.steps;
        for step in 0..out.steps {
            let from = from.row(step / repeat);
            for (out, from) in out.row_mut(step).iter_mut().zip(from) {
                *out = (*out + from) * std::f32::consts::FRAC_1_SQRT_2;
            }
        }
        out
    }
}
