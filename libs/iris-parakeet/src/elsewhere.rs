//! The same interface on processors the CPU side is not written for: loading always fails.

use crate::Boost;
use std::convert::Infallible;
use std::path::Path;
use std::time::Duration;

pub struct Recogniser(Infallible);

impl Recogniser {
    pub const MAX_SAMPLES: usize = 0;

    pub fn load(_dir: &Path, _boost: Option<Boost>) -> Result<Self, String> {
        Err("this CPU is not x86-64".into())
    }

    pub fn device(&self) -> &str {
        match self.0 {}
    }

    pub fn wake(&self, _time: Duration) {
        match self.0 {}
    }

    pub fn transcribe(&mut self, _audio: &[f32]) -> Result<String, String> {
        match self.0 {}
    }
}
