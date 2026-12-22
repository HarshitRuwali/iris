//! The recogniser behind the listener: sherpa-onnx on the CPU, or the same Parakeet model on
//! the integrated GPU (`libs/iris-parakeet`) when `ASR_ENGINE=gpu` asks for it.
//!
//! The GPU engine is an optimisation, never a condition: when it cannot start (no GPU, no
//! access to it, another model) or fails later, the listener goes on with sherpa-onnx.

use anyhow::Result;
use iris_parakeet::Recogniser;
use sherpa_onnx::OfflineRecognizer;
use std::cell::{OnceCell, RefCell};
use std::time::Duration;

/// How long one [`Engine::wake`] lasts: two and a half chunks, so calling it with every chunk
/// keeps the GPU awake and stopping lets it rest.
const WAKE: Duration = Duration::from_millis(250);

/// What `ASR_ENGINE` asks for.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Wanted {
    Sherpa,
    Gpu,
}

impl Wanted {
    /// `sherpa` (also when unset or empty) or `gpu`.
    pub fn from_env(value: Option<&str>) -> Result<Self, String> {
        match value.map(str::trim) {
            None | Some("" | "sherpa") => Ok(Self::Sherpa),
            Some("gpu") => Ok(Self::Gpu),
            Some(other) => Err(format!("ASR_ENGINE is sherpa or gpu, not {other:?}")),
        }
    }
}

type LoadSherpa = Box<dyn Fn() -> Result<OfflineRecognizer>>;

pub struct Engine {
    gpu: RefCell<Option<Recogniser>>,
    /// Loaded at once without a GPU engine, else only when it is needed.
    sherpa: OnceCell<OfflineRecognizer>,
    load_sherpa: LoadSherpa,
}

impl Engine {
    /// Load the wanted engine and log which one it is when that is not the default. `load_gpu`
    /// runs only when the GPU is wanted.
    pub fn start(
        wanted: Wanted,
        load_gpu: impl FnOnce() -> Result<Recogniser, String>,
        load_sherpa: LoadSherpa,
    ) -> Result<Self> {
        let gpu = match (wanted == Wanted::Gpu).then(load_gpu) {
            Some(Ok(gpu)) => {
                eprintln!("ASR engine=gpu device={:?}", gpu.device());
                Some(gpu)
            }
            Some(Err(e)) => {
                eprintln!("ASR engine=gpu failed, using sherpa: {e}");
                None
            }
            None => None,
        };
        let engine = Self {
            gpu: RefCell::new(gpu),
            sherpa: OnceCell::new(),
            load_sherpa,
        };
        if engine.gpu.borrow().is_none() {
            engine.sherpa()?;
        }
        Ok(engine)
    }

    fn sherpa(&self) -> Result<&OfflineRecognizer> {
        if self.sherpa.get().is_none() {
            let _ = self.sherpa.set((self.load_sherpa)()?); // it was empty a line ago
        }
        self.sherpa
            .get()
            .ok_or_else(|| anyhow::anyhow!("no recogniser"))
    }

    /// The words of a complete utterance, by the GPU engine if there is one and the utterance is
    /// not too long for it; `None` tells the caller to use [`Engine::with_sherpa`]. An engine
    /// that fails is given up for good.
    pub fn try_gpu(&self, audio: &[f32]) -> Option<String> {
        if audio.len() > Recogniser::MAX_SAMPLES {
            return None;
        }
        let mut gpu = self.gpu.borrow_mut();
        match gpu.as_mut()?.transcribe(audio) {
            Ok(text) => Some(text),
            Err(e) => {
                eprintln!("ASR engine=gpu failed, using sherpa from now on: {e}");
                *gpu = None;
                None
            }
        }
    }

    /// Run `decode` with sherpa-onnx, loading it first if that was put off.
    pub fn with_sherpa(&self, decode: impl FnOnce(&OfflineRecognizer) -> String) -> String {
        match self.sherpa() {
            Ok(rec) => decode(rec),
            Err(e) => {
                eprintln!("ASR engine=sherpa failed: {e:#}");
                String::new()
            }
        }
    }

    /// An utterance is about to be decoded: keep the GPU from slowing down until then.
    pub fn wake(&self) {
        if let Some(gpu) = &*self.gpu.borrow() {
            gpu.wake(WAKE);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::{Engine, Wanted};

    #[test]
    fn the_gpu_engine_is_only_used_when_asked_for() {
        assert_eq!(Wanted::from_env(None), Ok(Wanted::Sherpa));
        assert_eq!(Wanted::from_env(Some("")), Ok(Wanted::Sherpa));
        assert_eq!(Wanted::from_env(Some("sherpa")), Ok(Wanted::Sherpa));
        assert_eq!(Wanted::from_env(Some(" gpu ")), Ok(Wanted::Gpu));
        assert!(Wanted::from_env(Some("GPU")).is_err());
    }

    #[test]
    fn without_a_gpu_engine_sherpa_is_loaded_at_once_and_its_failure_reported() {
        let none = || Err("no GPU here".to_string());
        let made = Engine::start(Wanted::Gpu, none, Box::new(|| anyhow::bail!("no model")));
        assert!(made.is_err_and(|e| e.to_string().contains("no model")));
        let never = || -> Result<_, String> { panic!("the GPU was not asked for") };
        let made = Engine::start(
            Wanted::Sherpa,
            never,
            Box::new(|| anyhow::bail!("no model")),
        );
        assert!(made.is_err());
    }
}
