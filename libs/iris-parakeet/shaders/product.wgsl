enable f16;
// out = x * w: activations of eight time steps at once against 64 columns of byte weights.
//
// Every lane of the wave owns one column, so all lanes need the same activations: they are read
// once into scalar registers, and each weight is read once per eight steps. One loop turn is 32
// multiply-adds in 16 packed half-precision instructions.
//
// Workgroups count the steps first (x), then the columns (y): neighbours share their weights,
// which then come from memory once and from the GPU's cache after that.

struct Push {
    // Weight rows, in fours.
    inner: u32,
    columns: u32,
}
var<immediate> push: Push;

// [step / 8][row / 4][step % 8], four rows each.
@group(0) @binding(0) var<storage, read> x: array<vec4<f16>>;
// [column / 64][row / 4][column % 64], four rows each.
@group(0) @binding(1) var<storage, read> w: array<u32>;
// Per 64 columns: weight scale times 128, zero point over 128.
@group(0) @binding(2) var<storage, read> scale: array<vec2<f32>>;
@group(0) @binding(3) var<storage, read> bias: array<f32>;
// [step / 8][column / 4][step % 8][column % 4]
@group(0) @binding(4) var<storage, read_write> out: array<Out>;

// What happens to the result: stored as it is, through swish or ReLU, or added to `out`.
const PLAIN: u32 = 0u;
const SWISH: u32 = 1u;
const ADD: u32 = 2u;
const RELU: u32 = 3u;

fn finish(sum: f32, factor: f32, offset: f32, at: u32) {
    let y = sum * factor + offset;
    if AFTER == SWISH {
        out[at] = Out(y / (1.0 + exp(-y)));
    } else if AFTER == ADD {
        out[at] = Out(f32(out[at]) + y);
    } else if AFTER == RELU {
        out[at] = Out(max(y, 0.0));
    } else {
        out[at] = Out(y);
    }
}

@compute @workgroup_size(64)
fn main(@builtin(workgroup_id) group: vec3<u32>, @builtin(local_invocation_index) lane: u32) {
    let factor = scale[group.y].x;
    let zero = vec4<f16>(f16(-scale[group.y].y));
    let unit = vec4<f16>(f16(1.0 / 128.0));
    var xi = group.x * push.inner * 8u;
    var wi = group.y * push.inner * 64u + lane;
    let end = xi + push.inner * 8u;

    var s0 = 0.0; var s1 = 0.0; var s2 = 0.0; var s3 = 0.0;
    var s4 = 0.0; var s5 = 0.0; var s6 = 0.0; var s7 = 0.0;
    while xi < end {
        // 128 rows in half precision, then on to single precision: the sums stay small, so
        // they neither overflow nor lose digits.
        var a0 = vec2<f16>(); var a1 = vec2<f16>(); var a2 = vec2<f16>(); var a3 = vec2<f16>();
        var a4 = vec2<f16>(); var a5 = vec2<f16>(); var a6 = vec2<f16>(); var a7 = vec2<f16>();
        for (var turn = 0u; turn < 32u; turn++) {
            let v = fma(vec4<f16>(unpack4xU8(w[wi])), unit, zero);
            let x0 = x[xi]; let x1 = x[xi + 1u]; let x2 = x[xi + 2u]; let x3 = x[xi + 3u];
            let x4 = x[xi + 4u]; let x5 = x[xi + 5u]; let x6 = x[xi + 6u]; let x7 = x[xi + 7u];
            a0 = fma(x0.zw, v.zw, fma(x0.xy, v.xy, a0));
            a1 = fma(x1.zw, v.zw, fma(x1.xy, v.xy, a1));
            a2 = fma(x2.zw, v.zw, fma(x2.xy, v.xy, a2));
            a3 = fma(x3.zw, v.zw, fma(x3.xy, v.xy, a3));
            a4 = fma(x4.zw, v.zw, fma(x4.xy, v.xy, a4));
            a5 = fma(x5.zw, v.zw, fma(x5.xy, v.xy, a5));
            a6 = fma(x6.zw, v.zw, fma(x6.xy, v.xy, a6));
            a7 = fma(x7.zw, v.zw, fma(x7.xy, v.xy, a7));
            xi += 8u;
            wi += 64u;
        }
        s0 += f32(a0.x) + f32(a0.y); s1 += f32(a1.x) + f32(a1.y);
        s2 += f32(a2.x) + f32(a2.y); s3 += f32(a3.x) + f32(a3.y);
        s4 += f32(a4.x) + f32(a4.y); s5 += f32(a5.x) + f32(a5.y);
        s6 += f32(a6.x) + f32(a6.y); s7 += f32(a7.x) + f32(a7.y);
    }

    let column = group.y * 64u + lane;
    let offset = bias[column];
    let at = group.x * push.columns * 8u + (column / 4u) * 32u + column % 4u;
    finish(s0, factor, offset, at);
    finish(s1, factor, offset, at + 4u);
    finish(s2, factor, offset, at + 8u);
    finish(s3, factor, offset, at + 12u);
    finish(s4, factor, offset, at + 16u);
    finish(s5, factor, offset, at + 20u);
    finish(s6, factor, offset, at + 24u);
    finish(s7, factor, offset, at + 28u);
}
