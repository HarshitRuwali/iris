//! From phonemes to timing and melody: how many frames each token lasts, the pitch and energy
//! curves, and the per-token content features.

use crate::bert::Bert;
use crate::lstm::Lstm;
use crate::parts::{layer_norm, After, Block, Grid, Product, Result, Scale, Style};
use iris_kernels::onnx::{Tensor, Weights};
use iris_kernels::pool::Pool;

const EPS: f32 = 1e-5;

/// Tokens to a per-token feature the decoder speaks from.
pub struct TextEncoder {
    table: Tensor,
    layers: Vec<(Product, Scale)>,
    lstm: Lstm,
}

impl TextEncoder {
    pub fn load(w: &Weights) -> Result<Self> {
        let layers = (0..3)
            .map(|i| {
                let conv = Product::conv_node(w, &format!("/text_encoder/cnn.{i}/cnn.{i}.0/Conv"))?;
                let norm = Scale {
                    gain: w
                        .named(&format!("kmodel.text_encoder.cnn.{i}.1.gamma"))?
                        .data,
                    shift: w
                        .named(&format!("kmodel.text_encoder.cnn.{i}.1.beta"))?
                        .data,
                };
                Ok((conv, norm))
            })
            .collect::<Result<_>>()?;
        Ok(Self {
            table: w.named("kmodel.text_encoder.embedding.weight")?,
            layers,
            lstm: Lstm::node(w, "/text_encoder/lstm/LSTM")?,
        })
    }

    pub fn run(&self, pool: &mut Pool, tokens: &[usize]) -> Grid {
        let width = self.table.dims[1];
        let mut x = Grid::new(tokens.len(), width);
        for (step, token) in tokens.iter().enumerate() {
            x.row_mut(step)[..width].copy_from_slice(&self.table.data[token * width..][..width]);
        }
        for (conv, norm) in &self.layers {
            x = conv.run(pool, &x, After::Nothing);
            layer_norm(&mut x, width, norm, EPS, 0.2);
        }
        self.lstm.run(pool, &x)
    }
}

/// The curves the decoder needs, two values per frame.
pub struct Curves {
    pub pitch: Vec<f32>,
    pub energy: Vec<f32>,
}

/// Three residual blocks (the middle one doubles the rate) and a projection to one value.
struct Curve {
    blocks: Vec<Block>,
    out: Product,
}

impl Curve {
    fn load(w: &Weights, name: &str) -> Result<Self> {
        Ok(Self {
            blocks: (0..3)
                .map(|i| Block::node(w, &format!("/{name}.{i}")))
                .collect::<Result<_>>()?,
            out: Product::conv_node(w, &format!("/{name}_proj/Conv"))?,
        })
    }

    fn run(&self, pool: &mut Pool, x: &Grid, style: &[f32]) -> Vec<f32> {
        let mut made: Option<Grid> = None;
        for block in &self.blocks {
            made = Some(block.run(pool, made.as_ref().unwrap_or(x), style));
        }
        let y = self
            .out
            .run(pool, made.as_ref().unwrap_or(x), After::Nothing);
        (0..y.steps).map(|step| y.row(step)[0]).collect()
    }
}

pub struct Prosody {
    pub bert: Bert,
    narrow: Product,
    layers: Vec<(Lstm, Style)>,
    timing: Lstm,
    durations: Product,
    frames: Lstm,
    pitch: Curve,
    energy: Curve,
}

impl Prosody {
    pub fn load(w: &Weights) -> Result<Self> {
        let layers = [0, 2, 4]
            .iter()
            .map(|i| {
                let norm = format!("/text_encoder/lstms.{}/fc/Gemm", i + 1);
                Ok((
                    Lstm::node(w, &format!("/text_encoder/lstms.{i}/LSTM"))?,
                    Style::node(w, &norm)?,
                ))
            })
            .collect::<Result<_>>()?;
        Ok(Self {
            bert: Bert::load(w)?,
            narrow: Product::linear_node(w, "/bert_encoder")?,
            layers,
            timing: Lstm::node(w, "/lstm/LSTM")?,
            durations: Product::linear_node(w, "/duration_proj/linear_layer")?,
            frames: Lstm::node(w, "/shared/LSTM")?,
            pitch: Curve::load(w, "F0")?,
            energy: Curve::load(w, "N")?,
        })
    }

    /// The frames each token lasts, and the per-token features [`Prosody::curves`] starts from.
    pub fn timing(
        &self,
        pool: &mut Pool,
        tokens: &[usize],
        style: &[f32],
        speed: f32,
    ) -> (Vec<usize>, Grid) {
        let x = self.bert.run(pool, tokens);
        let mut x = self.narrow.run(pool, &x, After::Nothing).beside(style);
        for (lstm, norm) in &self.layers {
            let mut y = lstm.run(pool, &x);
            let width = y.width;
            layer_norm(&mut y, width, &norm.at(style), EPS, 1.0);
            x = y.beside(style);
        }
        let y = self.timing.run(pool, &x);
        let y = self.durations.run(pool, &y, After::Nothing);
        let bins = self.durations.cols();
        let counts = (0..y.steps)
            .map(|step| {
                let row = &y.row(step)[..bins];
                let frames: f32 = row.iter().map(|v| 1.0 / (1.0 + (-v).exp())).sum();
                (frames / speed).round_ties_even().max(1.0) as usize
            })
            .collect();
        (counts, x)
    }

    pub fn curves(
        &self,
        pool: &mut Pool,
        features: &Grid,
        counts: &[usize],
        style: &[f32],
    ) -> Curves {
        let x = self.frames.run(pool, &features.repeat(counts));
        Curves {
            pitch: self.pitch.run(pool, &x, style),
            energy: self.energy.run(pool, &x, style),
        }
    }
}
