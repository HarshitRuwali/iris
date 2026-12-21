enable f16;
// The first two convolutions of the front in one: 3 x 3 with stride 2 from one channel to 256,
// ReLU, then 3 x 3 with stride 2 of every channel by itself. Computing the first where it is
// needed costs some repeated work and saves a buffer of 100 MB for a long clip.
// One workgroup makes 64 channels of eight neighbouring bands.

struct Push {
    frames: u32,
}
var<immediate> push: Push;

const BANDS: u32 = 128u;
// Bands after the first and after the second convolution.
const HALF: u32 = BANDS / 2u;
const QUARTER: u32 = BANDS / 4u;

// [frame][band]
@group(0) @binding(0) var<storage, read> x: array<f32>;
// Nine taps and the bias of each channel, of the first and of the second convolution.
@group(0) @binding(1) var<storage, read> first: array<f32>;
@group(0) @binding(2) var<storage, read> second: array<f32>;
// Position = step * 32 + band; [position / 8][channel / 4][position % 8][channel % 4]
@group(0) @binding(3) var<storage, read_write> out: array<f16>;

// Output of the first convolution. Positions below zero wrap around to huge numbers.
fn inner(channel: u32, step: u32, band: u32) -> f32 {
    var y = first[channel * 10u + 9u];
    for (var tap = 0u; tap < 9u; tap++) {
        let frame = 2u * step + tap / 3u - 1u;
        let bin = 2u * band + tap % 3u - 1u;
        if frame < push.frames && bin < BANDS {
            y += x[frame * BANDS + bin] * first[channel * 10u + tap];
        }
    }
    return max(y, 0.0);
}

@compute @workgroup_size(64)
fn main(@builtin(workgroup_id) group: vec3<u32>, @builtin(local_invocation_index) lane: u32) {
    let channel = group.y * 64u + lane;
    let steps = (push.frames + 1u) / 2u;
    let at = group.x * 2048u + (channel / 4u) * 32u + channel % 4u;
    for (var i = 0u; i < 8u; i++) {
        let position = group.x * 8u + i;
        var y = second[channel * 10u + 9u];
        for (var tap = 0u; tap < 9u; tap++) {
            let step = 2u * (position / QUARTER) + tap / 3u - 1u;
            let band = 2u * (position % QUARTER) + tap % 3u - 1u;
            if step < steps && band < HALF {
                y += inner(channel, step, band) * second[channel * 10u + tap];
            }
        }
        out[at + i * 4u] = f16(y);
    }
}
