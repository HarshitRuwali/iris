enable f16;
// Self-attention with relative positions: one time step of one head per workgroup.
//
// score(t, s) = ((q[t] + u) . k[s] + (q[t] + v) . p[t - s]) / sqrt(128)

struct Push {
    steps: u32,
    // Row of the position table that stands for a distance of zero.
    centre: u32,
}
var<immediate> push: Push;

// Queries, keys and values side by side: [step / 8][channel / 4][step % 8], four channels each.
@group(0) @binding(0) var<storage, read> qkv: array<vec4<f16>>;
// Projected positions: [row / 8][channel / 4][row % 8], four channels each.
@group(0) @binding(1) var<storage, read> positions: array<vec4<f16>>;
// u for all heads, then v.
@group(0) @binding(2) var<storage, read> lean: array<vec4<f32>>;
@group(0) @binding(3) var<storage, read_write> out: array<vec2<f16>>;

const MAX_STEPS: u32 = 768u;
// Channels of one head, in fours.
const HEAD: u32 = 32u;
// Channels of all heads, in fours.
const WIDTH: u32 = 256u;

var<workgroup> weight: array<f32, MAX_STEPS>;
var<workgroup> part: array<f32, 64>;

fn place(step: u32, fours: u32, width: u32) -> u32 {
    return ((step / 8u) * width + fours) * 8u + step % 8u;
}

@compute @workgroup_size(64)
fn main(@builtin(workgroup_id) group: vec3<u32>, @builtin(local_invocation_index) lane: u32) {
    let step = group.x;
    let head = group.y * HEAD;
    var most = -1e30;
    for (var s = lane; s < push.steps; s += 64u) {
        var sum = 0.0;
        let row = push.centre + step - s;
        for (var j = 0u; j < HEAD; j++) {
            let c = head + j;
            let q = vec4<f32>(qkv[place(step, c, 3u * WIDTH)]);
            let k = vec4<f32>(qkv[place(s, WIDTH + c, 3u * WIDTH)]);
            let p = vec4<f32>(positions[place(row, c, WIDTH)]);
            sum += dot(q + lean[c], k) + dot(q + lean[WIDTH + c], p);
        }
        sum *= 0.08838834764831845; // 1 / sqrt(128)
        weight[s] = sum;
        most = max(most, sum);
    }
    part[lane] = most;
    workgroupBarrier();
    for (var i = 0u; i < 64u; i++) {
        most = max(most, part[i]);
    }
    workgroupBarrier();
    var total = 0.0;
    for (var s = lane; s < push.steps; s += 64u) {
        let share = exp(weight[s] - most);
        weight[s] = share;
        total += share;
    }
    part[lane] = total;
    workgroupBarrier();
    total = 0.0;
    for (var i = 0u; i < 64u; i++) {
        total += part[i];
    }
    // Each lane makes two of the head's channels.
    let c = head + lane / 2u;
    var sum = vec2<f32>();
    for (var s = 0u; s < push.steps; s++) {
        let v = vec4<f32>(qkv[place(s, 2u * WIDTH + c, 3u * WIDTH)]);
        sum += weight[s] * select(v.xy, v.zw, lane % 2u == 1u);
    }
    out[place(step, c, WIDTH) * 2u + lane % 2u] = vec2<f16>(sum / total);
}
