//! The same interface on processors the kernels are not written for: loading always fails.

use std::convert::Infallible;
use std::path::Path;

pub struct Kokoro(Infallible);

impl Kokoro {
    pub fn load(_model: &Path, _threads: usize) -> Result<Self, String> {
        Err("this CPU is not x86-64".into())
    }

    pub fn metadata(&self) -> &[(String, String)] {
        match self.0 {}
    }

    pub fn without_noise(self) -> Self {
        self
    }

    pub fn speak(
        &mut self,
        _tokens: &[i64],
        _style: &[f32],
        _speed: f32,
    ) -> Result<Vec<f32>, String> {
        match self.0 {}
    }

    pub fn speak_traced(
        &mut self,
        _tokens: &[i64],
        _style: &[f32],
        _speed: f32,
        _see: &mut dyn FnMut(&str, &mut [f32], usize),
    ) -> Result<Vec<f32>, String> {
        match self.0 {}
    }
}
