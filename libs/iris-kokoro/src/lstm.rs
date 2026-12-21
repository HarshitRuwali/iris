//! A bidirectional LSTM. The product with the input is made for all steps at once, on every
//! core; only the short product with the previous state is left for the step by step part.

use crate::parts::{Grid, Result};
use iris_kernels::buf::{Buf, Shared};
use iris_kernels::gemm::{add_row_product, multiply, Base, Packed, Rows, PANEL};
use iris_kernels::math;
use iris_kernels::onnx::Weights;
use iris_kernels::pool::Pool;
use std::arch::x86_64::{_mm256_fmadd_ps, _mm256_loadu_ps, _mm256_mul_ps, _mm256_storeu_ps};

/// Panels of the input product one task makes.
const TASK_PANELS: usize = 8;

struct Direction {
    /// `[input][4 * hidden]`: gates in the order input, output, forget, candidate.
    input: Packed,
    /// `[hidden][4 * hidden]`.
    state: Packed,
    bias: Buf,
}

pub struct Lstm {
    hidden: usize,
    directions: Vec<Direction>,
}

impl Lstm {
    /// The bidirectional `LSTM` node called `node`.
    pub fn node(w: &Weights, node: &str) -> Result<Self> {
        let (input, state, bias) = (w.of(node, 1)?, w.of(node, 2)?, w.of(node, 3)?);
        let (gates, inner, hidden) = (input.dims[1], input.dims[2], state.dims[2]);
        let width = inner.next_multiple_of(PANEL);
        let directions = (0..input.dims[0])
            .map(|d| {
                let at =
                    |t: &[f32], inner: usize, g: usize, i: usize| t[(d * gates + g) * inner + i];
                let mut own = Buf::new(gates);
                for (g, own) in own.iter_mut().enumerate() {
                    *own = bias.data[d * 2 * gates + g] + bias.data[(d * 2 + 1) * gates + g];
                }
                Direction {
                    input: Packed::new(width, gates, |i, g| {
                        if i < inner {
                            at(&input.data, inner, g, i)
                        } else {
                            0.0
                        }
                    }),
                    state: Packed::new(hidden, gates, |i, g| at(&state.data, hidden, g, i)),
                    bias: own,
                }
            })
            .collect();
        Ok(Self { hidden, directions })
    }

    /// Both directions over `x`: forward states in the first half of the output's channels.
    pub fn run(&self, pool: &mut Pool, x: &Grid) -> Grid {
        let count = self.directions.len();
        let gates = 4 * self.hidden;
        let mut made: Vec<Buf> = (0..count).map(|_| Buf::new(x.steps * gates)).collect();
        let to: Vec<Shared<f32>> = made.iter_mut().map(|b| Shared::new(b)).collect();
        let tasks = gates / PANEL / TASK_PANELS;
        pool.run(count * tasks, |task, _| {
            let (d, first) = (task / tasks, task % tasks * TASK_PANELS);
            let direction = &self.directions[d];
            let rows = Rows {
                count: x.steps,
                a: x.rows().as_ptr(),
                a_stride: x.width,
                out: to[d].get(),
                out_stride: gates,
            };
            let bias = Base::Bias(&direction.bias);
            // SAFETY: the rows are `x.width` long, which is the inner size of the weights, and
            // tasks write different panels of their direction's buffer.
            unsafe { multiply(rows, &direction.input, first..first + TASK_PANELS, bias) };
        });
        let mut out = Grid::new(x.steps, count * self.hidden);
        let width = out.width;
        let to_out = Shared::new(out.rows_mut());
        pool.run(count, |d, _| {
            let mut state = vec![0.0; self.hidden];
            let mut cell = vec![0.0; self.hidden];
            for i in 0..x.steps {
                let step = if d == 0 { i } else { x.steps - 1 - i };
                // SAFETY: each direction has its own gate buffer and its own half of the
                // output rows.
                unsafe {
                    let gates =
                        std::slice::from_raw_parts_mut(to[d].get().add(step * gates), gates);
                    add_row_product(&state, &self.directions[d].state, gates);
                    advance(gates, &mut state, &mut cell);
                    let row = to_out.get().add(step * width + d * self.hidden);
                    std::slice::from_raw_parts_mut(row, self.hidden).copy_from_slice(&state);
                }
            }
        });
        out
    }
}

/// One step: the new cell and state from the summed gates.
#[target_feature(enable = "avx2,fma")]
fn advance(gates: &[f32], state: &mut [f32], cell: &mut [f32]) {
    let hidden = state.len();
    assert!(gates.len() == 4 * hidden && cell.len() == hidden && hidden.is_multiple_of(8));
    for k in (0..hidden).step_by(8) {
        // SAFETY: `k + 8 <= hidden`, and the lengths were checked above.
        unsafe {
            let gate = |g: usize| _mm256_loadu_ps(gates.as_ptr().add(g * hidden + k));
            let (i, o) = (math::sigmoid(gate(0)), math::sigmoid(gate(1)));
            let (f, new) = (math::sigmoid(gate(2)), math::tanh(gate(3)));
            let old = _mm256_loadu_ps(cell.as_ptr().add(k));
            let c = _mm256_fmadd_ps(f, old, _mm256_mul_ps(i, new));
            _mm256_storeu_ps(cell.as_mut_ptr().add(k), c);
            _mm256_storeu_ps(state.as_mut_ptr().add(k), _mm256_mul_ps(o, math::tanh(c)));
        }
    }
}
