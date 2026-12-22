//! See `main.rs`.

use iris_kernels::onnx::Weights;
use iris_parakeet::encoder::Encoder;
use iris_parakeet::features::{Features, BANDS};
use iris_parakeet::hotwords::Hotwords;
use iris_parakeet::search::Search;
use std::path::Path;
use std::time::{Duration, Instant};

fn floats(path: &Path) -> Vec<f32> {
    let bytes = std::fs::read(path).unwrap_or_default();
    bytes
        .as_chunks::<4>()
        .0
        .iter()
        .map(|b| f32::from_le_bytes(*b))
        .collect()
}

fn compare(name: &str, got: &[f32], want: &[f32]) {
    if got.len() != want.len() {
        println!("{name}: {} values, reference {}", got.len(), want.len());
        return;
    }
    let (mut s, mut e, mut m) = (0.0f64, 0.0f64, 0.0f64);
    for (g, w) in got.iter().zip(want) {
        let d = f64::from(g - w).abs();
        s += f64::from(*w).powi(2);
        e += d * d;
        m = m.max(d);
    }
    println!(
        "{name}: {:.1} dB, largest error {m:.3}",
        10.0 * (s / e.max(1e-30)).log10()
    );
}

pub fn run() -> Result<(), String> {
    let args: Vec<String> = std::env::args().collect();
    let [_, model, features, dir] = &args[..] else {
        return Err("usage: encoder <encoder.int8.onnx> <features.f32> <reference dir>".into());
    };
    let (model, features) = (Path::new(model), Path::new(features));
    let started = Instant::now();
    let part = |name: &str| Weights::open(&model.with_file_name(format!("{name}.int8.onnx")));
    let joiner = part("joiner")?;
    let mut encoder = Encoder::load(&Weights::open(model)?, &joiner)?;
    let took = started.elapsed().as_secs_f64();
    println!("loaded in {took:.2} s on {}", encoder.device());

    let x = floats(features);
    let samples = floats(&features.with_file_name("samples.f32"));
    compare("features", &Features::default().of(&samples), &x);
    compare_parts(&mut encoder, &x, Path::new(dir))?;
    let search = Search::load(&part("decoder")?, &joiner)?;
    let out = encoder.run(&x)?;
    let ms = timed(5, || {
        search.run(&out, &Hotwords::default());
        Ok(())
    })?;
    println!("search: {ms}");
    time_kinds(&mut encoder, &x)?;
    time_wake(&mut encoder, &x)?;
    for frames in [160, 264, 400, 744]
        .into_iter()
        .filter(|f| f * BANDS <= x.len())
    {
        let ms = timed(12, || encoder.run(&x[..frames * BANDS]).map(drop))?;
        println!("{:.1} s of audio: encoder {ms}", frames as f64 / 100.0);
    }
    Ok(())
}

/// Compare with the dumps that are in `dir`: the running sum after each part of the first layer and
/// after the second, and what leaves the GPU after all 24 and the joiner's projection.
fn compare_parts(encoder: &mut Encoder, x: &[f32], dir: &Path) -> Result<(), String> {
    let points = [
        ("pos_in", 6),
        ("l0_ff1", 9),
        ("l0_att", 13),
        ("l0_conv", 17),
        ("l0", 21),
        ("last", 36),
    ];
    for (name, count) in points {
        let dump = dir.join(format!("{name}.f32"));
        if dump.exists() {
            compare(name, &encoder.run_part(x, count)?, &floats(&dump));
        }
    }
    let dump = dir.join("exit.f32");
    if dump.exists() {
        compare("exit", &encoder.run(x)?, &floats(&dump));
    }
    Ok(())
}

/// Best and median milliseconds of `count` runs.
fn timed(count: usize, mut run: impl FnMut() -> Result<(), String>) -> Result<String, String> {
    let mut ms = Vec::new();
    for _ in 0..count {
        let from = Instant::now();
        run()?;
        ms.push(from.elapsed().as_secs_f64() * 1e3);
    }
    ms.sort_by(f64::total_cmp);
    Ok(format!("best {:.1}, median {:.1} ms", ms[0], ms[count / 2]))
}

fn time_kinds(encoder: &mut Encoder, x: &[f32]) -> Result<(), String> {
    let frames = x.len() / BANDS;
    let mut best = encoder.profile(frames)?;
    for _ in 0..8 {
        for (best, (_, ms)) in best.iter_mut().zip(encoder.profile(frames)?) {
            best.1 = best.1.min(ms);
        }
    }
    println!("GPU time per kind of work, best of 9, {frames} frames:");
    for (name, ms) in best {
        println!("  {ms:6.1} ms  {name}");
    }
    Ok(())
}

fn time_wake(encoder: &mut Encoder, x: &[f32]) -> Result<(), String> {
    let clip = &x[..x.len().min(264 * BANDS)];
    for notice in [0, 50, 100, 200, 300, 500] {
        let mut ms = Vec::new();
        for _ in 0..5 {
            std::thread::sleep(Duration::from_millis(400));
            if notice > 0 {
                encoder.wake(Duration::from_secs(1));
                std::thread::sleep(Duration::from_millis(notice));
            }
            let from = Instant::now();
            encoder.run(clip)?;
            ms.push(from.elapsed().as_secs_f64() * 1e3);
        }
        ms.sort_by(f64::total_cmp);
        println!("woken {notice} ms before: encoder median {:.1} ms", ms[2]);
    }
    Ok(())
}
