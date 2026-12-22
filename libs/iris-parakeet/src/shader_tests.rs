//! Every shader against its definition in `f64`, on whatever GPU there is; skipped without one.

use crate::gpu::{Buffer, Dispatch, Gpu};
use iris_kernels::buf::store_half4;

macro_rules! spirv {
    ($name:literal) => {
        include_bytes!(concat!(env!("OUT_DIR"), "/", $name, ".spv"))
    };
}

/// Reproducible values in -1 to 1.
fn noise(len: usize, seed: u32) -> Vec<f32> {
    let mut state = seed.wrapping_mul(0x9e37_79b9) | 1;
    (0..len)
        .map(|_| {
            state ^= state << 13;
            state ^= state >> 17;
            state ^= state << 5;
            (state >> 8) as f32 / (1u32 << 23) as f32 - 1.0
        })
        .collect()
}

fn gpu() -> Option<Gpu> {
    let gpu = Gpu::open();
    if let Err(e) = &gpu {
        eprintln!("skipped: {e}");
    }
    gpu.ok().filter(|_| iris_kernels::supported())
}

/// Where value `c` of a step lies when eight steps of `width` values are side by side.
fn place(step: usize, c: usize, width: usize) -> usize {
    step / 8 * width * 8 + c / 4 * 32 + step % 8 * 4 + c % 4
}

/// Where the weight of input `row` for output `column` lies.
fn weight_place(row: usize, column: usize, rows: usize) -> usize {
    column / 64 * rows * 64 + row / 4 * 256 + column % 64 * 4 + row % 4
}

fn floats(gpu: &mut Gpu, values: &[f32]) -> Buffer {
    let mut buffer = gpu.buffer(values.len() * 4, true).unwrap();
    buffer.floats().copy_from_slice(values);
    buffer
}

/// `[step][value]` in blocks of eight steps, in half precision.
fn halves(gpu: &mut Gpu, values: &[f32], width: usize) -> Buffer {
    let steps = (values.len() / width).next_multiple_of(8);
    let mut placed = vec![0.0f32; steps * width];
    for (at, value) in values.iter().enumerate() {
        placed[place(at / width, at % width, width)] = *value;
    }
    let mut buffer = gpu.buffer(placed.len() * 2, true).unwrap();
    let to = buffer.bytes().as_chunks_mut::<8>().0;
    for (from, to) in placed.as_chunks::<4>().0.iter().zip(to) {
        // SAFETY: F16C was checked by `gpu`; `to` has eight bytes.
        unsafe { store_half4(from, to.as_mut_ptr()) };
    }
    buffer
}

fn from_half(h: u16) -> f64 {
    let (sign, exponent, fraction) = (h >> 15, h >> 10 & 31, f64::from(h & 1023));
    let size = match exponent {
        0 => fraction / 1024.0 * 2f64.powi(-14),
        _ => (1.0 + fraction / 1024.0) * 2f64.powi(i32::from(exponent) - 15),
    };
    if sign == 1 {
        -size
    } else {
        size
    }
}

/// Run one shader; the last buffer is the output, in half precision.
fn run(gpu: &mut Gpu, code: &[u8], parts: &[Buffer], immediate: [u32; 4], groups: [u32; 2]) {
    let shader = gpu.shader(code).unwrap();
    let parts: Vec<(Buffer, usize)> = parts.iter().map(|b| (*b, 0)).collect();
    let work = Dispatch {
        shader,
        bindings: gpu.bind(&parts).unwrap(),
        immediate,
        groups: [groups[0], groups[1], 1],
    };
    gpu.run(&[&[work]]).unwrap();
}

fn check(
    out: &mut Buffer,
    width: usize,
    steps: usize,
    slack: f64,
    want: impl Fn(usize, usize) -> f64,
) {
    let out = out.halves();
    for step in 0..steps {
        for c in 0..width {
            let (got, want) = (from_half(out[place(step, c, width)]), want(step, c));
            assert!(
                (got - want).abs() < slack,
                "step {step}, value {c}: {got} != {want}"
            );
        }
    }
}

