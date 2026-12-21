//! Straight-line real FFTs of 8, 16 and 32 samples on eight independent signals at once.
//!
//! One AVX register holds the same sample of eight channels, so the transform itself needs no
//! shuffles. The recursion is the textbook decimation in time for real input: with `e` and `o`
//! the spectra of the even and odd samples and `w = exp(-2 pi i / n)`,
//! `x[f] = e[f] + w^f o[f]` and `x[n/2 - f] = conj(e[f] - w^f o[f])`.
//! Writing `w^f = c (1 - i t)` with `t = tan` turns each butterfly into six fused operations.

use std::arch::x86_64::{
    __m256, _mm256_add_ps, _mm256_fmadd_ps, _mm256_fmsub_ps, _mm256_fnmadd_ps, _mm256_loadu_ps,
    _mm256_mul_ps, _mm256_set1_ps, _mm256_sub_ps,
};

type V = __m256;

/// `cos(2 pi f / 32)` for `f` in `0..8`.
const COS32: [f32; 8] = [
    1.0,
    0.980_785_25,
    0.923_879_5,
    0.831_469_6,
    std::f32::consts::FRAC_1_SQRT_2,
    0.555_570_24,
    0.382_683_43,
    0.195_090_32,
];
/// `tan(2 pi f / 32)` for `f` in `0..8`.
const TAN32: [f32; 8] = [
    0.0,
    0.198_912_37,
    0.414_213_57,
    0.668_178_6,
    1.0,
    1.496_605_8,
    2.414_213_7,
    5.027_339_5,
];

/// A spectrum of `n` real samples: bins `0..=n/2`; the imaginary part of the first and the last
/// is zero and not used.
pub struct Spectrum<const BINS: usize> {
    pub re: [V; BINS],
    pub im: [V; BINS],
}

#[inline]
#[target_feature(enable = "avx2,fma")]
unsafe fn forward4(x: *const f32, step: usize) -> Spectrum<3> {
    // SAFETY: the caller of the outermost transform vouches for all `n` samples.
    let (a, b, c, d) = unsafe {
        (
            _mm256_loadu_ps(x),
            _mm256_loadu_ps(x.add(step)),
            _mm256_loadu_ps(x.add(2 * step)),
            _mm256_loadu_ps(x.add(3 * step)),
        )
    };
    let (ac, bd) = (_mm256_add_ps(a, c), _mm256_add_ps(b, d));
    Spectrum {
        re: [
            _mm256_add_ps(ac, bd),
            _mm256_sub_ps(a, c),
            _mm256_sub_ps(ac, bd),
        ],
        im: [ac, _mm256_sub_ps(d, b), ac],
    }
}

/// The inverse of [`forward4`], without the division by 4.
#[inline]
#[target_feature(enable = "avx2,fma")]
fn inverse4(re: [V; 3], im1: V) -> [V; 4] {
    let two = _mm256_set1_ps(2.0);
    let (sum, diff) = (_mm256_add_ps(re[0], re[2]), _mm256_sub_ps(re[0], re[2]));
    [
        _mm256_fmadd_ps(two, re[1], sum),
        _mm256_fnmadd_ps(two, im1, diff),
        _mm256_fnmadd_ps(two, re[1], sum),
        _mm256_fmadd_ps(two, im1, diff),
    ]
}

