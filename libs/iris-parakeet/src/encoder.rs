//! The encoder on the GPU: the convolutions that turn 100 frames a second into 12.5 steps, 24
//! conformer layers of 1024 channels with the byte weights of the ONNX file, and the joiner's
//! projection of the result.
//!
//! Activations are half-precision numbers, eight time steps side by side (see
//! `shaders/product.wgsl`); the running sum of a layer is kept in single precision. Unlike the
//! quantised graph, nothing rounds the activations to bytes.

use crate::awake::Awake;
use crate::features::BANDS;
use crate::gpu::{Bindings, Buffer, Dispatch, Gpu, Shader};
use iris_kernels::buf::store_half4;
use iris_kernels::onnx::{Tensor, Weights};
use std::ops::Range;
use std::time::{Duration, Instant};

/// Values of a step of the output.
pub const OUTPUTS: usize = 640;
/// Longest input in steps of 80 ms: one minute and the padding of a second try. The attention
/// shader has the same number.
pub const MAX_STEPS: usize = 768;
/// Channels between layers.
const CHANNELS: usize = 1024;
/// Channels of the convolutions at the front.
const FRONT: usize = 256;
const LAYERS: usize = 24;
const HEADS: usize = 8;
/// Steps that lie side by side in memory.
const BLOCK: usize = 8;
/// Columns one workgroup of the product makes.
const GROUP: usize = 64;
/// Work of one GPU job, in millions of multiply-adds: about 30 ms at full clock, and still far
/// from the two seconds after which the kernel resets the queue when the clock is at its lowest
/// and other programs draw.
const JOB: usize = 30_000;
/// Bytes between things in the table of constants: any device can bind there.
const ALIGN: usize = 256;

macro_rules! spirv {
    ($name:literal) => {
        include_bytes!(concat!(env!("OUT_DIR"), "/", $name, ".spv"))
    };
}

#[derive(Clone, Copy)]
struct Shaders {
    product: Shader,
    product_swish: Shader,
    product_wide: Shader,
    product_add: Shader,
    product_relu: Shader,
    norm: Shader,
    norm_wide: Shader,
    attention: Shader,
    conv: Shader,
    first: Shader,
    halve: Shader,
    flatten: Shader,
}

impl Shaders {
    fn load(gpu: &mut Gpu) -> Result<Self, String> {
        Ok(Self {
            product: gpu.shader(spirv!("product"))?,
            product_swish: gpu.shader(spirv!("product_swish"))?,
            product_wide: gpu.shader(spirv!("product_wide"))?,
            product_add: gpu.shader(spirv!("product_add"))?,
            product_relu: gpu.shader(spirv!("product_relu"))?,
            norm: gpu.shader(spirv!("norm"))?,
            norm_wide: gpu.shader(spirv!("norm_wide"))?,
            attention: gpu.shader(spirv!("attention"))?,
            conv: gpu.shader(spirv!("conv"))?,
            first: gpu.shader(spirv!("first"))?,
            halve: gpu.shader(spirv!("halve"))?,
            flatten: gpu.shader(spirv!("flatten"))?,
        })
    }
}

/// The rows a product works on.
#[derive(Clone, Copy)]
enum Rows {
    /// Steps of 80 ms.
    Steps,
    /// Every band of the steps after the second and after the third halving.
    Bands32,
    Bands16,
}

/// What a dispatch needs to know besides the length of the input.
#[derive(Clone, Copy)]
enum Kind {
    Product {
        rows: Rows,
        inner: usize,
        columns: usize,
    },
    Norm,
    Attention,
    Conv,
    First,
    Halve,
    Flatten,
}

/// The length of an input.
#[derive(Clone, Copy)]
struct Length {
    frames: usize,
    /// After two and after three halvings.
    quarter: usize,
    steps: usize,
}

