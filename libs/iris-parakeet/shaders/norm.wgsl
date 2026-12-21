enable f16;
// Layer normalisation of one time step (1024 channels) per workgroup.

const FOURS: u32 = 256u;

// [step / 8][channel / 4][step % 8], four channels each.
@group(0) @binding(0) var<storage, read> x: array<vec4<f32>>;
@group(0) @binding(1) var<storage, read> gain: array<vec4<f32>>;
@group(0) @binding(2) var<storage, read> shift: array<vec4<f32>>;
@group(0) @binding(3) var<storage, read_write> out: array<vec4<Out>>;

var<workgroup> sums: array<vec2<f32>, 64>;

@compute @workgroup_size(64)
fn main(@builtin(workgroup_id) group: vec3<u32>, @builtin(local_invocation_index) lane: u32) {
    let step = (group.x / 8u) * FOURS * 8u + group.x % 8u;
    // Read everything first: `out` may be the same memory as `x`.
    var v: array<vec4<f32>, 4>;
    var sum = vec2<f32>();
    for (var i = 0u; i < 4u; i++) {
        v[i] = x[step + (lane * 4u + i) * 8u];
        sum += vec2(dot(v[i], vec4(1.0)), dot(v[i], v[i]));
    }
    sums[lane] = sum;
    workgroupBarrier();
    var total = vec2<f32>();
    for (var i = 0u; i < 64u; i++) {
        total += sums[i];
    }
    let mean = total.x / 1024.0;
    let scale = inverseSqrt(total.y / 1024.0 - mean * mean + 1e-5);
    for (var i = 0u; i < 4u; i++) {
        let c = lane * 4u + i;
        out[step + c * 8u] = vec4<Out>((v[i] - mean) * scale * gain[c] + shift[c]);
    }
}
