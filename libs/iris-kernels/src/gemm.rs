//! Matrix products with a constant right-hand side that is packed once: `out = a * b`.
//!
//! `b` is stored in panels of [`PANEL`] columns, so the micro-kernel reads it front to back.
//! `a` is used where it lies: its rows are activations of consecutive time steps, and a
//! convolution is a product whose rows overlap (row `t` starts at step `t - pad` and is
//! `kernel` steps long), which needs no copy at all.

use crate::buf::Buf;
use std::arch::x86_64::{
    __m256, _mm256_add_ps, _mm256_broadcast_ss, _mm256_cvtph_ps, _mm256_cvtps_ph, _mm256_fmadd_ps,
    _mm256_load_ps, _mm256_loadu_ps, _mm256_setzero_ps, _mm256_storeu_ps, _mm_load_si128,
    _mm_store_si128, _MM_FROUND_TO_NEAREST_INT,
};
use std::ops::Range;

/// Columns in one panel: two AVX registers.
pub const PANEL: usize = 16;
/// Rows the micro-kernel takes at once: 6 x 2 accumulators, 2 weights and 1 activation fill
/// 15 of the 16 registers and keep both FMA units busy.
const ROWS: usize = 6;
/// Inner steps per block, so one panel slice (`KC * 16` floats) stays in the L1 cache.
const KC: usize = 320;

/// A packed right-hand side: `inner` rows by `cols` columns.
pub struct Packed {
    inner: usize,
    cols: usize,
    /// The elements are half-precision numbers, two in each `f32` of `data`.
    half: bool,
    data: Buf,
}

impl Packed {
    /// Pack the matrix whose element is `at(row, col)`; missing columns of the last panel are 0.
    pub fn new(inner: usize, cols: usize, at: impl Fn(usize, usize) -> f32) -> Self {
        let panels = cols.div_ceil(PANEL);
        let mut data = Buf::new(panels * inner * PANEL);
        for col in 0..cols {
            let (panel, lane) = (col / PANEL, col % PANEL);
            let base = panel * inner * PANEL + lane;
            for row in 0..inner {
                data[base + row * PANEL] = at(row, col);
            }
        }
        Self {
            inner,
            cols,
            half: false,
            data,
        }
    }

    /// `sum(c[k] * parts[k])` of equally shaped matrices.
    pub fn combine(parts: &[Self], c: &[f32]) -> Self {
        let first = &parts[0];
        let mut data = Buf::new(first.data.len());
        for (part, c) in parts.iter().zip(c) {
            assert_eq!((part.inner, part.cols), (first.inner, first.cols));
            for (to, from) in data.iter_mut().zip(part.data.iter()) {
                *to += c * from;
            }
        }
        Self { data, ..*first }
    }

    /// The largest magnitude of any element.
    pub fn largest(&self) -> f32 {
        assert!(!self.half);
        self.data.iter().fold(0.0, |most, x| most.max(x.abs()))
    }

    /// The same matrix times `scale` in half precision: half the memory traffic, for a relative
    /// error of 2^-12. The kernel converts while loading, on execution ports the
    /// multiplications do not use.
    pub fn halved(&self, scale: f32) -> Self {
        assert!(!self.half && crate::supported());
        let mut data = Buf::new(self.data.len() / 2);
        let from: Vec<f32> = self.data.iter().map(|x| x * scale).collect();
        // SAFETY: the CPU was checked, and `data` has room for half the length of `from`,
        // which is a whole number of panels.
        unsafe { narrow(&from, &mut data) };
        Self {
            half: true,
            data,
            ..*self
        }
    }

    pub fn inner(&self) -> usize {
        self.inner
    }

    pub fn cols(&self) -> usize {
        self.cols
    }

    /// Columns rounded up to whole panels: what a row of the output needs room for.
    pub fn width(&self) -> usize {
        self.panels() * PANEL
    }

    pub fn panels(&self) -> usize {
        self.cols.div_ceil(PANEL)
    }

    pub fn bytes(&self) -> usize {
        self.data.len() * size_of::<f32>()
    }

    /// The start of a panel, in units of whatever the elements are.
    fn panel(&self, index: usize) -> *const f32 {
        let at = index * self.inner * PANEL;
        self.data[if self.half { at / 2 } else { at }..].as_ptr()
    }
}

#[target_feature(enable = "avx2,fma,f16c")]
unsafe fn narrow(from: &[f32], to: &mut [f32]) {
    for (from, to) in from
        .as_chunks::<8>()
        .0
        .iter()
        .zip(to.as_chunks_mut::<4>().0.iter_mut())
    {
        // SAFETY: eight floats become eight half-precision numbers, the size of four floats;
        // `to` is part of a `Buf`, aligned to 64 bytes.
        unsafe {
            let half = _mm256_cvtps_ph::<_MM_FROUND_TO_NEAREST_INT>(_mm256_loadu_ps(from.as_ptr()));
            _mm_store_si128(to.as_mut_ptr().cast(), half);
        }
    }
}

/// The left-hand side and the output of a product.
#[derive(Clone, Copy)]
pub struct Rows {
    pub count: usize,
    pub a: *const f32,
    pub a_stride: usize,
    pub out: *mut f32,
    pub out_stride: usize,
}

