//! The weights of an ONNX file, looked up by name or by the node that uses them.
//!
//! Only what a hand-written engine needs is read: initializers, constants, and which tensor
//! feeds which input of which node. The file is mapped, not copied, and the map goes away with
//! the [`Weights`], so the original weights cost no memory once an engine has packed its own.

use std::collections::HashMap;
use std::fs::File;
use std::ops::Range;
use std::os::fd::AsRawFd;
use std::path::Path;

/// A tensor of the file, copied out as `f32`.
#[derive(Debug, Clone, PartialEq)]
pub struct Tensor {
    pub dims: Vec<usize>,
    pub data: Vec<f32>,
}

/// Where a tensor lies in the file.
struct Entry {
    dims: Vec<usize>,
    kind: u64,
    raw: Range<usize>,
}

/// An open model file.
pub struct Weights {
    map: Map,
    entries: HashMap<String, Entry>,
    /// Inputs of every named node.
    nodes: HashMap<String, Vec<String>>,
    /// Outputs of `Identity` nodes: another name for the same tensor.
    alias: HashMap<String, String>,
    /// The key and value pairs the exporter wrote beside the graph.
    metadata: Vec<(String, String)>,
}

/// `TensorProto.DataType` values this reader converts.
const FLOAT: u64 = 1;
const INT8: u64 = 3;
const UINT8: u64 = 2;
const INT64: u64 = 7;

impl Weights {
    pub fn open(path: &Path) -> Result<Self, String> {
        let map = Map::new(path).map_err(|e| format!("cannot read {}: {e}", path.display()))?;
        let mut weights = Self {
            map,
            entries: HashMap::new(),
            nodes: HashMap::new(),
            alias: HashMap::new(),
            metadata: Vec::new(),
        };
        let graph = weights.read_model()?;
        weights.read_graph(graph)?;
        Ok(weights)
    }

    /// Take the metadata of the outermost message; returns where the graph lies.
    fn read_model(&mut self) -> Result<Range<usize>, String> {
        let mut graph = None;
        for field in self.fields(0..self.map.len())? {
            match field.number {
                7 => graph = Some(field.span),
                14 => self.add_metadata(field.span)?,
                _ => {}
            }
        }
        graph.ok_or_else(|| "the file has no graph".into())
    }

    fn read_graph(&mut self, graph: Range<usize>) -> Result<(), String> {
        for field in self.fields(graph)? {
            match field.number {
                1 => self.add_node(field.span)?,
                5 => self.add_tensor(field.span, None)?,
                _ => {}
            }
        }
        Ok(())
    }

    /// The key and value pairs beside the graph, in the order of the file.
    pub fn metadata(&self) -> &[(String, String)] {
        &self.metadata
    }

    /// The tensor called `name`.
    pub fn named(&self, name: &str) -> Result<Tensor, String> {
        let mut name = name;
        while let Some(original) = self.alias.get(name) {
            name = original;
        }
        let entry = self
            .entries
            .get(name)
            .ok_or_else(|| format!("no weight called {name}"))?;
        let raw = &self.map.bytes()[entry.raw.clone()];
        let data: Vec<f32> = match entry.kind {
            FLOAT => raw
                .as_chunks::<4>()
                .0
                .iter()
                .map(|b| f32::from_le_bytes(*b))
                .collect(),
            UINT8 => raw.iter().map(|&b| f32::from(b)).collect(),
            INT8 => raw.iter().map(|&b| f32::from(b.cast_signed())).collect(),
            INT64 => raw
                .as_chunks::<8>()
                .0
                .iter()
                .map(|b| i64::from_le_bytes(*b) as f32)
                .collect(),
            other => return Err(format!("{name} has the unsupported type {other}")),
        };
        if data.len() != entry.dims.iter().product::<usize>() {
            return Err(format!("{name} does not hold {:?} values", entry.dims));
        }
        Ok(Tensor {
            dims: entry.dims.clone(),
            data,
        })
    }

    /// The tensor that is input `index` of the node called `node`.
    pub fn of(&self, node: &str, index: usize) -> Result<Tensor, String> {
        let inputs = self
            .nodes
            .get(node)
            .ok_or_else(|| format!("no node called {node}"))?;
        let name = inputs
            .get(index)
            .ok_or_else(|| format!("{node} has no input {index}"))?;
        self.named(name)
    }

