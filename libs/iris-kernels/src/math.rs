//! Eight-lane versions of the functions the models use, accurate to a few units in the last
//! place of a `f32`. The polynomials are minimax fits; the tests compare every function with
//! the standard library's `f64` version over the range the models reach.
//!
//! # Safety
//! Every function here needs AVX2 and FMA and nothing else ([`crate::supported`]).
#![allow(clippy::missing_safety_doc)] // one condition for the whole module, stated above

use std::arch::x86_64::{
    __m256, _mm256_add_epi32, _mm256_add_ps, _mm256_and_ps, _mm256_andnot_ps, _mm256_blendv_ps,
    _mm256_castps_si256, _mm256_castsi256_ps, _mm256_cmp_ps, _mm256_cvtps_epi32, _mm256_div_ps,
    _mm256_fmadd_ps, _mm256_fmsub_ps, _mm256_fnmadd_ps, _mm256_loadu_ps, _mm256_max_ps,
    _mm256_min_ps, _mm256_mul_ps, _mm256_or_ps, _mm256_round_ps, _mm256_set1_ps, _mm256_setzero_ps,
    _mm256_slli_epi32, _mm256_storeu_ps, _mm256_sub_ps, _mm256_xor_ps, _CMP_GT_OQ,
    _MM_FROUND_NO_EXC, _MM_FROUND_TO_NEAREST_INT,
};
use std::f32::consts::{FRAC_1_PI, FRAC_PI_2, LN_2, LOG2_E, PI};

type V = __m256;
const NEAREST: i32 = _MM_FROUND_TO_NEAREST_INT | _MM_FROUND_NO_EXC;

/// `sin(pi r) / r` in powers of `r^2`, for `r` in -0.5 to 0.5 (error 3.4e-9).
const SIN_PI: [f32; 5] = [PI, -5.167_707, 2.550_031_4, -0.598_045_2, 0.077_220_13];
/// `2^r` in powers of `r`, for `r` in -0.5 to 0.5 (relative error 1.9e-9).
const EXP2: [f32; 7] = [
    1.0,
    LN_2,
    0.240_226_47,
    0.055_503_29,
    0.009_618_489,
    0.001_339_993_1,
    0.000_153_458_12,
];

/// `atan(r) / r` in powers of `r^2`, for `r` in 0 to 1 (error 5.8e-9).
const ATAN: [f32; 9] = [
    0.999_999_9,
    -0.333_325_97,
    0.199_859_07,
    -0.141_612_29,
    0.104_989_46,
    -0.072_348_57,
    0.039_781_22,
    -0.014_401_357,
    0.002_456_724_3,
];

#[inline]
#[target_feature(enable = "avx2,fma")]
fn polynomial<const N: usize>(x: V, c: [f32; N]) -> V {
    let mut sum = _mm256_set1_ps(c[N - 1]);
    for k in (0..N - 1).rev() {
        sum = _mm256_fmadd_ps(sum, x, _mm256_set1_ps(c[k]));
    }
    sum
}

/// `sin(pi r)` for `r` in -0.5 to 0.5.
#[inline]
#[target_feature(enable = "avx2,fma")]
fn sin_pi_reduced(r: V) -> V {
    _mm256_mul_ps(r, polynomial(_mm256_mul_ps(r, r), SIN_PI))
}

/// The snake activation `x + sin(a x)^2 / a`, from `a / pi` and `1 / a`. The square makes the
/// sign of the reduced sine irrelevant, so one rounding is the whole range reduction.
#[inline]
#[target_feature(enable = "avx2,fma")]
pub fn snake(x: V, a_over_pi: V, one_over_a: V) -> V {
    let turns = _mm256_round_ps::<NEAREST>(_mm256_mul_ps(x, a_over_pi));
    let s = sin_pi_reduced(_mm256_fmsub_ps(x, a_over_pi, turns));
    _mm256_fmadd_ps(_mm256_mul_ps(s, s), one_over_a, x)
}

/// `sin(pi (x + shift))`.
#[inline]
#[target_feature(enable = "avx2,fma")]
fn sin_pi_shifted(x: V, shift: f32) -> V {
    let x = _mm256_add_ps(x, _mm256_set1_ps(shift));
    let half_turns = _mm256_round_ps::<NEAREST>(x);
    let s = sin_pi_reduced(_mm256_sub_ps(x, half_turns));
    let odd = _mm256_slli_epi32::<31>(_mm256_cvtps_epi32(half_turns));
    _mm256_xor_ps(s, _mm256_castsi256_ps(odd))
}