macro_rules! transform {
    ($forward:ident, $half_forward:ident, $inverse:ident, $inverse_from:ident,
     $half_inverse_from:ident, $n:literal, $half:literal, $quarter:literal) => {
        /// The spectrum of `n` samples that lie `step` floats apart, for eight signals.
        ///
        /// # Safety
        /// Needs AVX2 and FMA; `x + i * step` must be readable for eight floats, `i < n`.
        #[inline]
        #[target_feature(enable = "avx2,fma")]
        pub unsafe fn $forward(x: *const f32, step: usize) -> Spectrum<{ $half + 1 }> {
            // SAFETY: the halves read the even and the odd samples of the same `n`.
            let (e, o) = unsafe {
                (
                    $half_forward(x, 2 * step),
                    $half_forward(x.add(step), 2 * step),
                )
            };
            let mut re = [e.re[0]; $half + 1];
            let mut im = re;
            re[0] = _mm256_add_ps(e.re[0], o.re[0]);
            re[$half] = _mm256_sub_ps(e.re[0], o.re[0]);
            re[$quarter] = e.re[$quarter];
            im[$quarter] = _mm256_sub_ps(_mm256_set1_ps(0.0), o.re[$quarter]);
            for f in 1..$quarter {
                let c = _mm256_set1_ps(COS32[f * (32 / $n)]);
                let t = _mm256_set1_ps(TAN32[f * (32 / $n)]);
                let r = _mm256_fmadd_ps(t, o.im[f], o.re[f]);
                let i = _mm256_fnmadd_ps(t, o.re[f], o.im[f]);
                re[f] = _mm256_fmadd_ps(c, r, e.re[f]);
                im[f] = _mm256_fmadd_ps(c, i, e.im[f]);
                re[$half - f] = _mm256_fnmadd_ps(c, r, e.re[f]);
                im[$half - f] = _mm256_fmsub_ps(c, i, e.im[f]);
            }
            Spectrum { re, im }
        }

        #[inline]
        #[target_feature(enable = "avx2,fma")]
        fn $inverse_from(s: &Spectrum<{ $half + 1 }>) -> [V; $n] {
            let mut e = Spectrum {
                re: [s.re[0]; $quarter + 1],
                im: [s.re[0]; $quarter + 1],
            };
            let mut o = Spectrum {
                re: [s.re[0]; $quarter + 1],
                im: [s.re[0]; $quarter + 1],
            };
            e.re[0] = _mm256_add_ps(s.re[0], s.re[$half]);
            o.re[0] = _mm256_sub_ps(s.re[0], s.re[$half]);
            e.re[$quarter] = _mm256_add_ps(s.re[$quarter], s.re[$quarter]);
            o.re[$quarter] = _mm256_mul_ps(_mm256_set1_ps(-2.0), s.im[$quarter]);
            for f in 1..$quarter {
                let (a, b) = (f, $half - f);
                e.re[f] = _mm256_add_ps(s.re[a], s.re[b]);
                e.im[f] = _mm256_sub_ps(s.im[a], s.im[b]);
                let (r, i) = (
                    _mm256_sub_ps(s.re[a], s.re[b]),
                    _mm256_add_ps(s.im[a], s.im[b]),
                );
                let c = _mm256_set1_ps(COS32[f * (32 / $n)]);
                let t = _mm256_set1_ps(TAN32[f * (32 / $n)]);
                o.re[f] = _mm256_mul_ps(c, _mm256_fnmadd_ps(t, i, r));
                o.im[f] = _mm256_mul_ps(c, _mm256_fmadd_ps(t, r, i));
            }
            let (e, o) = ($half_inverse_from(&e), $half_inverse_from(&o));
            let mut x = [e[0]; $n];
            for k in 0..$half {
                x[2 * k] = e[k];
                x[2 * k + 1] = o[k];
            }
            x
        }

        /// The `n` samples of a spectrum, times `n` (no scaling).
        ///
        /// # Safety
        /// Needs AVX2 and FMA.
        #[inline]
        #[target_feature(enable = "avx2,fma")]
        pub unsafe fn $inverse(s: &Spectrum<{ $half + 1 }>) -> [V; $n] {
            $inverse_from(s)
        }
    };
}

#[inline]
#[target_feature(enable = "avx2,fma")]
fn inverse4_from(s: &Spectrum<3>) -> [V; 4] {
    inverse4(s.re, s.im[1])
}

transform!(
    forward8,
    forward4,
    inverse8,
    inverse8_from,
    inverse4_from,
    8,
    4,
    2
);
transform!(
    forward16,
    forward8,
    inverse16,
    inverse16_from,
    inverse8_from,
    16,
    8,
    4
);
transform!(
    forward32,
    forward16,
    inverse32,
    inverse32_from,
    inverse16_from,
    32,
    16,
    8
);

#[cfg(test)]
mod tests {
    use super::{forward16, forward32, forward8, inverse16, inverse32, inverse8};
    use crate::testing::{noise, supported};
    use std::arch::x86_64::{__m256, _mm256_storeu_ps};

    fn lanes(v: __m256) -> [f32; 8] {
        let mut out = [0.0; 8];
        // SAFETY: `out` has room for eight floats; the callers checked for AVX2.
        unsafe { _mm256_storeu_ps(out.as_mut_ptr(), v) };
        out
    }

    /// Compare one bin with the definition of the transform.
    fn check_bin(x: &[f32], n: usize, f: usize, re: __m256, im: Option<__m256>) {
        let (re, im) = (lanes(re), im.map(lanes));
        for lane in 0..8 {
            let (mut r, mut i) = (0.0f64, 0.0f64);
            for k in 0..n {
                let p = -std::f64::consts::TAU * (f * k) as f64 / n as f64;
                let v = f64::from(x[k * 8 + lane]);
                r += v * p.cos();
                i += v * p.sin();
            }
            assert!((f64::from(re[lane]) - r).abs() < 1e-5, "n {n} re {f}");
            if let Some(im) = im {
                assert!((f64::from(im[lane]) - i).abs() < 1e-5, "n {n} im {f}");
            }
        }
    }

    macro_rules! case {
        ($forward:ident, $inverse:ident, $n:literal) => {
            let x = noise($n * 8, $n);
            // SAFETY: `x` holds n registers, and AVX2 was checked.
            let (s, back) = unsafe {
                let s = $forward(x.as_ptr(), 8);
                let back = $inverse(&s);
                (s, back)
            };
            for f in 0..=$n / 2 {
                let edge = f == 0 || f == $n / 2;
                check_bin(&x, $n, f, s.re[f], (!edge).then_some(s.im[f]));
            }
            for (k, v) in back.iter().enumerate() {
                for (lane, got) in lanes(*v).iter().enumerate() {
                    let want = x[k * 8 + lane] * $n as f32;
                    assert!((got - want).abs() < 1e-4, "n {} sample {k}", $n);
                }
            }
        };
    }

    #[test]
    fn transforms_match_the_definition_and_invert() {
        if !supported() {
            return;
        }
        case!(forward8, inverse8, 8);
        case!(forward16, inverse16, 16);
        case!(forward32, inverse32, 32);
    }
}
