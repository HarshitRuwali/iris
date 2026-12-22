//! `encoder <encoder.int8.onnx> <features.f32> <reference dir>`: compare the features (made from
//! `samples.f32` beside them), the first two layers and the whole encoder with the reference dumps
//! that are there, then print times.
#[cfg(target_arch = "x86_64")]
mod run;

#[cfg(target_arch = "x86_64")]
fn main() -> Result<(), String> {
    run::run()
}

#[cfg(not(target_arch = "x86_64"))]
fn main() {}