fn swish(x: f64) -> f64 {
    x / (1.0 + (-x).exp())
}

#[test]
fn products_match_their_definition() {
    let Some(mut gpu) = gpu() else { return };
    let (steps, inner, columns) = (11, 256, 128);
    let x = noise(steps * inner, 1);
    let bytes: Vec<u8> = noise(inner * columns, 2)
        .iter()
        .map(|v| (v * 127.0 + 128.0) as u8)
        .collect();
    let bias = noise(columns, 3);
    // Two groups of columns with their own scale and zero point.
    let tables = [(0.01f64, 120.0f64), (0.002, 131.0)];
    let scale: Vec<f32> = tables
        .iter()
        .flat_map(|(s, z)| [(s * 128.0) as f32, (z / 128.0) as f32])
        .collect();
    let mut weights = gpu.buffer(inner * columns, true).unwrap();
    for (at, byte) in bytes.iter().enumerate() {
        let (row, column) = (at / columns, at % columns);
        weights.bytes()[weight_place(row, column, inner)] = *byte;
    }
    let sum = |step: usize, c: usize| {
        let (s, z) = tables[c / 64];
        let term =
            |i: usize| f64::from(x[step * inner + i]) * (f64::from(bytes[i * columns + c]) - z) * s;
        (0..inner).map(term).sum::<f64>() + f64::from(bias[c])
    };
    // Sums of up to about 10 in half precision are off by up to 2^-8 after each of the 64 steps
    // of a block; those errors add up like a random walk, and the scale is 1.28 at most.
    let slack = 1.28 * 8.0 * 2f64.powi(-8) * 2.0;
    let input = halves(&mut gpu, &x, inner);
    let (scale, bias) = (floats(&mut gpu, &scale), floats(&mut gpu, &bias));
    let mut out = gpu.buffer(16 * columns * 2, true).unwrap();
    let parts = [input, weights, scale, bias, out];
    let (immediate, groups) = (
        [inner as u32 / 4, columns as u32, 0, 0],
        [2, columns as u32 / 64],
    );
    run(&mut gpu, spirv!("product"), &parts, immediate, groups);
    check(&mut out, columns, steps, slack, sum);
    run(&mut gpu, spirv!("product_swish"), &parts, immediate, groups);
    check(&mut out, columns, steps, slack, |t, c| swish(sum(t, c)));
    run(&mut gpu, spirv!("product_relu"), &parts, immediate, groups);
    check(&mut out, columns, steps, slack, |t, c| sum(t, c).max(0.0));
}

#[test]
fn normalisation_matches_its_definition() {
    let Some(mut gpu) = gpu() else { return };
    let (steps, width) = (9, 1024);
    // Large values, and in every second step values so small that the epsilon matters.
    let size = |at: usize| {
        if (at / width).is_multiple_of(2) {
            50.0
        } else {
            0.004
        }
    };
    let x = noise(steps * width, 4);
    let x: Vec<f32> = x
        .iter()
        .enumerate()
        .map(|(at, v)| (v + 0.1) * size(at))
        .collect();
    let (gain, shift) = (noise(width, 5), noise(width, 6));
    let mut placed = vec![0.0; 16 * width];
    for (at, value) in x.iter().enumerate() {
        placed[place(at / width, at % width, width)] = *value;
    }
    let mut out = gpu.buffer(16 * width * 2, true).unwrap();
    let parts = [&placed, &gain, &shift].map(|v| floats(&mut gpu, v));
    let parts = [parts[0], parts[1], parts[2], out];
    run(&mut gpu, spirv!("norm"), &parts, [0; 4], [steps as u32, 1]);
    check(&mut out, width, steps, 0.01, |t, c| {
        let row: Vec<f64> = x[t * width..][..width]
            .iter()
            .map(|v| f64::from(*v))
            .collect();
        let mean = row.iter().sum::<f64>() / 1024.0;
        let variance = row.iter().map(|v| (v - mean).powi(2)).sum::<f64>() / 1024.0;
        (row[c] - mean) / (variance + 1e-5).sqrt() * f64::from(gain[c]) + f64::from(shift[c])
    });
}

