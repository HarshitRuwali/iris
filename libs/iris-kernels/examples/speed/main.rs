//! Raw speed of the kernels, best and median of repeated runs.
//!
//! `speed conv <channels> <kernel> <dilation> <steps> <threads> [tile ...]`: one convolution in
//! the frequency domain, and the arithmetic its direct form would have needed per second.
//!
//! `speed gemm <rows> <channels> <matrices>`: the packed product on one thread. Many matrices
//! stream their weights from the outer caches, as a convolution does; one matrix shows what the
//! micro-kernel can do.

#[cfg(target_arch = "x86_64")]
mod kinds;

#[cfg(target_arch = "x86_64")]
fn main() {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let numbers: Vec<usize> = args.iter().filter_map(|a| a.parse().ok()).collect();
    match args.first().map(String::as_str) {
        Some("conv") => kinds::conv(&numbers),
        Some("gemm") => kinds::gemm(&numbers),
        _ => eprintln!("usage: speed conv|gemm <numbers>"),
    }
}

#[cfg(not(target_arch = "x86_64"))]
fn main() {}
