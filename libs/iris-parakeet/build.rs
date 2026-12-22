//! Compiles the WGSL shaders in `shaders/` to SPIR-V, one file per variant.

use naga::back::spv;
use naga::proc::{BoundsCheckPolicies, BoundsCheckPolicy};
use naga::valid::{Capabilities, ValidationFlags, Validator};
use std::path::Path;

/// Output name, source file, and the constants a variant is made with.
const VARIANTS: &[(&str, &str, &str)] = &[
    (
        "product",
        "product",
        "const AFTER = PLAIN; alias Out = f16;",
    ),
    (
        "product_swish",
        "product",
        "const AFTER = SWISH; alias Out = f16;",
    ),
    (
        "product_wide",
        "product",
        "const AFTER = PLAIN; alias Out = f32;",
    ),
    (
        "product_relu",
        "product",
        "const AFTER = RELU; alias Out = f16;",
    ),
    (
        "product_add",
        "product",
        "const AFTER = ADD; alias Out = f32;",
    ),
    ("norm", "norm", "alias Out = f16;"),
    ("norm_wide", "norm", "alias Out = f32;"),
    ("attention", "attention", ""),
    ("conv", "conv", ""),
    ("first", "first", ""),
    ("halve", "halve", ""),
    ("flatten", "flatten", ""),
    ("spin", "spin", ""),
];

fn main() {
    println!("cargo::rerun-if-changed=shaders");
    let out = std::env::var("OUT_DIR").unwrap_or_default();
    for (name, file, constants) in VARIANTS {
        let path = format!("shaders/{file}.wgsl");
        let source = std::fs::read_to_string(&path).unwrap_or_else(|e| panic!("{path}: {e}"));
        // Directives must stay in front of everything else.
        let source = source.replacen("enable f16;", &format!("enable f16;\n{constants}"), 1);
        let code = compile(&source).unwrap_or_else(|e| panic!("{path} ({name}): {e}"));
        let bytes: Vec<u8> = code.iter().flat_map(|w| w.to_le_bytes()).collect();
        let to = Path::new(&out).join(format!("{name}.spv"));
        std::fs::write(&to, bytes).unwrap_or_else(|e| panic!("{}: {e}", to.display()));
    }
}

fn compile(source: &str) -> Result<Vec<u32>, String> {
    let module = naga::front::wgsl::parse_str(source).map_err(|e| e.emit_to_string(source))?;
    let allowed = Capabilities::SHADER_FLOAT16 | Capabilities::IMMEDIATES;
    let info = Validator::new(ValidationFlags::all(), allowed)
        .validate(&module)
        .map_err(|e| format!("{e:?}"))?;
    // The shaders index inside their buffers by construction, and the encoder is tested against
    // a reference; checks in the innermost loop would cost a large part of the speed.
    let unchecked = BoundsCheckPolicy::Unchecked;
    let options = spv::Options {
        lang_version: (1, 3),
        flags: spv::WriterFlags::empty(),
        bounds_check_policies: BoundsCheckPolicies {
            index: unchecked,
            buffer: unchecked,
            image_load: unchecked,
            binding_array: unchecked,
        },
        zero_initialize_workgroup_memory: spv::ZeroInitializeWorkgroupMemoryMode::None,
        force_loop_bounding: false,
        emit_int_div_checks: false,
        // No shader has half-precision inputs or outputs, so the device need not offer them.
        use_storage_input_output_16: false,
        ..Default::default()
    };
    let entry = spv::PipelineOptions {
        shader_stage: naga::ShaderStage::Compute,
        entry_point: "main".into(),
    };
    let code = spv::write_vec(&module, &info, &options, Some(&entry)).map_err(|e| e.to_string())?;
    Ok(without_workgroup_layout(&code))
}

/// Drop the stride decoration of array types that live in workgroup memory. Vulkan forbids an
/// explicit layout there, but naga writes one for every array.
fn without_workgroup_layout(code: &[u32]) -> Vec<u32> {
    const HEADER: usize = 5;
    const POINTER: u32 = 32;
    const DECORATE: u32 = 71;
    const WORKGROUP: u32 = 4;
    const ARRAY_STRIDE: u32 = 6;
    let mut instructions: Vec<&[u32]> = Vec::new();
    let mut rest = &code[HEADER..];
    while let Some(first) = rest.first() {
        let (one, after) = rest.split_at((first >> 16).max(1) as usize);
        instructions.push(one);
        rest = after;
    }
    // OpTypePointer: result, storage class, type.
    let pointers = instructions.iter().copied();
    let pointers = pointers.filter(|i| i[0] & 0xffff == POINTER);
    let (workgroup, other): (Vec<&[u32]>, Vec<&[u32]>) = pointers.partition(|i| i[2] == WORKGROUP);
    let only_workgroup =
        |id: u32| workgroup.iter().any(|i| i[3] == id) && other.iter().all(|i| i[3] != id);
    // OpDecorate: target, decoration, operands.
    let drop =
        |i: &[u32]| i[0] & 0xffff == DECORATE && i[2] == ARRAY_STRIDE && only_workgroup(i[1]);
    let kept = instructions.iter().filter(|i| !drop(i));
    let kept = kept.flat_map(|i| i.iter().copied());
    code[..HEADER].iter().copied().chain(kept).collect()
}
