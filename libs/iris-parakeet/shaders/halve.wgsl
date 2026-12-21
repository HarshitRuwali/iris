enable f16;
// A 3 x 3 convolution of every channel by itself with stride 2 over steps and bands.
// One workgroup makes 64 channels of eight neighbouring bands.

struct Push {
    // Steps and bands of the input.
    steps: u32,
    bands: u32,
}
var<immediate> push: Push;

// Position = step * bands + band; [position / 8][channel / 4][position % 8][channel % 4]
@group(0) @binding(0) var<storage, read> x: array<f16>;
// Nine taps and the bias of each channel.
@group(0) @binding(1) var<storage, read> taps: array<f32>;
@group(0) @binding(2) var<storage, read_write> out: array<f16>;

fn place(position: u32, channel: u32) -> u32 {
    return (position / 8u) * 2048u + (channel / 4u) * 32u + (position % 8u) * 4u + channel % 4u;
}

@compute @workgroup_size(64)
fn main(@builtin(workgroup_id) group: vec3<u32>, @builtin(local_invocation_index) lane: u32) {
    let channel = group.y * 64u + lane;
    let half = push.bands / 2u;
    for (var i = 0u; i < 8u; i++) {
        let position = group.x * 8u + i;
        let step = 2u * (position / half);
        let band = 2u * (position % half);
        var y = taps[channel * 10u + 9u];
        for (var tap = 0u; tap < 9u; tap++) {
            // Below zero wraps around to huge numbers.
            let s = step + tap / 3u - 1u;
            let b = band + tap % 3u - 1u;
            if s < push.steps && b < push.bands {
                y += f32(x[place(s * push.bands + b, channel)]) * taps[channel * 10u + tap];
            }
        }
        out[place(position, channel)] = f16(y);
    }
}
