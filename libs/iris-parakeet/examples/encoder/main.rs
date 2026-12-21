//! `encoder <encoder.int8.onnx> <features.f32> <reference dir>`: compare the features (made from
//! `samples.f32` beside them) and the first two layers with reference dumps, then print times.
#[cfg(target_arch = "x86_64")]
mod run;

#[cfg(target_arch = "x86_64")]
fn main() -> Result<(), String> {
    run::run()
}

#[cfg(not(target_arch = "x86_64"))]
fn main() {}
