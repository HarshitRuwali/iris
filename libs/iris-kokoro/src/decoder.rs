//! From content, pitch and energy per frame to the vocoder's input at twice the frame rate.

use crate::parts::{After, Block, Grid, Product, Result};
use crate::prosody::Curves;
use iris_kernels::onnx::{Tensor, Weights};
use iris_kernels::pool::Pool;

/// Three taps, stride 2: a curve at two values per frame to one per frame.
struct Halve {
    weight: Tensor,
    bias: f32,
}

impl Halve {
    fn node(w: &Weights, node: &str) -> Result<Self> {
        Ok(Self {
            weight: w.of(node, 1)?,
            bias: w.of(node, 2)?.data[0],
        })
    }

    fn run(&self, x: &[f32]) -> Vec<f32> {
        let at = |i: usize| x.get(i).copied().unwrap_or(0.0);
        let w = &self.weight.data;
        (0..x.len().div_ceil(2))
            .map(|t| {
                let before = if t == 0 { 0.0 } else { at(2 * t - 1) };
                before * w[0] + at(2 * t) * w[1] + at(2 * t + 1) * w[2] + self.bias
            })
            .collect()
    }
}

pub struct Decoder {
    pitch: Halve,
    energy: Halve,
    encode: Block,
    narrow: Product,
    blocks: Vec<Block>,
}

/// `first` channels of `a`, `second` of `b`, then one value of each curve.
fn join(parts: &[(&Grid, usize)], curves: [&[f32]; 2]) -> Grid {
    let channels: usize = parts.iter().map(|p| p.1).sum();
    let mut out = Grid::new(parts[0].0.steps, channels + 2);
    for (step, (pitch, energy)) in curves[0].iter().zip(curves[1]).enumerate() {
        let row = out.row_mut(step);
        let mut at = 0;
        for (grid, channels) in parts {
            row[at..at + channels].copy_from_slice(&grid.row(step)[..*channels]);
            at += channels;
        }
        row[at] = *pitch;
        row[at + 1] = *energy;
    }
    out
}

impl Decoder {
    pub fn load(w: &Weights) -> Result<Self> {
        Ok(Self {
            pitch: Halve::node(w, "/decoder/F0_conv/Conv")?,
            energy: Halve::node(w, "/decoder/N_conv/Conv")?,
            encode: Block::node(w, "/decoder/encode")?.halved(),
            narrow: Product::conv_node(w, "/decoder/asr_res/asr_res.0/Conv")?,
            blocks: (0..4)
                .map(|i| Ok(Block::node(w, &format!("/decoder/decode.{i}"))?.halved()))
                .collect::<Result<_>>()?,
        })
    }

    pub fn run(&self, pool: &mut Pool, content: &Grid, curves: &Curves, style: &[f32]) -> Grid {
        let pitch = self.pitch.run(&curves.pitch);
        let energy = self.energy.run(&curves.energy);
        let curves = [&pitch[..], &energy[..]];
        let x = join(&[(content, content.width)], curves);
        let mut x = self.encode.run(pool, &x, style);
        let narrow = self.narrow.run(pool, content, After::Nothing);
        for block in &self.blocks {
            let joined = join(&[(&x, x.width), (&narrow, narrow.width)], curves);
            x = block.run(pool, &joined, style);
        }
        x
    }
}
