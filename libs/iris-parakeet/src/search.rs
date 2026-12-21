//! From encoder steps to tokens: the prediction network, the joiner, and a greedy search with
//! boosted hotwords, which is what sherpa-onnx's beam search does with one active path.

use crate::encoder::{quantisation, OUTPUTS};
use crate::hotwords::Hotwords;
use iris_kernels::bytes::Bytes;
use iris_kernels::math;
use iris_kernels::onnx::Weights;
use std::arch::x86_64::{_mm256_fmadd_ps, _mm256_loadu_ps, _mm256_mul_ps, _mm256_storeu_ps};

/// Size of the prediction network and of the joiner.
const HIDDEN: usize = OUTPUTS;
/// Tokens of the vocabulary; the one after them says "nothing here".
pub const BLANK: usize = 1024;
/// A token that is not counted as one.
const UNKNOWN: usize = 0;
/// Most tokens one encoder step may produce.
const PER_STEP: usize = 10;

/// A linear layer with byte weights, applied to one vector at a time.
struct Linear {
    weights: Bytes,
    bias: Vec<f32>,
}

impl Linear {
    /// The weights called `name` in the file, `[input][output]`.
    fn new(w: &Weights, name: &str, bias: &[f32]) -> Result<Self, String> {
        let (dims, bytes) = w.bytes(name)?;
        let [.., inputs, outputs] = dims[..] else {
            return Err(format!("{name} is not a matrix"));
        };
        let (scale, zero) = quantisation(w, name)?;
        if zero != 0.0 || bias.len() != outputs {
            return Err(format!("{name} is not quantised the way this engine needs"));
        }
        let at = |i: usize, o: usize| bytes[i * outputs + o].cast_signed();
        let weights = Bytes::new(inputs, outputs, scale, at);
        let mut bias = bias.to_vec();
        bias.resize(weights.width(), 0.0);
        Ok(Self { weights, bias })
    }

    fn node(w: &Weights, name: &str) -> Result<Self, String> {
        let bias = w.of(&format!("{name}/Add"), 0)?;
        Self::new(w, w.input(&format!("{name}/MatMul_quant"), 1)?, &bias.data)
    }

    fn run(&self, x: &[f32], out: &mut [f32]) {
        out.copy_from_slice(&self.bias);
        self.add(x, out);
    }

    fn add(&self, x: &[f32], out: &mut [f32]) {
        // SAFETY: AVX2 was checked when the recogniser was loaded.
        unsafe { self.weights.add_product(x, out) };
    }
}

/// One layer of the prediction network, stepped one token at a time.
struct Cell {
    /// Gates (input, output, forget, candidate) from the input and from the state.
    input: Linear,
    state: Linear,
}

impl Cell {
    fn load(w: &Weights, node: &str) -> Result<Self, String> {
        let gates = 4 * HIDDEN;
        let bias = w.of(node, 3)?.data;
        let bias: Vec<f32> = (0..gates).map(|g| bias[g] + bias[gates + g]).collect();
        Ok(Self {
            input: Linear::new(w, w.input(node, 1)?, &bias)?,
            state: Linear::new(w, w.input(node, 2)?, &vec![0.0; gates])?,
        })
    }

    fn step(&self, x: &[f32], memory: &mut Memory, gates: &mut [f32]) {
        self.input.run(x, gates);
        self.state.add(&memory.state, gates);
        // SAFETY: AVX2 was checked when the recogniser was loaded.
        unsafe { advance(gates, memory) };
    }
}

#[derive(Clone)]
struct Memory {
    state: Vec<f32>,
    cell: Vec<f32>,
}

