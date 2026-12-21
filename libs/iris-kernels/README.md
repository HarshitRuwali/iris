# iris-kernels

Hand-written AVX2 kernels for running small speech models on a CPU without a general runtime.
Rust, no dependency but `libc`. Needs a CPU with AVX2, FMA and F16C: check `supported()` once.

| Module | What it does |
|---|---|
| `pool` | Fork-join thread pool. Workers spin for 0.3 ms between regions, then sleep. A region ends when its tasks are done, not when every worker has looked at it, so a thread the kernel has not scheduled does not hold up the others. |
| `gemm` | `out = a * b` with `b` packed once, six rows by sixteen columns at a time, in single or half precision. Overlapping rows of `a` are allowed, which makes a convolution over time a plain product. |
| `bytes` | `out += x * b` for one vector and a matrix of signed bytes. Inputs are rounded to 15 bits and pairs of products added with `vpmaddwd`, so nothing saturates. |
| `spectral` | One-dimensional convolutions with small real FFTs (8, 16 or 32 points, overlap-save) and Gauss's three-multiplication complex product. Also returns the mean and variance over time of every output channel, which the next instance normalisation needs. |
| `fft` | The FFTs, eight channels at once, no shuffles. |
| `math` | `exp`, `sin`, `cos`, `tanh`, `sigmoid`, `atan2` and the snake activation on eight lanes. |
| `onnx` | Maps an ONNX file and finds weights by name or by the node that uses them, as floats or as the bytes in the file. |

## Why the frequency domain

A convolution with 11 taps between 128 channels costs 11 matrix products per step. With 32-point
FFTs it costs 47 per 22 steps, about 2.1. The transforms are cheap because each channel is
transformed once and used by all outputs. Longer FFTs save more products but bring more weights
(47 matrices instead of 23), so the best length depends on the caches: `iris-kokoro` picks it per
shape, by measurement.

## Checking and timing

```bash
cargo test --release -p iris-kernels
cargo run --release -p iris-kernels --example speed -- conv 128 11 1 11161 6 16 32
cargo run --release -p iris-kernels --example speed -- gemm 24 256 23
```

The tests compare every kernel with its definition in `f64`. The example prints the best and the
median of repeated runs; on a busy machine compare the best times.
