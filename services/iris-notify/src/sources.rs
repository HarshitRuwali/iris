//! The six sources. Each returns the notices of one pass.

use crate::config::Config;
use crate::core::{log, object, Notice, State};
use crate::deps::Deps;
use crate::when;
use serde_json::{Map, Value};

/// What the two once-a-day and once-a-week summaries both use.
mod summary {
    pub(super) use super::{text, wrap::due_at};
    pub(super) use crate::config::Config;
    pub(super) use crate::core::{Notice, State};
    pub(super) use crate::deps::Deps;
    pub(super) use crate::journal::{self, Counts};
    pub(super) use crate::when;
}

mod alerts;
mod meetings;
mod speaker;
mod t3;
pub mod weekly;
pub mod wrap;

/// One pass of one source.
pub fn collect(name: &str, cfg: &Config, deps: &dyn Deps, state: &mut State) -> Vec<Notice> {
    match name {
        "meetings" => meetings::collect(cfg, deps, state),
        "t3" => t3::collect(cfg, deps, state),
        "wrap" => wrap::collect(cfg, deps, state),
        "weekly" => weekly::collect(cfg, deps, state),
        "alerts" => alerts::collect(cfg, state),
        "speaker" => speaker::collect(deps, state),
        _ => {
            log(&format!("no source named {name}"));
            Vec::new()
        }
    }
}

/// The text under `key` of a section, `""` for anything else.
fn text<'a>(map: &'a Map<String, Value>, key: &str) -> &'a str {
    map.get(key).and_then(Value::as_str).unwrap_or_default()
}

/// Today's local date as `YYYY-MM-DD`.
fn today(deps: &dyn Deps) -> String {
    when::iso_day(when::at(deps.now()).days())
}

/// An object under a key of a section.
fn inner<'a>(map: &'a mut Map<String, Value>, key: &str) -> &'a mut Map<String, Value> {
    object(map, key)
}