impl Length {
    fn new(frames: usize) -> Self {
        let quarter = frames.div_ceil(2).div_ceil(2);
        Self {
            frames,
            quarter,
            steps: quarter.div_ceil(2),
        }
    }
}

struct Step {
    shader: Shader,
    bindings: Bindings,
    kind: Kind,
}

impl Step {
    /// Millions of multiply-adds, roughly; attention works in single precision and counts more.
    fn work(&self, length: Length) -> usize {
        let steps = length.steps;
        let work = match self.kind {
            Kind::Product {
                rows,
                inner,
                columns,
            } => {
                let rows = match rows {
                    Rows::Steps => steps,
                    Rows::Bands32 => length.quarter * 32,
                    Rows::Bands16 => steps * 16,
                };
                rows * inner * columns
            }
            Kind::Attention => steps * steps * CHANNELS * 16,
            Kind::First => length.quarter * 32 * FRONT * 400,
            Kind::Norm | Kind::Conv | Kind::Halve | Kind::Flatten => steps * CHANNELS * 100,
        };
        work / 1_000_000
    }

    fn dispatch(&self, length: Length) -> Dispatch {
        let Length {
            frames,
            quarter,
            steps,
        } = length;
        let blocks = steps.div_ceil(BLOCK);
        let [a, b, x, y] = match self.kind {
            Kind::Product {
                rows,
                inner,
                columns,
            } => {
                let rows = match rows {
                    Rows::Steps => blocks,
                    Rows::Bands32 => quarter * 32 / BLOCK,
                    Rows::Bands16 => steps * 16 / BLOCK,
                };
                [inner / 4, columns, rows, columns / GROUP]
            }
            Kind::Norm => [0, 0, steps, 1],
            Kind::Attention => [steps, MAX_STEPS - 1, steps, HEADS],
            Kind::Conv => [steps, 0, blocks, CHANNELS / GROUP],
            Kind::First => [frames, 0, quarter * 32 / BLOCK, FRONT / GROUP],
            Kind::Halve => [quarter, 32, steps * 16 / BLOCK, FRONT / GROUP],
            Kind::Flatten => [0, 0, steps, FRONT / GROUP],
        };
        Dispatch {
            shader: self.shader,
            bindings: self.bindings,
            immediate: [a as u32, b as u32, 0, 0],
            groups: [x as u32, y as u32, 1],
        }
    }
}

/// A buffer that is filled from the front.
struct Filling {
    buffer: Buffer,
    used: usize,
}

impl Filling {
    /// The next `len` bytes and where they start.
    fn take(&mut self, len: usize) -> Result<(usize, &mut [u8]), String> {
        let from = self.used;
        self.used = (from + len).next_multiple_of(ALIGN);
        let bytes = self.buffer.bytes();
        let room = bytes.get_mut(from..from + len);
        Ok((from, room.ok_or("the model is larger than expected")?))
    }

    fn floats(&mut self, values: impl IntoIterator<Item = f32>) -> Result<usize, String> {
        let values: Vec<u8> = values.into_iter().flat_map(f32::to_le_bytes).collect();
        let (from, room) = self.take(values.len())?;
        room.copy_from_slice(&values);
        Ok(from)
    }
}

/// The node that multiplies, and the node and input that hold its bias.
type Node = (String, Option<(String, usize)>);

/// The byte weights behind one or more nodes, side by side as columns of one matrix.
struct Matrix<'a> {
    parts: Vec<Part<'a>>,
    inner: usize,
    columns: usize,
}

struct Part<'a> {
    bytes: &'a [u8],
    /// Turns signed bytes into unsigned ones, whose zero is then 128 higher.
    flip: u8,
    /// The file stores all rows of a column together, as convolutions do.
    by_column: bool,
    columns: usize,
    scale: f32,
    zero: f32,
    bias: Vec<f32>,
}