/// What the product is added to.
#[derive(Clone, Copy)]
pub enum Base<'a> {
    /// Nothing: the output is overwritten.
    Zero,
    /// A bias with one value per column, [`Packed::width`] long.
    Bias(&'a [f32]),
}

/// `rows.out = rows.a * b + base` for the columns of `panels`.
///
/// # Safety
/// Needs AVX2, FMA and F16C. Every row of `a` must be readable for `b.inner()` elements, every row of
/// `out` writable for the columns of `panels` (whole panels, so [`Packed::width`] in total), and
/// nothing else may touch those columns meanwhile.
#[target_feature(enable = "avx2,fma,f16c")]
pub unsafe fn multiply(rows: Rows, b: &Packed, panels: Range<usize>, base: Base) {
    let mut from = 0;
    loop {
        let steps = KC.min(b.inner - from);
        for panel in panels.clone() {
            let start = match (from, base) {
                (0, Base::Zero) => Start::Zero,
                (0, Base::Bias(bias)) => Start::At(bias[panel * PANEL..][..PANEL].as_ptr()),
                _ => Start::Out,
            };
            // SAFETY: the panel holds `inner * PANEL` elements and `from + steps <= inner`; the
            // caller vouches for the rows.
            unsafe {
                let rows = Rows {
                    a: rows.a.add(from),
                    out: rows.out.add(panel * PANEL),
                    ..rows
                };
                if b.half {
                    let weights = b.panel(panel).add(from * PANEL / 2);
                    strips::<true>(steps, rows, weights, start);
                } else {
                    let weights = b.panel(panel).add(from * PANEL);
                    strips::<false>(steps, rows, weights, start);
                }
            }
        }
        from += steps;
        if from >= b.inner {
            break;
        }
    }
}

/// What a micro-kernel adds its sums to.
#[derive(Clone, Copy)]
enum Start {
    Zero,
    At(*const f32),
    Out,
}

/// One panel slice against every row, six rows at a time.
#[inline]
#[target_feature(enable = "avx2,fma,f16c")]
unsafe fn strips<const HALF: bool>(steps: usize, rows: Rows, weights: *const f32, start: Start) {
    let mut row = 0;
    while row < rows.count {
        // SAFETY: `row` is below the row count the caller vouches for.
        unsafe {
            let a = rows.a.add(row * rows.a_stride);
            let out = rows.out.add(row * rows.out_stride);
            let at = (a, rows.a_stride, out, rows.out_stride);
            match rows.count - row {
                1 => kernel::<1, HALF>(steps, at, weights, start),
                2 => kernel::<2, HALF>(steps, at, weights, start),
                3 => kernel::<3, HALF>(steps, at, weights, start),
                4 => kernel::<4, HALF>(steps, at, weights, start),
                5 => kernel::<5, HALF>(steps, at, weights, start),
                _ => kernel::<ROWS, HALF>(steps, at, weights, start),
            }
        }
        row += ROWS;
    }
}

/// `R` rows by one panel.
#[inline]
#[target_feature(enable = "avx2,fma,f16c")]
unsafe fn kernel<const R: usize, const HALF: bool>(
    steps: usize,
    (a, a_stride, out, out_stride): (*const f32, usize, *mut f32, usize),
    weights: *const f32,
    start: Start,
) {
    let mut sums: [[__m256; 2]; R] = [[_mm256_setzero_ps(); 2]; R];
    for step in 0..steps {
        // SAFETY: `strips` passes a panel slice of `steps * PANEL` elements, aligned to their
        // register as the whole `Buf` is, and rows of at least `steps` elements.
        unsafe {
            let (w0, w1) = if HALF {
                let at = weights.add(step * PANEL / 2);
                (
                    _mm256_cvtph_ps(_mm_load_si128(at.cast())),
                    _mm256_cvtph_ps(_mm_load_si128(at.add(4).cast())),
                )
            } else {
                let at = weights.add(step * PANEL);
                (_mm256_load_ps(at), _mm256_load_ps(at.add(8)))
            };
            for (row, sum) in sums.iter_mut().enumerate() {
                let x = _mm256_broadcast_ss(&*a.add(row * a_stride + step));
                sum[0] = _mm256_fmadd_ps(x, w0, sum[0]);
                sum[1] = _mm256_fmadd_ps(x, w1, sum[1]);
            }
        }
    }
    for (row, sum) in sums.iter().enumerate() {
        // SAFETY: the output row has room for one panel; a bias pointer has PANEL elements.
        unsafe {
            let to = out.add(row * out_stride);
            let from = match start {
                Start::Zero => {
                    _mm256_storeu_ps(to, sum[0]);
                    _mm256_storeu_ps(to.add(8), sum[1]);
                    continue;
                }
                Start::At(bias) => bias,
                Start::Out => to.cast_const(),
            };
            let (b0, b1) = (_mm256_loadu_ps(from), _mm256_loadu_ps(from.add(8)));
            _mm256_storeu_ps(to, _mm256_add_ps(sum[0], b0));
            _mm256_storeu_ps(to.add(8), _mm256_add_ps(sum[1], b1));
        }
    }
}

