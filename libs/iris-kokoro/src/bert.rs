//! The phoneme encoder: a small ALBERT whose one layer is applied twelve times.

use crate::parts::{layer_norm, After, Grid, Product, Result, Scale};
use iris_kernels::buf::Shared;
use iris_kernels::math;
use iris_kernels::onnx::{Tensor, Weights};
use iris_kernels::pool::Pool;
use std::arch::x86_64::{
    __m256, _mm256_add_ps, _mm256_fmadd_ps, _mm256_loadu_ps, _mm256_set1_ps, _mm256_setzero_ps,
    _mm256_storeu_ps,
};

const LAYERS: usize = 12;
/// Channels of one attention head: eight registers.
const HEAD: usize = 64;
const EPS: f32 = 1e-12;

pub struct Bert {
    words: Tensor,
    /// Position embeddings with the (constant) token type embedding added.
    positions: Tensor,
    norm: Scale,
    widen: Product,
    query: Product,
    key: Product,
    value: Product,
    join: Product,
    attention_norm: Scale,
    up: Product,
    down: Product,
    output_norm: Scale,
}

fn norm(w: &Weights, name: &str) -> Result<Scale> {
    Ok(Scale {
        gain: w.named(&format!("{name}.weight"))?.data,
        shift: w.named(&format!("{name}.bias"))?.data,
    })
}

impl Bert {
    pub fn load(w: &Weights) -> Result<Self> {
        let layer = "/bert/encoder/albert_layer_groups.0/albert_layers.0";
        let norms = "kmodel.bert.encoder.albert_layer_groups.0.albert_layers.0";
        let part = |name: &str| Product::linear_node(w, &format!("{layer}/{name}"));
        let kinds = w.named("kmodel.bert.embeddings.token_type_embeddings.weight")?;
        let mut positions = w.named("kmodel.bert.embeddings.position_embeddings.weight")?;
        let width = positions.dims[1];
        for row in positions.data.chunks_exact_mut(width) {
            row.iter_mut().zip(&kinds.data).for_each(|(p, k)| *p += k);
        }
        Ok(Self {
            words: w.named("kmodel.bert.embeddings.word_embeddings.weight")?,
            positions,
            norm: norm(w, "kmodel.bert.embeddings.LayerNorm")?,
            widen: Product::linear_node(w, "/bert/encoder/embedding_hidden_mapping_in")?,
            query: part("attention/query")?,
            key: part("attention/key")?,
            value: part("attention/value")?,
            join: part("attention/dense")?,
            attention_norm: norm(w, &format!("{norms}.attention.LayerNorm"))?,
            up: part("ffn")?,
            down: part("ffn_output")?,
            output_norm: norm(w, &format!("{norms}.full_layer_layer_norm"))?,
        })
    }

    /// Token ids this model knows, and the longest sequence it takes.
    pub fn limits(&self) -> (usize, usize) {
        (self.words.dims[0], self.positions.dims[0])
    }

    pub fn run(&self, pool: &mut Pool, tokens: &[usize]) -> Grid {
        let width = self.words.dims[1];
        let mut x = Grid::new(tokens.len(), width);
        for (step, token) in tokens.iter().enumerate() {
            let word = &self.words.data[token * width..][..width];
            let position = &self.positions.data[step * width..][..width];
            let row = x.row_mut(step).iter_mut();
            row.zip(word)
                .zip(position)
                .for_each(|((x, w), p)| *x = w + p);
        }
        layer_norm(&mut x, width, &self.norm, EPS, 1.0);
        let mut x = self.widen.run(pool, &x, After::Nothing);
        let width = x.width;
        for _ in 0..LAYERS {
            let attended = self.attend(pool, &x);
            x = self.join.run(pool, &attended, After::Nothing).plus(&x);
            layer_norm(&mut x, width, &self.attention_norm, EPS, 1.0);
            let wide = self.up.run(pool, &x, After::Gelu);
            x = self.down.run(pool, &wide, After::Nothing).plus(&x);
            layer_norm(&mut x, width, &self.output_norm, EPS, 1.0);
        }
        x
    }

    fn attend(&self, pool: &mut Pool, x: &Grid) -> Grid {
        let q = self.query.run(pool, x, After::Nothing);
        let k = self.key.run(pool, x, After::Nothing);
        let v = self.value.run(pool, x, After::Nothing);
        let mut out = Grid::new(x.steps, x.width);
        let to = Shared::new(out.rows_mut());
        pool.run(x.width / HEAD, |head, _| {
            // SAFETY: each task writes the columns of its own head.
            unsafe { attend_head(&q, &k, &v, head * HEAD, to.get()) };
        });
        out
    }
}

type Head = [__m256; HEAD / 8];

#[inline]
#[target_feature(enable = "avx2,fma")]
fn load(row: &[f32], at: usize) -> Head {
    let row = &row[at..at + HEAD];
    let mut out = [_mm256_setzero_ps(); HEAD / 8];
    for (out, x) in out.iter_mut().zip(row.as_chunks::<8>().0.iter()) {
        // SAFETY: the chunk has eight elements.
        *out = unsafe { _mm256_loadu_ps(x.as_ptr()) };
    }
    out
}

/// Scaled dot-product attention of the head whose channels start at `at`.
#[target_feature(enable = "avx2,fma")]
unsafe fn attend_head(q: &Grid, k: &Grid, v: &Grid, at: usize, out: *mut f32) {
    let steps = q.steps;
    let mut scores = vec![0.0f32; steps.next_multiple_of(8)];
    let scale = 1.0 / (HEAD as f32).sqrt();
    for step in 0..steps {
        let query = load(q.row(step), at);
        for (other, score) in scores[..steps].iter_mut().enumerate() {
            let key = load(k.row(other), at);
            let mut sums = [_mm256_setzero_ps(); 2];
            for pair in 0..HEAD / 16 {
                sums[0] = _mm256_fmadd_ps(query[2 * pair], key[2 * pair], sums[0]);
                sums[1] = _mm256_fmadd_ps(query[2 * pair + 1], key[2 * pair + 1], sums[1]);
            }
            let mut lanes = [0.0f32; 8];
            // SAFETY: `lanes` has eight elements.
            unsafe { _mm256_storeu_ps(lanes.as_mut_ptr(), _mm256_add_ps(sums[0], sums[1])) };
            *score = lanes.iter().sum::<f32>() * scale;
        }
        let most = scores[..steps].iter().copied().fold(f32::MIN, f32::max);
        scores[..steps].iter_mut().for_each(|s| *s -= most);
        let raw = scores.clone();
        math::map(&raw, &mut scores, |x| math::exp(x));
        let total: f32 = scores[..steps].iter().sum();
        let mut sums = [_mm256_setzero_ps(); HEAD / 8];
        for (other, score) in scores[..steps].iter().enumerate() {
            let share = _mm256_set1_ps(score / total);
            for (sum, v) in sums.iter_mut().zip(load(v.row(other), at)) {
                *sum = _mm256_fmadd_ps(share, v, *sum);
            }
        }
        for (i, sum) in sums.iter().enumerate() {
            // SAFETY: the caller hands the columns `at..at + HEAD` of every row to this task.
            unsafe { _mm256_storeu_ps(out.add(step * q.width + at + 8 * i), *sum) };
        }
    }
}
