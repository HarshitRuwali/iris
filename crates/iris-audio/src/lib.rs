//! Audio pipeline traits: wake word, voice activity detection, speech to text
//! and text to speech. Trait definitions only; implementations live elsewhere.

/// Wake word detector.
pub trait WakeWord {
    /// Feed one frame of 16-bit PCM samples; returns true when the wake word fires.
    fn process(&mut self, frame: &[i16]) -> bool;
}

/// Voice activity detector.
pub trait Vad {
    /// Feed one frame of 16-bit PCM samples; returns true if speech is present.
    fn is_speech(&mut self, frame: &[i16]) -> bool;
}

/// Speech to text.
pub trait Stt {
    /// Transcribe a complete utterance of 16-bit PCM samples.
    fn transcribe(&mut self, samples: &[i16]) -> String;
}

/// Text to speech.
pub trait Tts {
    /// Synthesise `text` into 16-bit PCM samples.
    fn synthesize(&mut self, text: &str) -> Vec<i16>;
}