impl<'a> Matrix<'a> {
    /// `factor` is applied to the result; a node without a bias gets zeros.
    fn load(w: &'a Weights, nodes: &[Node], factor: f32) -> Result<Self, String> {
        let mut parts = Vec::new();
        let mut inner = 0;
        for (node, bias) in nodes {
            let name = w.input(node, 1)?;
            let (dims, bytes) = w.bytes(name)?;
            let by_column = dims.len() > 2;
            let (rows, columns) = if by_column {
                (dims[1], dims[0])
            } else {
                (dims[0], dims[1])
            };
            let (scale, zero) = quantisation(w, name)?;
            let signed = w.is_signed(name);
            let bias = match bias {
                Some((node, index)) => w.of(node, *index)?.data,
                None => vec![0.0; columns],
            };
            inner = rows;
            parts.push(Part {
                bytes,
                flip: if signed { 0x80 } else { 0 },
                by_column,
                columns,
                scale: scale * factor,
                zero: if signed { zero + 128.0 } else { zero },
                bias: bias.iter().map(|b| b * factor).collect(),
            });
        }
        let columns = parts.iter().map(|p| p.columns).sum();
        if inner % 128 != 0 || columns % GROUP != 0 {
            return Err(format!("unexpected weight shape {inner} x {columns}"));
        }
        Ok(Self {
            parts,
            inner,
            columns,
        })
    }

    fn bytes(&self) -> usize {
        self.inner * self.columns
    }

    /// Write the bytes the way the shader reads them: 64 columns together, four rows at a time.
    fn write(&self, to: &mut [u8]) {
        let mut to = to.as_chunks_mut::<{ 4 * GROUP }>().0.iter_mut();
        for part in &self.parts {
            for group in 0..part.columns / GROUP {
                for four in 0..self.inner / 4 {
                    let Some(to) = to.next() else { return };
                    part.write(self.inner, group * GROUP, four * 4, to);
                }
            }
        }
    }
}

impl Part<'_> {
    fn write(&self, inner: usize, column: usize, row: usize, to: &mut [u8]) {
        if self.by_column && self.flip == 0 {
            for (lane, to) in to.as_chunks_mut::<4>().0.iter_mut().enumerate() {
                to.copy_from_slice(&self.bytes[(column + lane) * inner + row..][..4]);
            }
            return;
        }
        assert!(!self.by_column, "convolutions have unsigned weights");
        let line = |r: usize| &self.bytes[(row + r) * self.columns + column..][..GROUP];
        let lines = [line(0), line(1), line(2), line(3)];
        // Through the stack: the target is memory that likes to be written in order.
        let mut mixed = [0u8; 4 * GROUP];
        for (lane, mixed) in mixed.as_chunks_mut::<4>().0.iter_mut().enumerate() {
            *mixed = lines.map(|line| line[lane] ^ self.flip);
        }
        to.copy_from_slice(&mixed);
    }
}

pub struct Encoder {
    /// Declared before the device: its thread must end first.
    awake: Awake,
    gpu: Gpu,
    steps: Vec<Step>,
    input: Buffer,
    sum: Buffer,
    out: Buffer,
}

/// Where the activations live.
#[derive(Clone, Copy)]
struct Places {
    /// The features, in single precision.
    input: Buffer,
    /// Between the convolutions of the front. Two halvings before the end there are twice the
    /// steps and twice the bands.
    front: [Buffer; 2],
    /// Running sum, `[steps][1024]` in single precision.
    sum: Buffer,
    /// Between the parts of a layer, 1024 channels.
    narrow: Buffer,
    /// Inside a part, up to 4096 channels.
    wide: Buffer,
    positions: Buffer,
    /// The result, for the CPU to read.
    out: Buffer,
}

