//! What sherpa-onnx does to the audio of a sentence after the model: it shortens long pauses
//! and writes 16-bit WAV files. The native engine must do both the same way to sound the same.

/// One sentence, ready for the model.
#[derive(Debug, Clone, PartialEq)]
pub struct Utterance {
    pub tokens: Vec<i64>,
    pub style: Vec<f32>,
}

/// Samples up to this level count as silence.
const QUIET: f32 = 0.01;
/// Pauses at least this long are shortened, to this share of their length.
const PAUSE_S: f32 = 0.2;
const KEEP: f32 = 0.2;

/// `samples` with every pause of [`PAUSE_S`] or more cut to [`KEEP`] of its length, keeping its
/// beginning. The same rule as `GeneratedAudio::ScaleSilence` of sherpa-onnx, whose last pause
/// must be longer than the limit rather than reach it.
pub fn shorten_pauses(samples: &[f32], sample_rate: u32) -> Vec<f32> {
    let limit = (sample_rate as f32 * PAUSE_S) as usize;
    let mut out = Vec::with_capacity(samples.len());
    let mut at = 0;
    while at < samples.len() {
        let quiet = samples[at..]
            .iter()
            .take_while(|x| x.abs() <= QUIET)
            .count();
        let ends_here = at + quiet == samples.len();
        let long = quiet >= limit + usize::from(ends_here);
        let kept = if long {
            (quiet as f32 * KEEP) as usize
        } else {
            quiet
        };
        out.extend_from_slice(&samples[at..at + kept]);
        at += quiet;
        let loud = samples[at..].iter().take_while(|x| x.abs() > QUIET).count();
        out.extend_from_slice(&samples[at..at + loud]);
        at += loud;
    }
    out
}

/// A mono 16-bit WAV file of `samples`.
pub fn wav_file(samples: &[f32], sample_rate: u32) -> Vec<u8> {
    const HEADER: u32 = 44;
    let size = u32::try_from(samples.len() * 2).unwrap_or(u32::MAX - HEADER);
    let mut out = Vec::with_capacity(samples.len() * 2 + HEADER as usize);
    out.extend(b"RIFF");
    out.extend((size + HEADER - 8).to_le_bytes());
    out.extend(b"WAVEfmt ");
    out.extend(16u32.to_le_bytes()); // length of the format description
    out.extend(1u16.to_le_bytes()); // PCM
    out.extend(1u16.to_le_bytes()); // one channel
    out.extend(sample_rate.to_le_bytes());
    out.extend((sample_rate * 2).to_le_bytes()); // bytes per second
    out.extend(2u16.to_le_bytes()); // bytes per sample
    out.extend(16u16.to_le_bytes()); // bits per sample
    out.extend(b"data");
    out.extend(size.to_le_bytes());
    for x in samples {
        let level = ((x * 32767.0) as i32).clamp(i32::from(i16::MIN), i32::from(i16::MAX));
        out.extend((level as i16).to_le_bytes());
    }
    out
}

#[cfg(test)]
mod tests {
    use super::{shorten_pauses, wav_file};

    /// Runs of (length, level) as samples, each sample slightly different.
    fn clip(parts: &[(usize, f32)]) -> Vec<f32> {
        let mut n = 0.0;
        let mut samples = Vec::new();
        for (len, level) in parts {
            for _ in 0..*len {
                n += 1e-9;
                samples.push(level + n);
            }
        }
        samples
    }

    #[test]
    fn long_pauses_keep_their_first_fifth() {
        // 1000 samples a second: 200 samples are a pause.
        let x = clip(&[(50, 0.5), (300, 0.0), (40, -0.5), (199, 0.0), (10, 0.3)]);
        let y = shorten_pauses(&x, 1000);
        let want = [&x[..110], &x[350..]].concat();
        assert_eq!(y, want);
    }

    #[test]
    fn a_pause_of_exactly_the_limit_counts_unless_it_is_the_last() {
        let inner = clip(&[(200, 0.0), (5, 0.5)]);
        assert_eq!(shorten_pauses(&inner, 1000).len(), 45);
        let last = clip(&[(5, 0.5), (200, 0.0)]);
        assert_eq!(shorten_pauses(&last, 1000), last);
        let longer = clip(&[(5, 0.5), (205, 0.0)]);
        assert_eq!(shorten_pauses(&longer, 1000).len(), 46);
    }

    #[test]
    fn wav_files_have_the_right_header_and_samples() {
        let file = wav_file(&[0.0, 0.5, -0.5, 2.0, -2.0], 24_000);
        let mut want = b"RIFF\x2e\0\0\0WAVEfmt \x10\0\0\0\x01\0\x01\0".to_vec();
        want.extend(b"\xc0\x5d\0\0\x80\xbb\0\0\x02\0\x10\0data\x0a\0\0\0");
        for level in [0i16, 16383, -16383, 32767, -32768] {
            want.extend(level.to_le_bytes());
        }
        assert_eq!(file, want);
    }

    #[test]
    fn nothing_and_no_pause_stay_as_they_are() {
        assert!(shorten_pauses(&[], 1000).is_empty());
        let x = clip(&[(10, 0.0), (400, 0.2), (150, 0.0)]);
        assert_eq!(shorten_pauses(&x, 1000), x);
    }
}