#[target_feature(enable = "avx2,fma")]
fn advance(gates: &[f32], memory: &mut Memory) {
    assert!(gates.len() == 4 * HIDDEN);
    assert!(memory.state.len() == HIDDEN && memory.cell.len() == HIDDEN);
    for k in (0..HIDDEN).step_by(8) {
        // SAFETY: `k + 8 <= HIDDEN`, and the lengths were checked above.
        unsafe {
            let gate = |g: usize| _mm256_loadu_ps(gates.as_ptr().add(g * HIDDEN + k));
            let (i, o) = (math::sigmoid(gate(0)), math::sigmoid(gate(1)));
            let (f, new) = (math::sigmoid(gate(2)), math::tanh(gate(3)));
            let old = _mm256_loadu_ps(memory.cell.as_ptr().add(k));
            let c = _mm256_fmadd_ps(f, old, _mm256_mul_ps(i, new));
            _mm256_storeu_ps(memory.cell.as_mut_ptr().add(k), c);
            let state = _mm256_mul_ps(o, math::tanh(c));
            _mm256_storeu_ps(memory.state.as_mut_ptr().add(k), state);
        }
    }
}

pub struct Search {
    /// One row a token, the blank last.
    table: Vec<f32>,
    cells: [Cell; 2],
    from_tokens: Linear,
    out: Linear,
}

impl Search {
    /// From the files of the prediction network and of the joiner.
    pub fn load(decoder: &Weights, joiner: &Weights) -> Result<Self, String> {
        let name = "prediction.embed.weight";
        let (scale, zero) = quantisation(decoder, &format!("{name}_quantized"))?;
        let mut table = decoder.named(&format!("{name}_quantized"))?.data;
        table.iter_mut().for_each(|v| *v = (*v - zero) * scale);
        if table.len() != (BLANK + 1) * HIDDEN {
            return Err("this is not the Parakeet Unified model".into());
        }
        Ok(Self {
            table,
            cells: [
                Cell::load(decoder, "/dec_rnn/lstm/LSTM_quant")?,
                Cell::load(decoder, "/dec_rnn/lstm/LSTM_1_quant")?,
            ],
            from_tokens: Linear::node(joiner, "/pred")?,
            out: Linear::node(joiner, "/joint_net/joint_net.2")?,
        })
    }

    /// The tokens of a clip from the encoder's output, [`OUTPUTS`] values a step.
    pub fn run(&self, x: &[f32], hotwords: &Hotwords) -> Vec<usize> {
        let zero = || Memory {
            state: vec![0.0; HIDDEN],
            cell: vec![0.0; HIDDEN],
        };
        let mut memories = [zero(), zero()];
        let mut gates = vec![0.0; 4 * HIDDEN];
        let mut told = vec![0.0; HIDDEN];
        let mut scores = vec![0.0; self.out.bias.len()];
        let (mut tokens, mut heard) = (Vec::new(), Vec::new());
        self.predict(BLANK, &mut memories, &mut gates, &mut told);
        for step in x.as_chunks::<OUTPUTS>().0 {
            for _ in 0..PER_STEP {
                let joined: Vec<f32> = step
                    .iter()
                    .zip(&told)
                    .map(|(a, b)| (a + b).max(0.0))
                    .collect();
                self.out.run(&joined, &mut scores);
                // The bonus is added to log probabilities, which differ from the scores by the
                // same amount for all tokens: the best one is the same.
                for token in hotwords.boosted(&heard) {
                    scores[*token] += hotwords.bonus;
                }
                let token = best(&scores[..=BLANK]);
                if token == BLANK || token == UNKNOWN {
                    break;
                }
                tokens.push(token);
                hotwords.advance(&mut heard, token);
                self.predict(token, &mut memories, &mut gates, &mut told);
            }
        }
        tokens
    }

    /// Feed one token to the prediction network; `out` gets its half of the joiner's input.
    fn predict(
        &self,
        token: usize,
        memories: &mut [Memory; 2],
        gates: &mut [f32],
        out: &mut [f32],
    ) {
        let [first, second] = memories;
        let word = &self.table[token * HIDDEN..][..HIDDEN];
        self.cells[0].step(word, first, gates);
        self.cells[1].step(&first.state, second, gates);
        self.from_tokens.run(&second.state, out);
    }
}

/// The first index with the largest value.
fn best(scores: &[f32]) -> usize {
    let mut best = 0;
    for (at, score) in scores.iter().enumerate() {
        if *score > scores[best] {
            best = at;
        }
    }
    best
}