    fn add_metadata(&mut self, span: Range<usize>) -> Result<(), String> {
        let (mut key, mut value) = (String::new(), String::new());
        for field in self.fields(span)? {
            match field.number {
                1 => key = self.text(field.span),
                2 => value = self.text(field.span),
                _ => {}
            }
        }
        self.metadata.push((key, value));
        Ok(())
    }

    fn add_node(&mut self, span: Range<usize>) -> Result<(), String> {
        let (mut inputs, mut output, mut name, mut op) = (vec![], None, String::new(), "");
        let mut constant = None;
        let kinds = ["Constant", "Identity"];
        for field in self.fields(span)? {
            match field.number {
                1 => inputs.push(self.text(field.span)),
                2 => output = output.or(Some(self.text(field.span))),
                3 => name = self.text(field.span),
                4 => {
                    let text = self.text(field.span);
                    op = kinds.iter().find(|k| **k == text).copied().unwrap_or("");
                }
                5 => constant = Some(field.span),
                _ => {}
            }
        }
        match (op, output, constant) {
            ("Identity", Some(output), _) if !inputs.is_empty() => {
                self.alias.insert(output, inputs.swap_remove(0));
            }
            ("Constant", Some(output), Some(attribute)) => {
                let fields = self.fields(attribute)?;
                if let Some(tensor) = fields.into_iter().find(|f| f.number == 5) {
                    self.add_tensor(tensor.span, Some(output))?;
                }
            }
            _ => {
                self.nodes.insert(name, inputs);
            }
        }
        Ok(())
    }

    fn add_tensor(&mut self, span: Range<usize>, name: Option<String>) -> Result<(), String> {
        let (mut dims, mut kind, mut raw, mut own) = (vec![], 0, 0..0, String::new());
        for field in self.fields(span)? {
            match field.number {
                1 if field.packed() => {
                    let mut at = field.span.start;
                    while at < field.span.end {
                        dims.push(self.varint(&mut at)? as usize);
                    }
                }
                1 => dims.push(field.value as usize),
                2 => kind = field.value,
                8 => own = self.text(field.span),
                4 | 9 => raw = field.span,
                _ => {}
            }
        }
        self.entries
            .insert(name.unwrap_or(own), Entry { dims, kind, raw });
        Ok(())
    }

    fn text(&self, span: Range<usize>) -> String {
        String::from_utf8_lossy(&self.map.bytes()[span]).into_owned()
    }

    /// The fields of the protobuf message in `span`.
    fn fields(&self, span: Range<usize>) -> Result<Vec<Field>, String> {
        let mut at = span.start;
        let mut fields = Vec::new();
        while at < span.end {
            let key = self.varint(&mut at)?;
            let mut field = Field {
                number: key >> 3,
                wire: key & 7,
                value: 0,
                span: at..at,
            };
            match field.wire {
                0 => field.value = self.varint(&mut at)?,
                1 => at += 8,
                2 => {
                    let len = self.varint(&mut at)? as usize;
                    field.span = at..at.saturating_add(len);
                    at = field.span.end;
                }
                5 => at += 4,
                other => return Err(format!("not an ONNX file (wire type {other})")),
            }
            if at > span.end {
                return Err("the file is cut off".into());
            }
            fields.push(field);
        }
        Ok(fields)
    }

    fn varint(&self, at: &mut usize) -> Result<u64, String> {
        let mut value = 0u64;
        for shift in (0..64).step_by(7) {
            let byte = *self.map.bytes().get(*at).ok_or("the file is cut off")?;
            *at += 1;
            value |= u64::from(byte & 0x7f) << shift;
            if byte & 0x80 == 0 {
                return Ok(value);
            }
        }
        Err("not an ONNX file (endless number)".into())
    }
}

struct Field {
    number: u64,
    wire: u64,
    value: u64,
    span: Range<usize>,
}

impl Field {
    fn packed(&self) -> bool {
        self.wire == 2
    }
}

/// A read-only map of a whole file.
struct Map {
    ptr: *mut libc::c_void,
    len: usize,
}

impl Map {
    fn new(path: &Path) -> std::io::Result<Self> {
        let file = File::open(path)?;
        let len = file.metadata()?.len() as usize;
        if len == 0 {
            return Err(std::io::Error::other("the file is empty"));
        }
        // SAFETY: a fresh private read-only mapping of an open file; checked below.
        let ptr = unsafe {
            libc::mmap(
                std::ptr::null_mut(),
                len,
                libc::PROT_READ,
                libc::MAP_PRIVATE,
                file.as_raw_fd(),
                0,
            )
        };
        if ptr == libc::MAP_FAILED {
            return Err(std::io::Error::last_os_error());
        }
        Ok(Self { ptr, len })
    }

