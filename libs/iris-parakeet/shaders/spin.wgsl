enable f16;
// Work without a result, for one lane: it keeps the GPU from slowing its clock down.

struct Push {
    turns: u32,
}
var<immediate> push: Push;

@group(0) @binding(0) var<storage, read_write> out: array<u32>;

@compute @workgroup_size(1)
fn main() {
    var x = out[0];
    for (var i = 0u; i < push.turns; i++) {
        x = x * 1664525u + 1013904223u;
    }
    out[0] = x;
}