/// `sin(pi x)`: exact range reduction, for phases counted in half turns.
#[inline]
#[target_feature(enable = "avx2,fma")]
pub fn sin_pi(x: V) -> V {
    sin_pi_shifted(x, 0.0)
}

/// `sin(x)`.
#[inline]
#[target_feature(enable = "avx2,fma")]
pub fn sin(x: V) -> V {
    sin_pi_shifted(_mm256_mul_ps(x, _mm256_set1_ps(FRAC_1_PI)), 0.0)
}

/// `cos(x)`.
#[inline]
#[target_feature(enable = "avx2,fma")]
pub fn cos(x: V) -> V {
    sin_pi_shifted(_mm256_mul_ps(x, _mm256_set1_ps(FRAC_1_PI)), 0.5)
}

/// `exp(x)`; clamps where the result leaves the range of normal numbers.
#[inline]
#[target_feature(enable = "avx2,fma")]
pub fn exp(x: V) -> V {
    let x = _mm256_min_ps(
        _mm256_max_ps(x, _mm256_set1_ps(-87.0)),
        _mm256_set1_ps(88.0),
    );
    let log2e = _mm256_set1_ps(LOG2_E);
    let whole = _mm256_round_ps::<NEAREST>(_mm256_mul_ps(x, log2e));
    let p = polynomial(_mm256_fmsub_ps(x, log2e, whole), EXP2);
    let exponent = _mm256_slli_epi32::<23>(_mm256_cvtps_epi32(whole));
    _mm256_castsi256_ps(_mm256_add_epi32(_mm256_castps_si256(p), exponent))
}

/// `1 / (1 + exp(-x))`.
#[inline]
#[target_feature(enable = "avx2,fma")]
pub fn sigmoid(x: V) -> V {
    let one = _mm256_set1_ps(1.0);
    _mm256_div_ps(
        one,
        _mm256_add_ps(one, exp(_mm256_sub_ps(_mm256_setzero_ps(), x))),
    )
}

/// `tanh(x)`, to an absolute error of about one unit in the last place of 1.
#[inline]
#[target_feature(enable = "avx2,fma")]
pub fn tanh(x: V) -> V {
    let two = _mm256_set1_ps(2.0);
    _mm256_fnmadd_ps(
        two,
        sigmoid(_mm256_mul_ps(_mm256_set1_ps(-2.0), x)),
        _mm256_set1_ps(1.0),
    )
}

/// `x` where it is positive, `slope * x` elsewhere.
#[inline]
#[target_feature(enable = "avx2,fma")]
pub fn leaky_relu(x: V, slope: V) -> V {
    // The sign bit of x picks the scaled lane.
    _mm256_blendv_ps(x, _mm256_mul_ps(x, slope), x)
}

/// The angle of `(x, y)`, as `atan2(y, x)`.
#[inline]
#[target_feature(enable = "avx2,fma")]
pub fn atan2(y: V, x: V) -> V {
    let sign = _mm256_set1_ps(-0.0);
    let (ax, ay) = (_mm256_andnot_ps(sign, x), _mm256_andnot_ps(sign, y));
    let steep = _mm256_cmp_ps::<_CMP_GT_OQ>(ay, ax);
    let small = _mm256_set1_ps(f32::MIN_POSITIVE);
    let ratio = _mm256_div_ps(
        _mm256_min_ps(ax, ay),
        _mm256_max_ps(_mm256_max_ps(ax, ay), small),
    );
    let p = _mm256_mul_ps(ratio, polynomial(_mm256_mul_ps(ratio, ratio), ATAN));
    let p = _mm256_blendv_ps(p, _mm256_sub_ps(_mm256_set1_ps(FRAC_PI_2), p), steep);
    let p = _mm256_blendv_ps(p, _mm256_sub_ps(_mm256_set1_ps(PI), p), x);
    _mm256_or_ps(p, _mm256_and_ps(sign, y))
}

/// `out[i] = f(x[i])` for a whole slice; the tail goes through a padded register.
#[inline]
#[target_feature(enable = "avx2,fma")]
pub fn map(x: &[f32], out: &mut [f32], f: impl Fn(V) -> V) {
    assert_eq!(x.len(), out.len());
    let ((xs, x), (outs, out)) = (x.as_chunks::<8>(), out.as_chunks_mut::<8>());
    for (x, out) in xs.iter().zip(outs) {
        // SAFETY: both chunks have eight elements.
        unsafe { _mm256_storeu_ps(out.as_mut_ptr(), f(_mm256_loadu_ps(x.as_ptr()))) };
    }
    let mut lanes = [0.0f32; 8];
    lanes[..x.len()].copy_from_slice(x);
    // SAFETY: `lanes` has eight elements.
    unsafe {
        let y = f(_mm256_loadu_ps(lanes.as_ptr()));
        _mm256_storeu_ps(lanes.as_mut_ptr(), y);
    }
    out.copy_from_slice(&lanes[..x.len()]);
}

