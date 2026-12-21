//! See `main.rs`.

use iris_kernels::gemm::{multiply, Base, Packed, Rows};
use iris_kernels::pool::Pool;
use iris_kernels::spectral::{Conv, Moments, Scratch, Shape, Sink};
use std::time::Instant;

pub fn conv(arg: &[usize]) {
    let [channels, kernel, dilation, time, threads, tiles @ ..] = arg else {
        eprintln!("usage: speed conv <channels> <kernel> <dilation> <steps> <threads> [tile ...]");
        return;
    };
    let mut pool = Pool::new(*threads);
    let x: Vec<f32> = (0..time * channels)
        .map(|i| (i as f32 * 0.37).sin())
        .collect();
    let w: Vec<f32> = (0..channels * channels * kernel)
        .map(|i| (i as f32 * 0.11).cos() * 0.01)
        .collect();
    for &tile in if tiles.is_empty() {
        &[16, 32][..]
    } else {
        tiles
    } {
        let shape = Shape {
            cin: *channels,
            cout: *channels,
            kernel: *kernel,
            dilation: *dilation,
            tile,
        };
        let conv = Conv::new(shape, &w, &vec![0.0; *channels]);
        let mut scratch = Scratch::default();
        let mut moments = Moments::default();
        let mut out = vec![0.0; time * channels];
        let mut took: Vec<f64> = (0..60)
            .map(|_| {
                let from = Instant::now();
                let sink = Sink {
                    out: &mut out,
                    shortcut: None,
                    accumulate: false,
                    moments: &mut moments,
                };
                let load = |rows: std::ops::Range<usize>, to: &mut [f32]| {
                    to.copy_from_slice(&x[rows.start * channels..rows.end * channels]);
                };
                conv.run(&mut pool, &mut scratch, *time, load, sink);
                from.elapsed().as_secs_f64() * 1e3
            })
            .collect();
        took.sort_by(f64::total_cmp);
        let macs = (channels * channels * kernel * time) as f64;
        println!(
            "tile {tile}: best {:.2} ms, median {:.2} ms, direct form {:.0} GMAC/s, weights {:.1} MB",
            took[0],
            took[took.len() / 2],
            macs / took[0] / 1e6,
            conv.bytes() as f64 / 1e6
        );
    }
}

pub fn gemm(arg: &[usize]) {
    let [rows, channels, matrices] = *arg else {
        eprintln!("usage: speed gemm <rows> <channels> <matrices>");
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