/// `out += x * b` for one row `x`, four panels at a time: the recurrent step of an LSTM, where
/// a single panel would wait for its own additions.
///
/// # Safety
/// Needs AVX2 and FMA; `x` has `b.inner()` elements and `out` has [`Packed::width`].
#[target_feature(enable = "avx2,fma")]
pub unsafe fn add_row_product(x: &[f32], b: &Packed, out: &mut [f32]) {
    assert!(x.len() >= b.inner && out.len() >= b.width());
    assert!(b.panels().is_multiple_of(4) && !b.half);
    for four in 0..b.panels() / 4 {
        let mut sums = [[_mm256_setzero_ps(); 2]; 4];
        let first = b.panel(four * 4);
        for (step, x) in x[..b.inner].iter().enumerate() {
            let x = _mm256_broadcast_ss(x);
            for (panel, sum) in sums.iter_mut().enumerate() {
                // SAFETY: panel `four * 4 + panel` exists and holds `inner * PANEL` floats.
                unsafe {
                    let w = first.add((panel * b.inner + step) * PANEL);
                    sum[0] = _mm256_fmadd_ps(x, _mm256_load_ps(w), sum[0]);
                    sum[1] = _mm256_fmadd_ps(x, _mm256_load_ps(w.add(8)), sum[1]);
                }
            }
        }
        let out = &mut out[four * 4 * PANEL..][..4 * PANEL];
        for (sum, out) in sums
            .iter()
            .flatten()
            .zip(out.as_chunks_mut::<8>().0.iter_mut())
        {
            // SAFETY: each chunk has exactly eight elements.
            unsafe {
                let old = _mm256_loadu_ps(out.as_ptr());
                _mm256_storeu_ps(out.as_mut_ptr(), _mm256_add_ps(old, *sum));
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::{add_row_product, multiply, Base, Packed, Rows, KC};
    use crate::buf::Buf;
    use crate::testing::{noise, supported};

    fn check(rows: usize, inner: usize, cols: usize, a_stride: usize, bias: bool) {
        check_as(rows, inner, cols, a_stride, bias, false);
        check_as(rows, inner, cols, a_stride, bias, true);
    }

    fn check_as(rows: usize, inner: usize, cols: usize, a_stride: usize, bias: bool, half: bool) {
        let a = noise(a_stride * (rows - 1) + inner, 1);
        let w = noise(inner * cols, 2);
        let b = Packed::new(inner, cols, |i, o| w[i * cols + o]);
        let b = if half { b.halved(1.0) } else { b };
        // Rounding to eleven bits: at most 2^-12 per product, both factors below 1.
        let slack = if half { inner as f64 / 4096.0 } else { 0.0 };
        let mut add = Buf::new(b.width());
        add[..cols].copy_from_slice(&noise(cols, 3));
        let mut out = vec![7.0f32; rows * b.width()];
        let at = Rows {
            count: rows,
            a: a.as_ptr(),
            a_stride,
            out: out.as_mut_ptr(),
            out_stride: b.width(),
        };
        let base = if bias { Base::Bias(&add) } else { Base::Zero };
        // Two calls, as two tasks would split the panels.
        let half = b.panels() / 2;
        // SAFETY: `a` and `out` have the sizes `multiply` asks for, and AVX2 was checked.
        unsafe {
            multiply(at, &b, 0..half, base);
            multiply(at, &b, half..b.panels(), base);
        }
        for r in 0..rows {
            for o in 0..cols {
                let mut want = if bias { f64::from(add[o]) } else { 0.0 };
                for i in 0..inner {
                    want += f64::from(a[r * a_stride + i]) * f64::from(w[i * cols + o]);
                }
                let got = f64::from(out[r * b.width() + o]);
                assert!(
                    (got - want).abs() < 2e-3 + slack,
                    "{r},{o}: {got} != {want}"
                );
            }
        }
    }

    #[test]
    fn products_match_the_plain_sum() {
        if !supported() {
            return;
        }
        for rows in 1..=13 {
            check(rows, 9, 24, 9, rows % 2 == 0);
        }
        check(7, KC, 40, KC + 3, true);
        check(8, KC + 1, 17, KC + 1, true);
        check(5, 2 * KC + 5, 33, 2 * KC + 5, false);
        // Overlapping rows: a convolution over the time axis.
        check(20, 36, 32, 12, true);
    }

    #[test]
    fn row_product_adds_to_the_output() {
        if !supported() {
            return;
        }
        let (x, w) = (noise(37, 4), noise(37 * 128, 5));
        let b = Packed::new(37, 128, |i, o| w[i * 128 + o]);
        let mut out = vec![1.0f32; 128];
        // SAFETY: the slices have the asserted lengths, and AVX2 was checked.
        unsafe { add_row_product(&x, &b, &mut out) };
        for (o, got) in out.iter().enumerate() {
            let want: f32 = 1.0 + (0..37).map(|i| x[i] * w[i * 128 + o]).sum::<f32>();
            assert!((got - want).abs() < 1e-4);
        }
    }
}