#[cfg(test)]
mod tests {
    use super::{atan2, cos, exp, leaky_relu, map, sigmoid, sin, sin_pi, snake, tanh, V};
    use crate::testing::supported;
    use std::arch::x86_64::_mm256_set1_ps;

    /// Largest error of `f` against `want` over a grid of `from..to`.
    fn worst(from: f32, to: f32, f: impl Fn(V) -> V, want: impl Fn(f64) -> f64) -> f64 {
        let x: Vec<f32> = (0..20_003)
            .map(|i| from + (to - from) * i as f32 / 20_002.0)
            .collect();
        let mut y = vec![0.0; x.len()];
        // SAFETY: every test checks for AVX2 first.
        unsafe { map(&x, &mut y, f) };
        x.iter()
            .zip(&y)
            .map(|(&x, &y)| (f64::from(y) - want(f64::from(x))).abs())
            .fold(0.0, f64::max)
    }

    #[test]
    fn functions_match_the_standard_library() {
        if !supported() {
            return;
        }
        let relative = |v: V| unsafe {
            // SAFETY: AVX2 was checked.
            exp(v)
        };
        assert!(worst(-1.0, 1.0, relative, f64::exp) < 5e-7);
        assert!(worst(-80.0, 0.0, relative, f64::exp) < 3e-7);
        assert!(worst(0.0, 20.0, relative, f64::exp) < 1e-6 * 20f64.exp());
        // SAFETY (all closures below): AVX2 was checked.
        assert!(worst(-9.0, 9.0, |v| unsafe { sin(v) }, f64::sin) < 1e-6);
        assert!(worst(-9.0, 9.0, |v| unsafe { cos(v) }, f64::cos) < 1e-6);
        let turns = |x: f64| (std::f64::consts::PI * x).sin();
        assert!(worst(-3.0, 3.0, |v| unsafe { sin_pi(v) }, turns) < 3e-7);
        assert!(worst(-12.0, 12.0, |v| unsafe { tanh(v) }, f64::tanh) < 3e-7);
        let logistic = |x: f64| 1.0 / (1.0 + (-x).exp());
        assert!(worst(-30.0, 30.0, |v| unsafe { sigmoid(v) }, logistic) < 2e-7);
    }

    #[test]
    fn snake_matches_its_definition() {
        if !supported() {
            return;
        }
        for a in [0.02f32, 0.4, 1.0, 1.7, 9.0, -0.8] {
            let f = |v: V| unsafe {
                // SAFETY: AVX2 was checked.
                snake(
                    v,
                    _mm256_set1_ps(a * std::f32::consts::FRAC_1_PI),
                    _mm256_set1_ps(1.0 / a),
                )
            };
            let want = |x: f64| x + (f64::from(a) * x).sin().powi(2) / f64::from(a);
            assert!(worst(-8.0, 8.0, f, want) < 6e-6, "a = {a}");
        }
    }

    #[test]
    fn leaky_relu_scales_negatives_only() {
        if !supported() {
            return;
        }
        let f = |v: V| unsafe {
            // SAFETY: AVX2 was checked.
            leaky_relu(v, _mm256_set1_ps(0.1))
        };
        let want = |x: f64| if x > 0.0 { x } else { x * f64::from(0.1f32) };
        assert!(worst(-4.0, 4.0, f, want) < 1e-7);
    }

    #[test]
    fn angles_cover_every_quadrant_and_the_axes() {
        if !supported() {
            return;
        }
        let edge = [0.0f32, 1e-30, 1e-3, 0.5, 1.0, 3.0, 1e4];
        for &x in edge.iter().chain(&edge.map(|v| -v)) {
            let f = |v: V| unsafe {
                // SAFETY: AVX2 was checked.
                atan2(v, _mm256_set1_ps(x))
            };
            let want = |y: f64| y.atan2(f64::from(x));
            // y = 0 with x < 0 is skipped by the odd grid; the model maps it to pi as well.
            assert!(worst(-5.0, 5.001, f, want) < 6e-7, "x = {x}");
        }
    }
}