impl Places {
    fn new(gpu: &mut Gpu) -> Result<Self, String> {
        let steps = MAX_STEPS;
        let mut front = || gpu.buffer(steps * 2 * 32 * FRONT * 2, false);
        let front = [front()?, front()?];
        Ok(Self {
            input: gpu.buffer(steps * 8 * BANDS * 4, false)?,
            front,
            sum: gpu.buffer(steps * CHANNELS * 4, false)?,
            narrow: gpu.buffer(steps * CHANNELS * 2, false)?,
            wide: gpu.buffer(steps * 4 * CHANNELS * 2, false)?,
            positions: gpu.buffer(LAYERS * POSITION_BYTES, false)?,
            out: gpu.buffer(steps * OUTPUTS * 4, true)?,
        })
    }
}

struct Builder<'a> {
    gpu: Gpu,
    w: &'a Weights,
    weights: Filling,
    table: Filling,
    shaders: Shaders,
    steps: Vec<Step>,
}

/// The node of a linear layer and of its bias.
fn linear(name: &str) -> Node {
    (
        format!("{name}/MatMul_quant"),
        Some((format!("{name}/Add"), 0)),
    )
}

fn pointwise(name: &str) -> Node {
    let bias = format!("{name}/Conv_output_0_bias_add");
    (format!("{name}/Conv_quant"), Some((bias, 1)))
}

impl<'a> Builder<'a> {
    fn new(w: &'a Weights) -> Result<Self, String> {
        let mut gpu = Gpu::open()?;
        let shaders = Shaders::load(&mut gpu)?;
        // 23 MB per layer (two feed-forward parts of 8, attention 4, convolution 3) and 5 MB at
        // both ends.
        let filling = |buffer| Filling { buffer, used: 0 };
        let weights = filling(gpu.buffer((LAYERS * 23 + 6) << 20, false)?);
        let table = filling(gpu.buffer(6 << 20, false)?);
        Ok(Self {
            gpu,
            w,
            weights,
            table,
            shaders,
            steps: Vec::new(),
        })
    }

    fn constants(&mut self, matrix: &Matrix) -> Result<(usize, usize), String> {
        let groups = matrix.parts.iter().flat_map(|part| {
            std::iter::repeat_n(
                [part.scale * 128.0, part.zero / 128.0],
                part.columns / GROUP,
            )
        });
        let scale = self.table.floats(groups.flatten())?;
        let bias = matrix.parts.iter().flat_map(|p| p.bias.iter().copied());
        Ok((scale, self.table.floats(bias)?))
    }

    /// A product over the steps with weights of the encoder's file.
    fn product(
        &mut self,
        shader: Shader,
        nodes: &[Node],
        factor: f32,
        x: Buffer,
        out: Buffer,
    ) -> Result<(), String> {
        let matrix = Matrix::load(self.w, nodes, factor)?;
        self.product_over(Rows::Steps, shader, &matrix, x, out)
    }

    fn product_over(
        &mut self,
        rows: Rows,
        shader: Shader,
        matrix: &Matrix,
        x: Buffer,
        out: Buffer,
    ) -> Result<(), String> {
        let (from, room) = self.weights.take(matrix.bytes())?;
        matrix.write(room);
        let (scale, bias) = self.constants(matrix)?;
        let table = self.table.buffer;
        let parts = [
            (x, 0),
            (self.weights.buffer, from),
            (table, scale),
            (table, bias),
            (out, 0),
        ];
        let bindings = self.gpu.bind(&parts)?;
        let kind = Kind::Product {
            rows,
            inner: matrix.inner,
            columns: matrix.columns,
        };
        self.steps.push(Step {
            shader,
            bindings,
            kind,
        });
        Ok(())
    }

    fn norm(&mut self, shader: Shader, node: &str, x: Buffer, out: Buffer) -> Result<(), String> {
        let node = format!("{node}/LayerNormalization");
        let gain = self.table.floats(self.w.of(&node, 1)?.data)?;
        let shift = self.table.floats(self.w.of(&node, 2)?.data)?;
        let table = self.table.buffer;
        let bindings = self
            .gpu
            .bind(&[(x, 0), (table, gain), (table, shift), (out, 0)])?;
        self.steps.push(Step {
            shader,
            bindings,
            kind: Kind::Norm,
        });
        Ok(())
    }

