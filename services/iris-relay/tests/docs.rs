//! The runbook and the crate say the same about the program.
//!
//! `docs/voice/development.md` ("Watching the relay with iris-relay") is where the line, the
//! routes, the options and the settings are explained for the person running the shadow. This test
//! reads it and fails when the program has a field, a route, an option or a variable the runbook
//! does not name, so a change to one cannot leave the other behind.

use iris_core::probe::repo_root;
use iris_relay::cli::{OPTIONS, USAGE};
use iris_relay::decide::Route;
use iris_relay::line::ShadowLine;
use iris_relay::settings::VARIABLES;
use std::path::PathBuf;

fn root() -> PathBuf {
    repo_root(env!("CARGO_MANIFEST_DIR"))
}

/// The runbook section about this program.
fn runbook() -> String {
    let text = std::fs::read_to_string(root().join("docs").join("voice").join("development.md"))
        .expect("development.md");
    let start = text
        .find("## Watching the relay with iris-relay")
        .expect("the runbook section");
    let rest = &text[start + 3..];
    let end = rest.find("\n## ").map_or(rest.len(), |at| at + 1);
    rest[..end].to_string()
}

/// The keys of a rendered line, in order.
fn fields() -> Vec<String> {
    ShadowLine::bare(1, 1, "gone")
        .render()
        .strip_prefix("shadow: ")
        .unwrap_or_default()
        .split(' ')
        .filter_map(|kv| kv.split_once('=').map(|(k, _)| k.to_string()))
        .collect()
}

#[test]
fn the_runbook_names_every_field_in_order_and_every_route() {
    let doc = runbook();
    let keys = fields();
    assert_eq!(keys.len(), 19, "{keys:?}");
    let mut from = doc.find("| Field | Meaning |").expect("the field table");
    for key in &keys {
        let at = doc[from..].find(&format!("`{key}`")).unwrap_or_else(|| {
            panic!("the runbook's field table lacks `{key}` (or has it out of order)")
        });
        from += at + key.len();
    }
    for route in Route::ALL {
        assert!(
            doc.contains(&format!("`{}`", route.as_str())),
            "{}",
            route.as_str()
        );
    }
    for word in [
        "announce",
        "announce:dropped:<why>",
        "announce:test",
        "unreadable:<why>",
        "gone",
        "test:",
    ] {
        assert!(doc.contains(&format!("`{word}`")), "{word}");
    }
}

#[test]
fn the_runbook_names_every_option_and_variable_and_how_to_start() {
    let doc = runbook();
    for option in OPTIONS {
        assert!(
            doc.contains(option),
            "the runbook does not mention {option}"
        );
        assert!(
            USAGE.contains(option),
            "the usage text does not show {option}"
        );
    }
    for name in VARIABLES {
        assert!(
            doc.contains(&format!("`{name}`")),
            "the runbook does not name `{name}`"
        );
    }
    for name in [
        "systemctl --user enable --now iris-relay-shadow",
        "iris-relay compare",
        "status=226/NAMESPACE",
    ] {
        assert!(doc.contains(name), "the runbook does not mention {name}");
    }
}

#[test]
fn the_crate_documentation_names_the_same_fields() {
    let line = std::fs::read_to_string(
        PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .join("src")
            .join("line.rs"),
    )
    .expect("line.rs");
    for key in fields() {
        assert!(line.contains(&format!("`{key}`")), "line.rs lacks {key}");
    }
}
