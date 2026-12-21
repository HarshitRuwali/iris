enable f16;
// Gated linear unit, depthwise convolution over 9 steps, swish: 64 channels, eight steps.

struct Push {
    steps: u32,
}
var<immediate> push: Push;

const CHANNELS: u32 = 1024u;

// [step / 8][channel / 4][step % 8][channel % 4], values then gates.
@group(0) @binding(0) var<storage, read> x: array<f16>;
// Nine taps and the bias of each channel.
@group(0) @binding(1) var<storage, read> taps: array<f32>;
@group(0) @binding(2) var<storage, read_write> out: array<f16>;

fn place(step: u32, channel: u32, width: u32) -> u32 {
    return (step / 8u) * width * 8u + (channel / 4u) * 32u + (step % 8u) * 4u + channel % 4u;
}

@compute @workgroup_size(64)
fn main(@builtin(workgroup_id) group: vec3<u32>, @builtin(local_invocation_index) lane: u32) {
    let channel = group.y * 64u + lane;
    var near: array<f32, 16>;
    for (var i = 0u; i < 16u; i++) {
        // Steps before the first wrap around to huge numbers.
        let step = group.x * 8u + i - 4u;
        near[i] = 0.0;
        if step < push.steps {
            let value = f32(x[place(step, channel, 2u * CHANNELS)]);
            let gate = f32(x[place(step, channel + CHANNELS, 2u * CHANNELS)]);
            near[i] = value / (1.0 + exp(-gate));
        }
    }
    for (var i = 0u; i < 8u; i++) {
        var y = taps[channel * 10u + 9u];
        for (var k = 0u; k < 9u; k++) {
            y += taps[channel * 10u + k] * near[i + k];
        }
        out[place(group.x * 8u + i, channel, CHANNELS)] = f16(y / (1.0 + exp(-y)));
    }
}