    /// Nine taps and a bias for every channel of the depthwise convolution called `name`.
    fn taps(&mut self, name: &str) -> Result<usize, String> {
        let taps = dequantized(self.w, &format!("{name}_quant"))?;
        let bias = self.w.of(&format!("{name}_output_0_bias_add"), 1)?;
        let rows = taps.data.as_chunks::<9>().0.iter().zip(bias.data);
        let taps = rows.flat_map(|(taps, bias)| taps.iter().copied().chain([bias]));
        self.table.floats(taps.collect::<Vec<_>>())
    }

    /// From [`BANDS`] features a frame to 1024 values a step in `sum`.
    fn front(&mut self, at: Places) -> Result<(), String> {
        let [alone, across] = at.front;
        let conv = |i: usize| format!("/pre_encode/conv/conv.{i}/Conv");
        let pointwise = |i: usize| -> Node {
            let bias = format!("{}_output_0_bias_add", conv(i));
            (format!("{}_quant", conv(i)), Some((bias, 1)))
        };
        let first = self.taps(&conv(0))?;
        let second = self.taps(&conv(2))?;
        let table = self.table.buffer;
        let parts = [(at.input, 0), (table, first), (table, second), (alone, 0)];
        let bindings = self.gpu.bind(&parts)?;
        self.steps.push(Step {
            shader: self.shaders.first,
            bindings,
            kind: Kind::First,
        });
        let relu = self.shaders.product_relu;
        let matrix = Matrix::load(self.w, &[pointwise(3)], 1.0)?;
        self.product_over(Rows::Bands32, relu, &matrix, alone, across)?;
        let taps = self.taps(&conv(5))?;
        let bindings = self.gpu.bind(&[(across, 0), (table, taps), (alone, 0)])?;
        self.steps.push(Step {
            shader: self.shaders.halve,
            bindings,
            kind: Kind::Halve,
        });
        let matrix = Matrix::load(self.w, &[pointwise(6)], 1.0)?;
        self.product_over(Rows::Bands16, relu, &matrix, alone, across)?;
        let bindings = self.gpu.bind(&[(across, 0), (at.wide, 0)])?;
        self.steps.push(Step {
            shader: self.shaders.flatten,
            bindings,
            kind: Kind::Flatten,
        });
        // The square root of the width scales the input of the first layer up.
        let entry = [linear("/pre_encode/out")];
        self.product(self.shaders.product_wide, &entry, 32.0, at.wide, at.sum)
    }

    /// One conformer layer: half a feed-forward part, attention, convolution, the other half.
    fn layer(&mut self, index: usize, at: Places) -> Result<(), String> {
        self.feed_forward(index, 1, at)?;
        self.attention(index, at)?;
        self.convolution(index, at)?;
        self.feed_forward(index, 2, at)?;
        let (sum, node) = (at.sum, format!("/layers.{index}/norm_out"));
        if index + 1 == LAYERS {
            // The product at the exit reads half precision.
            return self.norm(self.shaders.norm, &node, sum, at.narrow);
        }
        self.norm(self.shaders.norm_wide, &node, sum, sum)
    }

    fn feed_forward(&mut self, index: usize, part: usize, at: Places) -> Result<(), String> {
        let layer = format!("/layers.{index}");
        let part = format!("feed_forward{part}");
        let Shaders {
            norm,
            product_swish,
            product_add,
            ..
        } = self.shaders;
        self.norm(norm, &format!("{layer}/norm_{part}"), at.sum, at.narrow)?;
        let up = [linear(&format!("{layer}/{part}/linear1"))];
        self.product(product_swish, &up, 1.0, at.narrow, at.wide)?;
        let down = [linear(&format!("{layer}/{part}/linear2"))];
        self.product(product_add, &down, 0.5, at.wide, at.sum)
    }