#[test]
fn attention_matches_its_definition() {
    let Some(mut gpu) = gpu() else { return };
    let (steps, width, head) = (70, 1024, 128);
    let qkv: Vec<f32> = noise(steps * 3 * width, 7)
        .iter()
        .map(|v| v * 3.0)
        .collect();
    let rows = 2 * steps;
    let centre = steps - 1;
    let positions = noise(rows * width, 8);
    let lean = noise(2 * width, 9);
    let mut out = gpu
        .buffer(steps.next_multiple_of(8) * width * 2, true)
        .unwrap();
    let parts = [
        halves(&mut gpu, &qkv, 3 * width),
        halves(&mut gpu, &positions, width),
        floats(&mut gpu, &lean),
        out,
    ];
    let immediate = [steps as u32, centre as u32, 0, 0];
    run(
        &mut gpu,
        spirv!("attention"),
        &parts,
        immediate,
        [steps as u32, 8],
    );
    let of = |v: &[f32], at: usize| f64::from(v[at]);
    let share = |t: usize, h: usize| {
        let score = |s: usize| {
            let term = |c: usize| {
                let q = of(&qkv, t * 3 * width + c);
                let k = of(&qkv, (s * 3 + 1) * width + c);
                let p = of(&positions, (centre + t - s) * width + c);
                (q + of(&lean, c)) * k + (q + of(&lean, width + c)) * p
            };
            (h * head..(h + 1) * head).map(term).sum::<f64>() / 128f64.sqrt()
        };
        let scores: Vec<f64> = (0..steps).map(score).collect();
        let most = scores.iter().copied().fold(f64::MIN, f64::max);
        let e: Vec<f64> = scores.iter().map(|s| (s - most).exp()).collect();
        let total: f64 = e.iter().sum();
        e.into_iter().map(|e| e / total).collect::<Vec<f64>>()
    };
    // Some steps, all heads: the plain definition is slow.
    let some = [0, 1, 7, 8, 63, 64, 69];
    let shares: Vec<Vec<Vec<f64>>> = some
        .iter()
        .map(|t| (0..8).map(|h| share(*t, h)).collect())
        .collect();
    let got = out.halves();
    for (t, shares) in some.iter().zip(&shares) {
        for c in 0..width {
            let value = |s: usize| of(&qkv, (s * 3 + 2) * width + c);
            let want: f64 = shares[c / head]
                .iter()
                .enumerate()
                .map(|(s, a)| a * value(s))
                .sum();
            let got = from_half(got[place(*t, c, width)]);
            assert!(
                (got - want).abs() < 0.02,
                "step {t}, channel {c}: {got} != {want}"
            );
        }
    }
}

#[test]
fn the_gated_convolution_matches_its_definition() {
    let Some(mut gpu) = gpu() else { return };
    let (steps, width) = (13, 1024);
    let x: Vec<f32> = noise(steps * 2 * width, 10)
        .iter()
        .map(|v| v * 4.0)
        .collect();
    let taps = noise(width * 10, 11);
    let mut out = gpu.buffer(16 * width * 2, true).unwrap();
    let parts = [
        halves(&mut gpu, &x, 2 * width),
        floats(&mut gpu, &taps),
        out,
    ];
    run(
        &mut gpu,
        spirv!("conv"),
        &parts,
        [steps as u32, 0, 0, 0],
        [2, 16],
    );
    check(&mut out, width, steps, 0.02, |t, c| {
        let gated = |s: usize| {
            let gate = f64::from(x[s * 2 * width + width + c]);
            f64::from(x[s * 2 * width + c]) / (1.0 + (-gate).exp())
        };
        let near = (0..9).filter(|k| (4..steps + 4).contains(&(t + k)));
        let sum: f64 = near
            .map(|k| f64::from(taps[c * 10 + k]) * gated(t + k - 4))
            .sum();
        swish(sum + f64::from(taps[c * 10 + 9]))
    });
}

