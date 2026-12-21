//! Drive the engine by hand.
//!
//! `kokoro <model.onnx> <threads> --serve <dir>`: print READY, then for every
//! stdin line `<n>` speak `<dir>/<n>/tokens.i32` with `<dir>/<n>/style.f32` and answer one JSON
//! line with the time and the length. With `DUMP=<dir>` the samples go to `<dir>/<n>.f32`.
//!
//! `kokoro <model.onnx> <threads> --compare <dir>`: speak without noise and compare every value
//! the engine traces with the reference dumps `<dir>/<name>.f32`.
//!
//! `kokoro <model.onnx> <threads> --profile <dir>`: the time between the traced values.

use iris_kokoro::Kokoro;
use std::io::{BufRead, Write};
use std::path::Path;
use std::time::Instant;

fn floats(path: &Path) -> Option<Vec<f32>> {
    let bytes = std::fs::read(path).ok()?;
    let four = |b: &[u8; 4]| f32::from_le_bytes(*b);
    Some(bytes.as_chunks::<4>().0.iter().map(four).collect())
}

fn tokens(path: &Path) -> Option<Vec<i64>> {
    let bytes = std::fs::read(path).ok()?;
    let four = |b: &[u8; 4]| i64::from(i32::from_le_bytes(*b));
    Some(bytes.as_chunks::<4>().0.iter().map(four).collect())
}

/// Replace the excitation spectrum by the reference's.
fn feed(x: &mut [f32], width: usize, dir: &Path) {
    let Some(want) = floats(&dir.join("har.f32")) else {
        return;
    };
    let steps = x.len() / width;
    for (at, value) in want.iter().enumerate() {
        x[at % steps * width + at / steps] = *value;
    }
}

/// Signal to error ratio in dB. A reference stored channel by channel is read that way.
fn compare(name: &str, got: &[f32], width: usize, dir: &Path) {
    let Some(want) = floats(&dir.join(format!("{name}.f32"))) else {
        println!("{name:14} no reference");
        return;
    };
    let steps = got.len() / width;
    let channels = want.len() / steps.max(1);
    if channels == 0 || channels > width {
        println!("{name:14} {} values, reference {}", got.len(), want.len());
        return;
    }
    let (mut signal, mut error, mut worst) = (0.0f64, 0.0f64, 0.0f64);
    for step in 0..steps {
        for c in 0..channels {
            let w = f64::from(want[c * steps + step]);
            let mut e = (f64::from(got[step * width + c]) - w).abs();
            if name == "har" && c >= channels / 2 {
                e = e.min((std::f64::consts::TAU - e).abs()); // an angle
            }
            signal += w * w;
            error += e * e;
            worst = worst.max(e);
        }
    }
    let db = 10.0 * (signal / error.max(1e-30)).log10();
    println!("{name:14} {steps:6} x {channels:4}  {db:6.1} dB  largest error {worst:.2e}");
}

/// Median milliseconds between two traced values, over a few runs.
fn profile(engine: &mut Kokoro, dir: &Path) -> Result<(), String> {
    let tokens = tokens(&dir.join("tokens.i32")).ok_or("no tokens")?;
    let style = floats(&dir.join("style.f32")).ok_or("no style")?;
    let mut parts: Vec<(String, Vec<f64>)> = Vec::new();
    for _ in 0..15 {
        let mut last = Instant::now();
        let mut at = 0;
        let mut note = |name: &str| {
            let ms = last.elapsed().as_secs_f64() * 1e3;
            if parts.len() == at {
                parts.push((name.to_owned(), Vec::new()));
            }
            parts[at].1.push(ms);
            at += 1;
            last = Instant::now();
        };
        engine.speak_traced(&tokens, &style, 1.0, &mut |name, _, _| note(name))?;
        note("audio");
    }
    for (name, mut ms) in parts {
        ms.sort_by(f64::total_cmp);
        println!(
            "up to {name:10} best {:7.2} median {:7.2} ms",
            ms[0],
            ms[ms.len() / 2]
        );
    }
    Ok(())
}

fn main() -> Result<(), String> {
    let args: Vec<String> = std::env::args().collect();
    let [_, model, threads, mode, dir] = &args[..] else {
        return Err(
            "usage: kokoro <model.onnx> <threads> --serve|--compare|--profile <dir>".into(),
        );
    };
    let started = Instant::now();
    let threads = threads.parse().map_err(|_| "threads must be a number")?;
    let mut engine = Kokoro::load(Path::new(model), threads)?;
    let loaded = started.elapsed().as_secs_f64();
    let dir = Path::new(dir);
    let speak = |engine: &mut Kokoro, dir: &Path| {
        let tokens = tokens(&dir.join("tokens.i32")).ok_or("no tokens")?;
        let style = floats(&dir.join("style.f32")).ok_or("no style")?;
        engine.speak(&tokens, &style, 1.0)
    };
    if mode == "--profile" {
        return profile(&mut engine, dir);
    }
    if mode == "--compare" {
        println!("loaded in {loaded:.2} s");
        let mut engine = engine.without_noise();
        let tokens = tokens(&dir.join("tokens.i32")).ok_or("no tokens")?;
        let style = floats(&dir.join("style.f32")).ok_or("no style")?;
        let audio = engine.speak_traced(&tokens, &style, 1.0, &mut |name, x, width| {
            compare(name, x, width, dir);
            // With the noise silenced, whole stretches have an angle of plus or minus pi by
            // rounding alone: give the vocoder the reference's choice.
            if name == "har" {
                feed(x, width, dir);
            }
        })?;
        compare("audio", &audio, 1, dir);
        return Ok(());
    }
    let dump = std::env::var("DUMP").ok();
    println!("READY {loaded:.2}");
    for line in std::io::stdin().lock().lines() {
        let case = line.map_err(|e| e.to_string())?;
        let started = Instant::now();
        let audio = speak(&mut engine, &dir.join(case.trim()))?;
        let ms = started.elapsed().as_secs_f64() * 1e3;
        if let Some(dump) = &dump {
            let bytes: Vec<u8> = audio.iter().flat_map(|x| x.to_le_bytes()).collect();
            let name = format!("{:0>2}.f32", case.trim());
            std::fs::write(Path::new(dump).join(name), bytes).map_err(|e| e.to_string())?;
        }
        let audio_s = audio.len() as f64 / f64::from(iris_kokoro::SAMPLE_RATE);
        println!("{{\"ms\": {ms:.2}, \"audio_s\": {audio_s:.3}}}");
        std::io::stdout().flush().map_err(|e| e.to_string())?;
    }
    Ok(())
}