    fn attention(&mut self, index: usize, at: Places) -> Result<(), String> {
        let layer = format!("/layers.{index}");
        let Shaders {
            norm,
            product,
            product_add,
            attention,
            ..
        } = self.shaders;
        self.norm(norm, &format!("{layer}/norm_self_att"), at.sum, at.narrow)?;
        let qkv = ["q", "k", "v"].map(|p| linear(&format!("{layer}/self_attn/linear_{p}")));
        self.product(product, &qkv, 1.0, at.narrow, at.wide)?;
        let lean = |part: &str| {
            let name = format!("layers.{index}.self_attn.pos_bias_{part}");
            self.w.named(&name)
        };
        let lean = [lean("u")?.data, lean("v")?.data].concat();
        let lean = self.table.floats(lean)?;
        let bindings = self.gpu.bind(&[
            (at.wide, 0),
            (at.positions, index * POSITION_BYTES),
            (self.table.buffer, lean),
            (at.narrow, 0),
        ])?;
        self.steps.push(Step {
            shader: attention,
            bindings,
            kind: Kind::Attention,
        });
        let join = [linear(&format!("{layer}/self_attn/linear_out"))];
        self.product(product_add, &join, 1.0, at.narrow, at.sum)
    }

    fn convolution(&mut self, index: usize, at: Places) -> Result<(), String> {
        let layer = format!("/layers.{index}");
        let Shaders {
            norm,
            product,
            product_add,
            conv,
            ..
        } = self.shaders;
        self.norm(norm, &format!("{layer}/norm_conv"), at.sum, at.narrow)?;
        let up = [pointwise(&format!("{layer}/conv/pointwise_conv1"))];
        self.product(product, &up, 1.0, at.narrow, at.wide)?;
        let taps = self.taps(&format!("{layer}/conv/depthwise_conv/Conv"))?;
        let table = self.table.buffer;
        let bindings = self
            .gpu
            .bind(&[(at.wide, 0), (table, taps), (at.narrow, 0)])?;
        self.steps.push(Step {
            shader: conv,
            bindings,
            kind: Kind::Conv,
        });
        let down = [pointwise(&format!("{layer}/conv/pointwise_conv2"))];
        self.product(product_add, &down, 1.0, at.narrow, at.sum)
    }

    /// Fill the table of projected positions of every layer: the same for every input.
    fn positions(&mut self, to: Buffer) -> Result<(), String> {
        let mut plain = self.gpu.buffer(POSITION_BYTES, false)?;
        let rows = POSITION_BYTES / 2 / CHANNELS;
        write_blocks(&mut plain, rows, CHANNELS, |row, at, to| {
            let distance = row as f64 - (MAX_STEPS - 1) as f64;
            for (i, to) in to.iter_mut().enumerate() {
                let pair = ((at + i) / 2 * 2) as f64;
                let angle = distance * (-(10_000f64.ln()) * pair / CHANNELS as f64).exp();
                *to = if i % 2 == 0 { angle.sin() } else { angle.cos() } as f32;
            }
        });
        let weights = self.gpu.buffer(CHANNELS * CHANNELS, false)?;
        for layer in 0..LAYERS {
            let node = format!("/layers.{layer}/self_attn/linear_pos/MatMul_quant");
            let matrix = Matrix::load(self.w, &[(node, None)], 1.0)?;
            let mut room = weights;
            matrix.write(room.bytes());
            let (scale, bias) = self.constants(&matrix)?;
            let table = self.table.buffer;
            let bindings = self.gpu.bind(&[
                (plain, 0),
                (weights, 0),
                (table, scale),
                (table, bias),
                (to, layer * POSITION_BYTES),
            ])?;
            let kind = Kind::Product {
                rows: Rows::Steps,
                inner: matrix.inner,
                columns: matrix.columns,
            };
            let shader = self.shaders.product;
            let step = Step {
                shader,
                bindings,
                kind,
            };
            self.gpu.run(&[&[step.dispatch(Length::new(rows * 8))]])?;
        }
        Ok(())
    }
}

