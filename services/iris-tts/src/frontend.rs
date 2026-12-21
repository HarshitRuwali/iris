//! Text to token ids for the native engine, by sherpa-onnx's own front end.
//!
//! sherpa-onnx does not offer its phonemes, but it hands every sentence to the model as token
//! ids with the style vector it picked for the voice. So it is given a tiny model with
//! Kokoro's inputs and Kokoro's metadata whose "audio" is exactly those two inputs. The
//! splitting, the pronunciation and the voice table are therefore the same code as before.

use iris_tts::audio::Utterance;
use sherpa_onnx::{GenerationConfig, OfflineTts};
use std::path::Path;
use std::sync::mpsc::channel;

/// Length of the style vector at the end of the "audio".
const STYLE: usize = iris_kokoro::STYLE;

/// The sentences of `text` as `tts`, a front end made with [`echo_model`], sees them.
pub fn utterances(tts: &OfflineTts, text: &str, speaker: i32) -> Option<Vec<Utterance>> {
    let config = GenerationConfig {
        sid: speaker,
        // Anything but 1 would shorten "silences" in the numbers.
        silence_scale: 1.0,
        ..Default::default()
    };
    let (send, receive) = channel();
    let keep = move |samples: &[f32], _: f32| send.send(samples.to_vec()).is_ok();
    tts.generate_with_config(text, &config, Some(keep))?;
    receive
        .try_iter()
        .map(|numbers| {
            let (tokens, style) = numbers.split_at_checked(numbers.len().checked_sub(STYLE)?)?;
            Some(Utterance {
                tokens: tokens.iter().map(|t| *t as i64).collect(),
                style: style.to_vec(),
            })
        })
        .collect()
}

/// Write the model that returns its inputs, with the metadata of the real one, to `path`.
pub fn write_echo_model(path: &Path, metadata: &[(String, String)]) -> std::io::Result<()> {
    std::fs::write(path, echo_model(metadata))
}

/// `TensorProto.DataType` of `f32` and of `i64`.
const FLOAT: u64 = 1;
const INT64: u64 = 7;

/// ONNX of: `audio = concat(flatten(float(tokens)), flatten(style))`.
fn echo_model(metadata: &[(String, String)]) -> Vec<u8> {
    let all = [number(1, 1), number(2, INT64), text(8, "all"), {
        bytes(9, &(-1i64).to_le_bytes())
    }];
    let graph = [
        node("Cast", &["tokens"], "numbers", &attribute("to", FLOAT)),
        node("Reshape", &["numbers", "all"], "a", &[]),
        node("Reshape", &["style", "all"], "b", &[]),
        node("Concat", &["a", "b"], "audio", &attribute("axis", 0)),
        text(2, "echo"),
        bytes(5, &all.concat()),
        value(11, "tokens", INT64, &[Some(1), None]),
        value(11, "style", FLOAT, &[Some(1), Some(STYLE as u64)]),
        value(11, "speed", FLOAT, &[Some(1)]),
        value(12, "audio", FLOAT, &[None]),
    ];
    let mut model = [
        number(1, 7),
        bytes(7, &graph.concat()),
        bytes(8, &[text(1, ""), number(2, 14)].concat()),
    ]
    .concat();
    for (key, value) in metadata {
        model.extend(bytes(14, &[text(1, key), text(2, value)].concat()));
    }
    model
}

fn varint(mut value: u64) -> Vec<u8> {
    let mut out = Vec::new();
    while value >= 0x80 {
        out.push((value & 0x7f) as u8 | 0x80);
        value >>= 7;
    }
    out.push(value as u8);
    out
}

fn number(field: u64, value: u64) -> Vec<u8> {
    [varint(field << 3), varint(value)].concat()
}

fn bytes(field: u64, body: &[u8]) -> Vec<u8> {
    [&varint(field << 3 | 2), &varint(body.len() as u64), body].concat()
}

fn text(field: u64, body: &str) -> Vec<u8> {
    bytes(field, body.as_bytes())
}

/// An integer attribute of a node.
fn attribute(name: &str, value: u64) -> Vec<u8> {
    bytes(
        5,
        &[text(1, name), number(3, value), number(20, 2)].concat(),
    )
}

fn node(op: &str, inputs: &[&str], output: &str, attribute: &[u8]) -> Vec<u8> {
    let mut body: Vec<u8> = inputs.iter().flat_map(|i| text(1, i)).collect();
    body.extend([text(2, output), text(4, op), attribute.to_vec()].concat());
    bytes(1, &body)
}

/// An input (field 11) or output (field 12) of the graph; `None` is a free dimension.
fn value(field: u64, name: &str, kind: u64, dims: &[Option<u64>]) -> Vec<u8> {
    let dims: Vec<u8> = dims
        .iter()
        .flat_map(|d| bytes(1, &d.map_or_else(|| text(2, "n"), |d| number(1, d))))
        .collect();
    let tensor = [number(1, kind), bytes(2, &dims)].concat();
    bytes(
        field,
        &[text(1, name), bytes(2, &bytes(1, &tensor))].concat(),
    )
}

#[cfg(all(test, target_arch = "x86_64"))]
mod tests {
    use super::write_echo_model;
    use iris_kernels::onnx::Weights;

    #[test]
    fn the_echo_model_is_an_onnx_file_with_the_given_metadata() {
        let path = std::env::temp_dir().join(format!("iris-tts-echo-test-{}", std::process::id()));
        let metadata = [("voice", "en-us"), ("style_dim", "510,1,256")];
        let metadata = metadata.map(|(k, v)| (k.to_string(), v.to_string()));
        write_echo_model(&path, &metadata).unwrap();
        let read = Weights::open(&path);
        std::fs::remove_file(&path).unwrap();
        let read = read.unwrap();
        assert_eq!(read.metadata(), metadata);
        assert_eq!(read.named("all").unwrap().data, [-1.0]);
    }
}