    fn len(&self) -> usize {
        self.len
    }

    fn bytes(&self) -> &[u8] {
        // SAFETY: the mapping is `len` readable bytes and lives as long as `self`. The model
        // file is replaced by renaming, never rewritten in place.
        unsafe { std::slice::from_raw_parts(self.ptr.cast(), self.len) }
    }
}

impl Drop for Map {
    fn drop(&mut self) {
        // SAFETY: the mapping made in `new`, unmapped once.
        unsafe { libc::munmap(self.ptr, self.len) };
    }
}

#[cfg(test)]
mod tests {
    use super::{Tensor, Weights};

    fn varint(mut v: u64) -> Vec<u8> {
        let mut out = Vec::new();
        while v >= 0x80 {
            out.push((v & 0x7f) as u8 | 0x80);
            v >>= 7;
        }
        out.push(v as u8);
        out
    }

    fn field(number: u64, body: &[u8]) -> Vec<u8> {
        let mut out = varint(number << 3 | 2);
        out.extend(varint(body.len() as u64));
        out.extend(body);
        out
    }

    fn tensor(name: &str, dims: &[u64], data: &[f32]) -> Vec<u8> {
        let mut out: Vec<u8> = dims
            .iter()
            .flat_map(|d| [vec![1 << 3], varint(*d)].concat())
            .collect();
        out.extend([2 << 3, 1]);
        out.extend(field(8, name.as_bytes()));
        let raw: Vec<u8> = data.iter().flat_map(|x| x.to_le_bytes()).collect();
        out.extend(field(9, &raw));
        out
    }

    fn node(op: &str, name: &str, inputs: &[&str], output: &str, attribute: &[u8]) -> Vec<u8> {
        let mut out: Vec<u8> = inputs.iter().flat_map(|i| field(1, i.as_bytes())).collect();
        out.extend(field(2, output.as_bytes()));
        out.extend(field(3, name.as_bytes()));
        out.extend(field(4, op.as_bytes()));
        if !attribute.is_empty() {
            out.extend(field(5, &field(5, attribute)));
        }
        out
    }

    fn open(name: &str, bytes: &[u8]) -> Result<Weights, String> {
        let path = std::env::temp_dir().join(format!("iris-onnx-{}-{name}", std::process::id()));
        std::fs::write(&path, bytes).unwrap();
        let weights = Weights::open(&path);
        std::fs::remove_file(&path).unwrap();
        weights
    }

    #[test]
    fn weights_are_found_by_name_and_by_node() {
        let graph = [
            field(1, &node("Identity", "i", &["w"], "same", &[])),
            field(1, &node("Conv", "/a/Conv", &["x", "same", "c"], "y", &[])),
            field(
                1,
                &node("Constant", "k", &[], "c", &tensor("", &[1], &[4.5])),
            ),
            field(5, &tensor("w", &[2, 3], &[1.0, 2.0, 3.0, 4.0, 5.0, 6.0])),
        ]
        .concat();
        let pair = [field(1, b"sample_rate"), field(2, b"24000")].concat();
        let model = [vec![1 << 3, 8], field(7, &graph), field(14, &pair)].concat();
        let weights = open("good", &model).unwrap();
        let metadata = [("sample_rate".to_string(), "24000".to_string())];
        assert_eq!(weights.metadata(), metadata);
        let w = weights.of("/a/Conv", 1).unwrap();
        assert_eq!(w.dims, [2, 3]);
        assert_eq!(w.data, [1.0, 2.0, 3.0, 4.0, 5.0, 6.0]);
        assert_eq!(weights.named("w").unwrap(), w);
        let constant = Tensor {
            dims: vec![1],
            data: vec![4.5],
        };
        assert_eq!(weights.of("/a/Conv", 2).unwrap(), constant);
        assert!(weights.of("/a/Conv", 0).unwrap_err().contains('x'));
        assert!(weights.of("/a/Conv", 9).is_err());
        assert!(weights.of("/b/Conv", 0).is_err());
    }

    #[test]
    fn broken_files_are_errors() {
        let graph = field(7, &field(5, &tensor("w", &[4], &[1.0, 2.0])));
        assert!(open("short", &graph).unwrap().named("w").is_err());
        assert!(open("cut", &graph[..graph.len() - 3]).is_err());
        assert!(open("text", b"this is not a model").is_err());
        assert!(open("empty", b"").is_err());
        assert!(open("no-graph", &[1 << 3, 8]).is_err());
    }
}