/// Bytes of one layer's position table: distances from -(`MAX_STEPS` - 1) up, whole blocks.
const POSITION_BYTES: usize = 2 * MAX_STEPS * CHANNELS * 2;

/// Fill `to` with half-precision rows in blocks of eight, in the order of the memory;
/// `row(step, first, values)` gives four values of a step.
fn write_blocks(
    to: &mut Buffer,
    steps: usize,
    width: usize,
    row: impl Fn(usize, usize, &mut [f32; 4]),
) {
    let bytes = to.bytes();
    assert!(steps.next_multiple_of(BLOCK) * width * 2 <= bytes.len());
    for (at, to) in bytes.as_chunks_mut::<8>().0.iter_mut().enumerate() {
        let (block, rest) = (at / (width / 4 * BLOCK), at % (width / 4 * BLOCK));
        let step = block * BLOCK + rest % BLOCK;
        if block * BLOCK >= steps {
            break;
        }
        let mut values = [0.0; 4];
        if step < steps {
            row(step, rest / BLOCK * 4, &mut values);
        }
        // SAFETY: F16C was checked when the recogniser was loaded; `to` is eight bytes.
        unsafe { store_half4(&values, to.as_mut_ptr()) };
    }
}

/// Byte weights as floats, by the names the quantiser gives: `<name>_quantized`, `_scale` and
/// `_zero_point`, found through the node that uses them.
fn dequantized(w: &Weights, node: &str) -> Result<Tensor, String> {
    let (scale, zero) = quantisation(w, w.input(node, 1)?)?;
    let mut tensor = w.of(node, 1)?;
    tensor
        .data
        .iter_mut()
        .for_each(|v| *v = (*v - zero) * scale);
    Ok(tensor)
}

/// Scale and zero point of the weight called `name`.
pub fn quantisation(w: &Weights, name: &str) -> Result<(f32, f32), String> {
    let base = name.strip_suffix("_quantized");
    let base = base.ok_or_else(|| format!("{name} is not a quantised weight"))?;
    let one = |kind: &str| Ok::<_, String>(w.named(&format!("{base}_{kind}"))?.data[0]);
    Ok((one("scale")?, one("zero_point")?))
}

impl Encoder {
    /// Upload the encoder of the ONNX file `w` and the joiner's projection of `joiner`.
    pub fn load(w: &Weights, joiner: &Weights) -> Result<Self, String> {
        let mut b = Builder::new(w)?;
        let at = Places::new(&mut b.gpu)?;
        b.positions(at.positions)?;
        b.front(at)?;
        for index in 0..LAYERS {
            b.layer(index, at)?;
        }
        let exit = Matrix::load(joiner, &[linear("/enc")], 1.0)?;
        if exit.columns != OUTPUTS || exit.inner != CHANNELS {
            return Err("this is not the Parakeet Unified joiner".into());
        }
        b.product_over(
            Rows::Steps,
            b.shaders.product_wide,
            &exit,
            at.narrow,
            at.out,
        )?;
        Ok(Self {
            awake: Awake::new(&mut b.gpu)?,
            gpu: b.gpu,
            steps: b.steps,
            input: at.input,
            sum: at.sum,
            out: at.out,
        })
    }

    pub fn device(&self) -> &str {
        self.gpu.name()
    }

    /// Keep the GPU at speed for up to `time`: an input is about to come.
    pub fn wake(&self, time: Duration) {
        self.awake.until(Instant::now() + time);
    }

    /// Encode features, [`BANDS`] values a frame, into [`OUTPUTS`] values a step.
    pub fn run(&mut self, features: &[f32]) -> Result<Vec<f32>, String> {
        let length = self.start(features, self.steps.len())?;
        Ok(read_blocks(&mut self.out, length.steps, OUTPUTS))
    }

