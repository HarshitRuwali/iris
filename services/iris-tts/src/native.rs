//! `--engine native`: Kokoro on Iris's own kernels (`libs/iris-kokoro`) behind sherpa-onnx's
//! text front end.

use crate::frontend::{utterances, write_echo_model};
use crate::load_sherpa;
use anyhow::{anyhow, Context, Result};
use iris_kokoro::{Kokoro, SAMPLE_RATE};
use iris_tts::audio::{shorten_pauses, wav_file};
use iris_tts::{write_atomic, Engine, Job, Synthesized};
use sherpa_onnx::OfflineTts;
use std::cell::RefCell;
use std::path::Path;
use std::time::Instant;

/// Spoken once at the start and dropped: long enough that the working memory a normal sentence
/// needs is there when the first one comes.
const WARM_UP: &str = "Ready to speak, and warmed up with a sentence of some length.";

pub struct NativeEngine {
    frontend: OfflineTts,
    kokoro: RefCell<Kokoro>,
}

impl NativeEngine {
    /// Load `<dir>/model.onnx` to run on `threads` threads, and the front end from the other
    /// files of `dir`.
    pub fn load(dir: &str, threads: i32) -> Result<Self> {
        let model = Path::new(dir).join("model.onnx");
        let threads = usize::try_from(threads).unwrap_or(1);
        let kokoro = Kokoro::load(&model, threads).map_err(|e| anyhow!(e))?;
        // sherpa-onnx reads its model from a file: a private one, gone once it is loaded.
        let echo = std::env::temp_dir().join(format!("iris-tts-echo-{}.onnx", std::process::id()));
        write_echo_model(&echo, kokoro.metadata()).context("cannot write the echo model")?;
        // The voice is set in the model's metadata, so every English word goes through espeak-ng
        // and the English lexicon would only cost memory.
        let lexicon = format!("{dir}/lexicon-zh.txt");
        let frontend = load_sherpa(dir, &echo.to_string_lossy(), lexicon, 1);
        let removed = std::fs::remove_file(&echo);
        let engine = Self {
            frontend: frontend?,
            kokoro: RefCell::new(kokoro),
        };
        removed.context("cannot remove the echo model")?;
        Ok(engine)
    }

    pub fn num_speakers(&self) -> i32 {
        self.frontend.num_speakers()
    }

    /// Speak [`WARM_UP`]; true when it worked.
    pub fn warm_up(&self, speaker: i32) -> bool {
        self.speak(WARM_UP, speaker, 1.0).is_ok()
    }

    fn speak(&self, text: &str, speaker: i32, speed: f32) -> Result<Vec<f32>, String> {
        let sentences = utterances(&self.frontend, text, speaker).ok_or("synthesis failed")?;
        let mut kokoro = self.kokoro.borrow_mut();
        let mut samples = Vec::new();
        for sentence in &sentences {
            let audio = kokoro.speak(&sentence.tokens, &sentence.style, speed)?;
            samples.extend(shorten_pauses(&audio, SAMPLE_RATE));
        }
        Ok(samples)
    }
}

impl Engine for NativeEngine {
    fn synthesize(&self, job: &Job) -> Result<Synthesized, String> {
        let started = Instant::now();
        let samples = self.speak(&job.text, job.speaker, job.speed)?;
        let synth_s = started.elapsed().as_secs_f64();
        if samples.is_empty() {
            return Err("the text produced no audio".to_string());
        }
        let file = wav_file(&samples, SAMPLE_RATE);
        write_atomic(&job.out, |tmp| std::fs::write(tmp, &file).is_ok())
            .map_err(|e| format!("could not write the output file: {e}"))?;
        Ok(Synthesized {
            audio_s: samples.len() as f64 / f64::from(SAMPLE_RATE),
            synth_s,
        })
    }
}
