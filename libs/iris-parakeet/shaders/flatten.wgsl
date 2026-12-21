enable f16;
// The 16 bands of 256 channels of every step become one row of 4096 values, channel by channel.

// Position = step * 16 + band; [position / 8][channel / 4][position % 8][channel % 4]
@group(0) @binding(0) var<storage, read> x: array<f16>;
// [step / 8][value / 4][step % 8][value % 4], value = channel * 16 + band
@group(0) @binding(1) var<storage, read_write> out: array<f16>;

// One workgroup per step and 64 channels.
@compute @workgroup_size(64)
fn main(@builtin(workgroup_id) group: vec3<u32>, @builtin(local_invocation_index) lane: u32) {
    let step = group.x;
    let channel = group.y * 64u + lane;
    for (var band = 0u; band < 16u; band++) {
        let position = step * 16u + band;
        let source = (position / 8u) * 2048u + (channel / 4u) * 32u + (position % 8u) * 4u + channel % 4u;
        let value = channel * 16u + band;
        let to = (step / 8u) * 32768u + (value / 4u) * 32u + (step % 8u) * 4u + value % 4u;
        out[to] = x[source];
    }
}