    /// The running sum of the layers after the first `count` dispatches.
    pub fn run_part(&mut self, features: &[f32], count: usize) -> Result<Vec<f32>, String> {
        let length = self.start(features, count)?;
        Ok(read_blocks(&mut self.sum, length.steps, CHANNELS))
    }

    fn start(&mut self, features: &[f32], count: usize) -> Result<Length, String> {
        let length = Length::new(features.len() / BANDS);
        if length.steps == 0 || length.steps > MAX_STEPS {
            let steps = length.steps;
            return Err(format!("{steps} steps; the encoder takes 1 to {MAX_STEPS}"));
        }
        self.input.floats()[..features.len()].copy_from_slice(features);
        let steps = &self.steps[..count];
        let work: Vec<Dispatch> = steps.iter().map(|step| step.dispatch(length)).collect();
        let jobs = split(steps.iter().map(|step| step.work(length)), JOB);
        let jobs: Vec<&[Dispatch]> = jobs.into_iter().map(|job| &work[job]).collect();
        self.awake.until(Instant::now());
        self.gpu.run(&jobs)?;
        Ok(length)
    }

    /// Milliseconds the GPU spends per kind of work on `frames`, in the order of the work.
    pub fn profile(&mut self, frames: usize) -> Result<Vec<(String, f64)>, String> {
        let length = Length::new(frames);
        let work: Vec<Dispatch> = self.steps.iter().map(|s| s.dispatch(length)).collect();
        let mut kinds: Vec<(String, f64)> = Vec::new();
        for (step, ms) in self.steps.iter().zip(self.gpu.run_timed(&work)?) {
            let name = match step.kind {
                Kind::Product { inner, columns, .. } => format!("product {inner} x {columns}"),
                Kind::Norm => "norm".into(),
                Kind::Attention => "attention".into(),
                Kind::Conv => "conv".into(),
                Kind::First | Kind::Halve | Kind::Flatten => "front".into(),
            };
            match kinds.iter_mut().find(|k| k.0 == name) {
                Some(kind) => kind.1 += ms,
                None => kinds.push((name, ms)),
            }
        }
        Ok(kinds)
    }
}

/// Cut a list into runs of at most `most` in sum; an item that is larger gets a run of its own.
fn split(sizes: impl Iterator<Item = usize>, most: usize) -> Vec<Range<usize>> {
    let mut runs = Vec::new();
    let (mut from, mut sum, mut count) = (0, 0, 0);
    for (at, size) in sizes.enumerate() {
        if at > from && sum + size > most {
            runs.push(from..at);
            (from, sum) = (at, 0);
        }
        sum += size;
        count = at + 1;
    }
    if from < count {
        runs.push(from..count);
    }
    runs
}

/// Rows of `width` floats out of blocks of eight steps.
fn read_blocks(from: &mut Buffer, steps: usize, width: usize) -> Vec<f32> {
    let from = from.floats();
    let mut out = vec![0.0; steps * width];
    for (at, out) in out.as_chunks_mut::<4>().0.iter_mut().enumerate() {
        let (step, four) = (at / (width / 4), at % (width / 4));
        let at = (step / BLOCK * (width / 4) + four) * BLOCK + step % BLOCK;
        out.copy_from_slice(&from[at * 4..][..4]);
    }
    out
}

#[cfg(test)]
mod tests {
    use super::split;

    #[test]
    fn jobs_are_as_large_as_allowed_and_cover_everything_once() {
        let runs = |sizes: &[usize]| split(sizes.iter().copied(), 10);
        assert_eq!(runs(&[4, 6, 1, 9, 1]), [0..2, 2..4, 4..5]);
        assert_eq!(runs(&[3]).len(), 1);
        assert!(runs(&[]).is_empty());
        // Too large for the limit: alone.
        assert_eq!(runs(&[1, 25, 1, 1]), [0..1, 1..2, 2..4]);
        assert_eq!(runs(&[25, 25]), [0..1, 1..2]);
    }
}
