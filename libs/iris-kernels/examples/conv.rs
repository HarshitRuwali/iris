//! Time one convolution: `cargo run --release -p iris-kernels --example conv -- <channels>
//! <kernel> <dilation> <steps> <threads> [tile ...]`. Prints the best and the median time and
//! the arithmetic the direct form would have needed per second.

#[cfg(not(target_arch = "x86_64"))]
fn main() {}

#[cfg(target_arch = "x86_64")]
fn main() {
    use iris_kernels::pool::Pool;
    use iris_kernels::spectral::{Conv, Moments, Scratch, Shape, Sink};
    use std::time::Instant;

    let arg: Vec<usize> = std::env::args()
        .skip(1)
        .filter_map(|a| a.parse().ok())
        .collect();
    let [channels, kernel, dilation, time, threads, tiles @ ..] = &arg[..] else {
        eprintln!("usage: conv <channels> <kernel> <dilation> <steps> <threads> [tile ...]");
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