/// A 3 x 3 convolution with stride 2 of one plane, `[step][band]`.
fn halved(
    x: &dyn Fn(usize, usize) -> f64,
    size: (usize, usize),
    taps: &[f32],
    at: (usize, usize),
) -> f64 {
    let mut sum = f64::from(taps[9]);
    for (tap, weight) in taps[..9].iter().enumerate() {
        let step = (2 * at.0 + tap / 3).wrapping_sub(1);
        let band = (2 * at.1 + tap % 3).wrapping_sub(1);
        if step < size.0 && band < size.1 {
            sum += x(step, band) * f64::from(*weight);
        }
    }
    sum
}

#[test]
fn the_front_matches_its_definition() {
    let Some(mut gpu) = gpu() else { return };
    let (frames, channels) = (21usize, 256usize);
    let x = noise(frames * 128, 12);
    let (first, second) = (noise(channels * 10, 13), noise(channels * 10, 14));
    let (half, quarter) = (frames.div_ceil(2), frames.div_ceil(2).div_ceil(2));
    let mut out = gpu.buffer(quarter * 32 * channels * 2, true).unwrap();
    let parts = [&x, &first, &second].map(|v| floats(&mut gpu, v));
    let parts = [parts[0], parts[1], parts[2], out];
    let groups = [quarter as u32 * 4, 4];
    run(
        &mut gpu,
        spirv!("first"),
        &parts,
        [frames as u32, 0, 0, 0],
        groups,
    );
    // A few channels: the nested definition is slow.
    let got: Vec<u16> = out.halves().to_vec();
    for c in [0, 5, 64, 255] {
        let (first, second) = (&first[c * 10..][..10], &second[c * 10..][..10]);
        let input = |s: usize, b: usize| f64::from(x[s * 128 + b]);
        let inner = |s: usize, b: usize| halved(&input, (frames, 128), first, (s, b)).max(0.0);
        for position in 0..quarter * 32 {
            let want = halved(&inner, (half, 64), second, (position / 32, position % 32));
            let got = from_half(got[place(position, c, channels)]);
            assert!(
                (got - want).abs() < 0.02,
                "position {position}: {got} != {want}"
            );
        }
    }

    // The next halving, on those values, and the rows of 4096.
    let y = noise(quarter * 32 * channels, 15);
    let eighth = quarter.div_ceil(2);
    let mut out = gpu.buffer(eighth * 16 * channels * 2, true).unwrap();
    let parts = [
        halves(&mut gpu, &y, channels),
        floats(&mut gpu, &second),
        out,
    ];
    let groups = [eighth as u32 * 2, 4];
    run(
        &mut gpu,
        spirv!("halve"),
        &parts,
        [quarter as u32, 32, 0, 0],
        groups,
    );
    let want = |position: usize, c: usize| {
        let input = |s: usize, b: usize| f64::from(y[(s * 32 + b) * channels + c]);
        halved(
            &input,
            (quarter, 32),
            &second[c * 10..][..10],
            (position / 16, position % 16),
        )
    };
    check(&mut out, channels, eighth * 16, 0.02, want);
    let mut rows = gpu
        .buffer(eighth.next_multiple_of(8) * 4096 * 2, true)
        .unwrap();
    run(
        &mut gpu,
        spirv!("flatten"),
        &[out, rows],
        [0; 4],
        [eighth as u32, 4],
    );
    check(&mut rows, 4096, eighth, 0.02, |step, value| {
        want(step * 16 + value % 16, value / 16)
    });
}

