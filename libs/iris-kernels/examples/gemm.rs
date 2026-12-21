//! Raw speed of the packed product: `gemm <rows> <channels> <matrices>`. Many matrices stream
//! their weights from the outer caches, as a spectral convolution does; one matrix shows what
//! the micro-kernel can do.

#[cfg(not(target_arch = "x86_64"))]
fn main() {}

#[cfg(target_arch = "x86_64")]
fn main() {
    use iris_kernels::gemm::{multiply, Base, Packed, Rows};
    use std::time::Instant;

    let arg: Vec<usize> = std::env::args()
        .skip(1)
        .filter_map(|a| a.parse().ok())
        .collect();
    let [rows, channels, matrices] = arg[..] else {
        eprintln!("usage: gemm <rows> <channels> <matrices>");
        return;
    };
    let weights: Vec<Packed> = (0..matrices)
        .map(|m| {
            Packed::new(channels, channels, |i, o| {
                ((m + i * 7 + o * 3) as f32).sin()
            })
        })
        .collect();
    let stride = rows * channels + 16;
    let a = vec![0.5f32; stride * matrices + 16];
    let mut out = vec![0.0f32; stride * matrices + 16];
    let macs = (rows * channels * channels * matrices) as f64;
    let repeat = (2e8 / macs).ceil() as usize;
    let mut best = f64::MAX;
    for _ in 0..40 {
        let from = Instant::now();
        for _ in 0..repeat {
            for (m, weights) in weights.iter().enumerate() {
                let rows = Rows {
                    count: rows,
                    a: a[m * stride..].as_ptr(),
                    a_stride: channels,
                    out: out[m * stride..].as_mut_ptr(),
                    out_stride: channels,
                };
                assert!(iris_kernels::supported());
                // SAFETY: `a` and `out` hold `rows * channels` floats from each offset on.
                unsafe { multiply(rows, weights, 0..weights.panels(), Base::Zero) };
            }
        }
        best = best.min(from.elapsed().as_secs_f64());
    }
    println!(
        "{rows} rows x {channels} channels x {matrices} matrices: {:.1} GMAC/s",
        macs * repeat as f64 / best / 1e9
    );
}