#[test]
fn dispatches_see_what_those_before_them_wrote_within_and_across_jobs() {
    let Some(mut gpu) = gpu() else { return };
    let (steps, width, turns) = (16, 128, 9);
    let x = noise(steps * width, 16);
    // Every product moves the values one column to the left.
    let mut weights = gpu.buffer(width * width, true).unwrap();
    for at in 0..width * width {
        let (row, column) = (at / width, at % width);
        let one = row == (column + 1) % width;
        weights.bytes()[weight_place(row, column, width)] = 128 + u8::from(one);
    }
    let scale = floats(&mut gpu, &[128.0, 1.0, 128.0, 1.0]);
    let bias = floats(&mut gpu, &[0.0; 128]);
    let there = halves(&mut gpu, &x, width);
    let mut back = gpu.buffer(steps * width * 2, true).unwrap();
    let shader = gpu.shader(spirv!("product")).unwrap();
    let ways = [[there, back], [back, there]].map(|[from, to]| {
        let parts = [from, weights, scale, bias, to].map(|b| (b, 0));
        gpu.bind(&parts).unwrap()
    });
    let work: Vec<Dispatch> = (0..turns)
        .map(|turn| Dispatch {
            shader,
            bindings: ways[turn % 2],
            immediate: [width as u32 / 4, width as u32, 0, 0],
            groups: [steps as u32 / 8, width as u32 / 64, 1],
        })
        .collect();
    gpu.run(&[&work[..2], &work[2..3], &work[3..]]).unwrap();
    check(&mut back, width, steps, 1e-3, |t, c| {
        f64::from(x[t * width + (c + turns) % width])
    });
}

/// The instructions of a SPIR-V module, each with its operation code first.
fn instructions(code: &[u8]) -> Vec<Vec<u32>> {
    let words = code.as_chunks::<4>().0.iter();
    let words: Vec<u32> = words.map(|w| u32::from_le_bytes(*w)).collect();
    let mut rest = &words[5..];
    let mut all = Vec::new();
    while let Some(first) = rest.first() {
        let (one, after) = rest.split_at((first >> 16) as usize);
        let mut one = one.to_vec();
        one[0] &= 0xffff;
        all.push(one);
        rest = after;
    }
    all
}

/// What the validation layer would complain about, checked without a GPU: a capability the
/// device is not opened with, and a layout on arrays in workgroup memory.
#[test]
fn shaders_ask_for_nothing_the_device_was_not_opened_with() {
    let shaders = [
        spirv!("product").as_slice(),
        spirv!("product_swish"),
        spirv!("product_wide"),
        spirv!("product_add"),
        spirv!("product_relu"),
        spirv!("norm"),
        spirv!("norm_wide"),
        spirv!("attention"),
        spirv!("conv"),
        spirv!("first"),
        spirv!("halve"),
        spirv!("flatten"),
        spirv!("spin"),
    ];
    // Shader, Float16, Int8, StorageBuffer16BitAccess, UniformAndStorageBuffer16BitAccess
    let enabled = [1, 9, 39, 4433, 4434];
    let mut workgroup_arrays = 0;
    for shader in shaders {
        let all = instructions(shader);
        let of = |code: u32| all.iter().filter(move |i| i[0] == code);
        for capability in of(17) {
            assert!(
                enabled.contains(&capability[1]),
                "capability {}",
                capability[1]
            );
        }
        for pointer in of(32).filter(|p| p[2] == 4) {
            workgroup_arrays += of(28).filter(|array| array[1] == pointer[3]).count();
            let stride = of(71).any(|d| d[1] == pointer[3] && d[2] == 6);
            assert!(!stride, "a workgroup array has a stride");
        }
    }
    assert!(
        workgroup_arrays >= 4,
        "norm and attention use workgroup arrays"
    );
}
