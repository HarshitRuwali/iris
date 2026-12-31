//! iris-corpus: keep the owner's own speech from the desk microphone as training audio.
//!
//! usage: iris-corpus <speaker-model.onnx> <silero_vad.onnx>
//!        iris-corpus --score <speaker-model.onnx> <file.wav>...   (prints each file's score)
//!        iris-corpus --serve <speaker-model.onnx> <socket>         (scores files on request)
//!
//! stdin is s16le mono 16 kHz (the unit pipes `pw-record` into it, a second reader of the
//! microphone next to iris-listen). The Silero VAD cuts the stream into stretches of speech.
//! Each one of at least `CORPUS_MIN_S` seconds gets a speaker embedding (NeMo speakernet through
//! sherpa-onnx), centred on the cohort mean and compared with the owner's voiceprint. A stretch
//! that scores above `CORPUS_THRESHOLD` is written to `CORPUS_DIR/clips/<unix ms>.wav` (mode
//! 0600) with one line in `CORPUS_DIR/index.jsonl` (`ms`, `s`, `score`). Everything else is
//! dropped in memory: other voices, the TV, music and Iris herself are never written to disk by this tool (`ROOM_DIR` is a separate log).
//! No transcript is made or logged.
//!
//! Settings (environment):
//!
//! | Variable | Default | Meaning |
//! |---|---|---|
//! | `CORPUS_DIR` | required | Where kept clips and the index go. Created with mode 0700. |
//! | `ENROLL_DIR` | required | WAV files (16 kHz mono 16-bit) of the owner; their mean embedding is the voiceprint. |
//! | `COHORT_MEAN` | required | Text file with the cohort mean embedding, one number per line, subtracted before scoring. |
//! | `CORPUS_THRESHOLD` | `0.55` | Keep a stretch when its centred cosine score is above this. |
//! | `CORPUS_MIN_S` | `1.5` | Shorter stretches are dropped (too short to tell the speaker). |
//! | `CORPUS_KEEP_DAYS` | `30` | Clips older than this are deleted (checked at start and hourly). |
//! | `CORPUS_MAX_GB` | `5` | Keep nothing new while `clips/` holds more than this. |
//! | `CORPUS_PAUSE_FILE` | `~/.config/iris/corpus-paused` | While this file exists nothing is kept. |
//!
//! Output on stdout: `READY ...` once, then one `HOUR ...` line per hour (and `END ...` when the
//! stream closes) with counts (kept, seconds kept, dropped as another voice, too short, paused,
//! full) and a histogram of the scores in tenths, so the threshold can be tuned without keeping
//! any rejected audio.
//!
//! `--serve` loads the voiceprint once and answers on a Unix socket (bound under a hidden name,
//! made mode 0600 and renamed into place, which replaces a stale socket; a path that holds anything
//! but a socket is refused and left alone): one client at a time, each with 2 s to send its line
//! and 2 s to take the answer, and one that does not is closed and the next is served. Each connection sends one line, the absolute path of a WAV file under
//! `VOICEPRINT_ROOT` (default `~/.local/share/iris`), and gets one line back: the score with
//! three decimals, `none` when the audio is too short to embed, or `error <reason>`. The voice
//! relay asks it whether a request was his voice (docs/voice-loop.md, "The voiceprint gate").
//!
//! `VOICEPRINT_SET` (unset or `off` by default) points `--serve` and `--score` at a voiceprint set
//! built by `tools/voiceprint/build.py`: another speaker model, several voiceprints (the score is
//! the best of them) and a linear map that puts the scores near the default scale. What a
//! threshold accepts still differs. A set that cannot be loaded, its model included, is reported
//! and the default voiceprint is used. The collector never reads it.

use anyhow::{anyhow, bail, Context, Result};
use iris_listen::{now_ms, silero_vad_config, wav_bytes, SR};
use sherpa_onnx::{
    SpeakerEmbeddingExtractor, SpeakerEmbeddingExtractorConfig, VoiceActivityDetector,
};
use std::io::{Read, Write};
use std::os::unix::fs::PermissionsExt;
use std::os::unix::fs::{DirBuilderExt, FileTypeExt, OpenOptionsExt};
use std::os::unix::net::{UnixListener, UnixStream};
use std::path::{Path, PathBuf};
use std::time::{Duration, Instant};

const HOUR_MS: u128 = 3_600_000;
const DAY_MS: u128 = 24 * HOUR_MS;

/// Samples after which the VAD is reset at the next quiet moment (one hour), and after which it
/// is reset even in the middle of speech (twelve hours). sherpa-onnx 1.13.8 counts the samples a
/// VAD has heard since its last reset in an `i32`: past `i32::MAX` (37.3 hours at 16 kHz) it
/// writes outside its buffer and the process dies.
const VAD_RESET_QUIET: u64 = 3600 * SR as u64;
const VAD_RESET_ALWAYS: u64 = 12 * VAD_RESET_QUIET;

/// What happens to one stretch of speech.
#[derive(Debug, PartialEq)]
enum Verdict {
    Keep,
    Other,
    Short,
    Paused,
    Full,
}

/// Whether a VAD that has heard `samples` since its last reset is due for another one.
fn vad_reset_due(samples: u64, speaking: bool) -> bool {
    samples >= VAD_RESET_ALWAYS || (samples >= VAD_RESET_QUIET && !speaking)
}

/// Decide for a stretch of `secs` seconds. `score` is computed only when it is needed, so a
/// paused or full collector and a short stretch cost no embedding.
fn decide(
    secs: f32,
    paused: bool,
    full: bool,
    min_s: f32,
    threshold: f32,
    score: impl FnOnce() -> Option<f32>,
) -> (Verdict, Option<f32>) {
    if paused {
        return (Verdict::Paused, None);
    }
    if secs < min_s {
        return (Verdict::Short, None);
    }
    if full {
        return (Verdict::Full, None);
    }
    match score() {
        Some(s) if s > threshold => (Verdict::Keep, Some(s)),
        s => (Verdict::Other, s),
    }
}

fn l2(v: &mut [f32]) {
    let n = v.iter().map(|x| x * x).sum::<f32>().sqrt().max(1e-9);
    v.iter_mut().for_each(|x| *x /= n);
}

/// L2-normalise `e`, subtract the cohort mean `mu`, L2-normalise again (the scoring the
/// threshold was calibrated with).
fn centre(e: &[f32], mu: &[f32]) -> Vec<f32> {
    let mut v = e.to_vec();
    l2(&mut v);
    v.iter_mut().zip(mu).for_each(|(x, m)| *x -= m);
    l2(&mut v);
    v
}

fn dot(a: &[f32], b: &[f32]) -> f32 {
    a.iter().zip(b).map(|(x, y)| x * y).sum()
}

/// The cohort mean: one number per line, blank lines ignored.
fn parse_mean(text: &str) -> Result<Vec<f32>> {
    text.lines()
        .map(str::trim)
        .filter(|l| !l.is_empty())
        .map(|l| {
            l.parse::<f32>()
                .with_context(|| format!("bad number {l:?}"))
        })
        .collect()
}

/// Clip file names (`<unix ms>.wav`) older than `keep_ms` at `now`.
fn expired(names: &[String], now: u128, keep_ms: u128) -> Vec<&String> {
    names
        .iter()
        .filter(|n| {
            n.strip_suffix(".wav")
                .and_then(|ms| ms.parse::<u128>().ok())
                .is_some_and(|ms| ms + keep_ms < now)
        })
        .collect()
}

/// Score histogram bucket in tenths, scores below 0 in bucket 0 and 1.0 in bucket 9.
fn bucket(score: f32) -> usize {
    ((score.max(0.0) * 10.0) as usize).min(9)
}

/// Read a 16-bit PCM WAV (any header layout with a `data` chunk) as float samples.
fn read_wav(path: &Path) -> Result<Vec<f32>> {
    let b = std::fs::read(path)?;
    if b.len() < 12 || &b[..4] != b"RIFF" || &b[8..12] != b"WAVE" {
        bail!("{} is not a WAV file", path.display());
    }
    let mut i = 12;
    while i + 8 <= b.len() {
        let id = &b[i..i + 4];
        let n = u32::from_le_bytes([b[i + 4], b[i + 5], b[i + 6], b[i + 7]]) as usize;
        if id == b"data" {
            let end = (i + 8 + n).min(b.len());
            return Ok(b[i + 8..end]
                .as_chunks::<2>()
                .0
                .iter()
                .map(|c| i16::from_le_bytes([c[0], c[1]]) as f32 / 32768.0)
                .collect());
        }
        i += 8 + n + (n & 1);
    }
    bail!("{} has no data chunk", path.display())
}

fn env_f32(name: &str, default: f32) -> Result<f32> {
    match std::env::var(name) {
        Ok(v) => v
            .trim()
            .parse::<f32>()
            .ok()
            .filter(|x| x.is_finite() && *x >= 0.0)
            .ok_or_else(|| anyhow!("{name} must be a number of 0 or more, got {v:?}")),
        Err(_) => Ok(default),
    }
}

fn env_path(name: &str) -> Result<PathBuf> {
    std::env::var_os(name)
        .filter(|v| !v.is_empty())
        .map(PathBuf::from)
        .ok_or_else(|| anyhow!("{name} is required"))
}

struct Speaker {
    ex: SpeakerEmbeddingExtractor,
    mu: Vec<f32>,
    /// One voiceprint by default; a set may hold one per recording condition.
    prints: Vec<Vec<f32>>,
    /// The linear map from the best cosine to the reported score (1 and 0 by default).
    scale: f32,
    offset: f32,
}

impl Speaker {
    fn embed(&self, audio: &[f32]) -> Option<Vec<f32>> {
        let s = self.ex.create_stream()?;
        s.accept_waveform(SR, audio);
        s.input_finished();
        if !self.ex.is_ready(&s) {
            return None;
        }
        self.ex.compute(&s)
    }

    fn score(&self, audio: &[f32]) -> Option<f32> {
        let e = centre(&self.embed(audio)?, &self.mu);
        Some(self.scale * best(&e, &self.prints) + self.offset)
    }

    /// The voiceprint of the WAV files in `dir`: their mean centred embedding, length 1.
    fn voiceprint(&self, dir: &Path) -> Result<(Vec<f32>, usize)> {
        let files = wav_files(dir)?;
        if files.is_empty() {
            bail!("{} has no .wav files", dir.display());
        }
        let mut sum = vec![0f32; self.mu.len()];
        for f in &files {
            let e = self
                .embed(&read_wav(f)?)
                .ok_or_else(|| anyhow!("no embedding for {}", f.display()))?;
            centre(&e, &self.mu)
                .iter()
                .zip(sum.iter_mut())
                .for_each(|(x, s)| *s += x);
        }
        l2(&mut sum);
        Ok((sum, files.len()))
    }
}

/// The highest cosine between `e` and one of the voiceprints.
fn best(e: &[f32], prints: &[Vec<f32>]) -> f32 {
    prints
        .iter()
        .map(|p| dot(e, p))
        .fold(f32::NEG_INFINITY, f32::max)
}

/// The `.wav` files directly in `dir`, sorted.
fn wav_files(dir: &Path) -> Result<Vec<PathBuf>> {
    let mut files: Vec<PathBuf> = std::fs::read_dir(dir)
        .with_context(|| format!("cannot read {}", dir.display()))?
        .filter_map(|e| e.ok().map(|e| e.path()))
        .filter(|p| p.extension().is_some_and(|x| x == "wav"))
        .collect();
    files.sort();
    Ok(files)
}

/// The speaker model alone.
fn extractor(model: &str) -> Result<SpeakerEmbeddingExtractor> {
    SpeakerEmbeddingExtractor::create(&SpeakerEmbeddingExtractorConfig {
        model: Some(model.to_string()),
        num_threads: 1,
        debug: false,
        provider: Some("cpu".into()),
    })
    .ok_or_else(|| anyhow!("SpeakerEmbeddingExtractor::create failed for {model}"))
}

/// The model with its cohort mean loaded, and no voiceprint yet.
fn load_model(model: &str, mean: &Path) -> Result<Speaker> {
    let ex = extractor(model)?;
    let mu = parse_mean(&std::fs::read_to_string(mean)?)?;
    if mu.len() as i32 != ex.dim() {
        bail!(
            "COHORT_MEAN has {} numbers, the model gives {}",
            mu.len(),
            ex.dim()
        );
    }
    Ok(Speaker {
        ex,
        mu,
        prints: vec![],
        scale: 1.0,
        offset: 0.0,
    })
}

fn load_speaker(model: &str, enroll: &Path, mean: &Path) -> Result<Speaker> {
    let mut sp = load_model(model, mean)?;
    let (print, n) = sp
        .voiceprint(enroll)
        .with_context(|| format!("ENROLL_DIR {}", enroll.display()))?;
    sp.prints = vec![print];
    println!("READY enroll_clips={n} dim={}", sp.mu.len());
    Ok(sp)
}

/// What `set.txt` of a voiceprint set says.
#[derive(Debug, PartialEq)]
struct SetConfig {
    model: PathBuf,
    scale: f32,
    offset: f32,
}

/// `set.txt`: one `key value` per line, `#` starts a comment. `model` is required (a relative
/// path is relative to the set), `scale` (more than 0) and `offset` default to 1 and 0. An
/// unknown key is refused.
fn parse_set(text: &str, dir: &Path) -> Result<SetConfig> {
    let (mut model, mut scale, mut offset) = (None, 1.0f32, 0.0f32);
    let number = |v: &str| {
        v.parse::<f32>()
            .ok()
            .filter(|x| x.is_finite())
            .ok_or_else(|| anyhow!("bad number {v:?}"))
    };
    for line in text.lines() {
        let line = line.trim();
        if line.is_empty() || line.starts_with('#') {
            continue;
        }
        let (key, value) = line.split_once(' ').unwrap_or((line, ""));
        let value = value.trim();
        match key {
            "model" if !value.is_empty() => model = Some(dir.join(value)),
            "scale" => scale = number(value)?,
            "offset" => offset = number(value)?,
            _ => bail!("set.txt: bad line {line:?}"),
        }
    }
    if scale <= 0.0 {
        bail!("set.txt: scale must be more than 0");
    }
    Ok(SetConfig {
        model: model.ok_or_else(|| anyhow!("set.txt names no model"))?,
        scale,
        offset,
    })
}

/// The voiceprints of a set: one per folder under `enroll/`, or one of the files directly in
/// it when it has no folders.
fn enroll_groups(dir: &Path) -> Result<Vec<PathBuf>> {
    let mut groups: Vec<PathBuf> = std::fs::read_dir(dir)
        .with_context(|| format!("cannot read {}", dir.display()))?
        .filter_map(|e| e.ok().map(|e| e.path()))
        .filter(|p| p.is_dir())
        .collect();
    groups.sort();
    if groups.is_empty() {
        groups.push(dir.to_path_buf());
    }
    Ok(groups)
}

/// `iris-corpus --check-model <model>`: load the model and exit. For `load_set` only.
const CHECK_MODEL: &str = "--check-model";

/// Run `check` in a process of its own: sherpa-onnx kills the process on a model it cannot read
/// (a cut-off download, a model of another kind), and that must not take the scorer with it.
fn survives(check: &mut std::process::Command) -> Result<()> {
    let status = check
        .stdin(std::process::Stdio::null())
        .stdout(std::process::Stdio::null())
        .status()?;
    if !status.success() {
        bail!("the model check ended with {status}");
    }
    Ok(())
}

/// Load a voiceprint set (`set.txt`, `cohort-mean.txt`, `enroll/`).
fn load_set(dir: &Path) -> Result<Speaker> {
    let set = parse_set(&std::fs::read_to_string(dir.join("set.txt"))?, dir)?;
    if !set.model.is_file() {
        bail!("no model at {}", set.model.display());
    }
    survives(
        std::process::Command::new(std::env::current_exe()?)
            .arg(CHECK_MODEL)
            .arg(&set.model),
    )
    .with_context(|| format!("cannot load {}", set.model.display()))?;
    let mut sp = load_model(&set.model.to_string_lossy(), &dir.join("cohort-mean.txt"))?;
    let mut clips = 0;
    for group in enroll_groups(&dir.join("enroll"))? {
        let (print, n) = sp.voiceprint(&group)?;
        sp.prints.push(print);
        clips += n;
    }
    sp.scale = set.scale;
    sp.offset = set.offset;
    println!(
        "READY set voiceprints={} enroll_clips={clips} dim={}",
        sp.prints.len(),
        sp.mu.len()
    );
    Ok(sp)
}

/// The set `VOICEPRINT_SET` names; unset, empty and `off` mean none.
fn set_dir(value: Option<std::ffi::OsString>) -> Option<PathBuf> {
    value
        .filter(|v| !v.is_empty() && v != "off")
        .map(PathBuf::from)
}

/// The voiceprint `--serve` and `--score` use: the set of `VOICEPRINT_SET` when it loads, and
/// otherwise `model` with `ENROLL_DIR` and `COHORT_MEAN`, so that a broken set never leaves
/// the gate without a scorer.
fn load_scorer(model: &str) -> Result<Speaker> {
    if let Some(dir) = set_dir(std::env::var_os("VOICEPRINT_SET")) {
        match load_set(&dir) {
            Ok(sp) => return Ok(sp),
            Err(e) => eprintln!("VOICEPRINT_SET unusable, using the default voiceprint: {e:#}"),
        }
    }
    load_speaker(model, &env_path("ENROLL_DIR")?, &env_path("COHORT_MEAN")?)
}

fn build_vad(model: &str) -> Result<VoiceActivityDetector> {
    VoiceActivityDetector::create(&silero_vad_config(model, 0.5, 0.25, 20.0), 60.0)
        .ok_or_else(|| anyhow!("VoiceActivityDetector::create failed"))
}

#[derive(Default)]
struct Hour {
    kept: u32,
    kept_s: f32,
    other: u32,
    short: u32,
    paused: u32,
    full: u32,
    hist: [u32; 10],
}

impl Hour {
    fn line(&self) -> String {
        format!(
            "kept={} kept_s={:.0} other={} short={} paused={} full={} hist={:?}",
            self.kept, self.kept_s, self.other, self.short, self.paused, self.full, self.hist
        )
    }
}

struct Store {
    clips: PathBuf,
    index: PathBuf,
    keep_ms: u128,
    max_bytes: u64,
    full: bool,
}

impl Store {
    fn open(dir: &Path, keep_days: f32, max_gb: f32) -> Result<Store> {
        let clips = dir.join("clips");
        std::fs::DirBuilder::new()
            .recursive(true)
            .mode(0o700)
            .create(&clips)?;
        let mut s = Store {
            clips,
            index: dir.join("index.jsonl"),
            keep_ms: (keep_days as f64 * DAY_MS as f64) as u128,
            max_bytes: (max_gb as f64 * 1e9) as u64,
            full: false,
        };
        s.tidy();
        Ok(s)
    }

    /// Delete expired clips and recheck the size cap.
    fn tidy(&mut self) {
        let names: Vec<String> = std::fs::read_dir(&self.clips)
            .map(|d| {
                d.filter_map(|e| e.ok()?.file_name().into_string().ok())
                    .collect()
            })
            .unwrap_or_default();
        for n in expired(&names, now_ms(), self.keep_ms) {
            let _ = std::fs::remove_file(self.clips.join(n));
        }
        let bytes: u64 = std::fs::read_dir(&self.clips)
            .map(|d| {
                d.filter_map(|e| e.ok()?.metadata().ok())
                    .map(|m| m.len())
                    .sum()
            })
            .unwrap_or(0);
        let full = bytes > self.max_bytes;
        if full && !self.full {
            println!("FULL clips hold {bytes} bytes, keeping nothing new");
        }
        self.full = full;
    }

    fn keep(&self, audio: &[f32], score: f32) -> Result<()> {
        let mut ms = now_ms();
        while self.clips.join(format!("{ms}.wav")).exists() {
            ms += 1;
        }
        std::fs::OpenOptions::new()
            .write(true)
            .create_new(true)
            .mode(0o600)
            .open(self.clips.join(format!("{ms}.wav")))?
            .write_all(&wav_bytes(audio))?;
        let line = format!(
            "{{\"ms\":{ms},\"s\":{:.2},\"score\":{score:.3}}}\n",
            audio.len() as f32 / SR as f32
        );
        std::fs::OpenOptions::new()
            .append(true)
            .create(true)
            .mode(0o600)
            .open(&self.index)?
            .write_all(line.as_bytes())?;
        Ok(())
    }
}

/// The default pause file: `~/.config/iris/corpus-paused`.
fn pause_file() -> PathBuf {
    std::env::var_os("CORPUS_PAUSE_FILE")
        .filter(|v| !v.is_empty())
        .map(PathBuf::from)
        .unwrap_or_else(|| {
            PathBuf::from(std::env::var("HOME").unwrap_or_default())
                .join(".config/iris/corpus-paused")
        })
}

/// Little-endian 16-bit samples as floats in -1.0 to 1.0.
fn pcm_to_f32(buf: &[u8]) -> Vec<f32> {
    buf.as_chunks::<2>()
        .0
        .iter()
        .map(|b| i16::from_le_bytes(*b) as f32 / 32768.0)
        .collect()
}

/// The clip store in `CORPUS_DIR`, with its retention and size cap.
fn open_store() -> Result<Store> {
    Store::open(
        &env_path("CORPUS_DIR")?,
        env_f32("CORPUS_KEEP_DAYS", 30.0)?,
        env_f32("CORPUS_MAX_GB", 5.0)?,
    )
}

/// `--score`: print the score of each whole WAV file, keeping nothing.
fn print_scores(model: &str, files: &[String]) -> Result<()> {
    let speaker = load_scorer(model)?;
    for f in files {
        let score = speaker.score(&read_wav(Path::new(f))?);
        println!("{} {f}", score.map_or("none".into(), |s| format!("{s:.3}")));
    }
    Ok(())
}

/// The longest request line `--serve` reads: a path, never more.
const SERVE_LINE_MAX: u64 = 4096;

/// Why `path` may not be scored by `--serve`, or None: it must be absolute, end in `.wav` and
/// resolve (symlinks followed) to a file under `root`.
fn serve_refusal(path: &str, root: &Path) -> Option<String> {
    let p = Path::new(path);
    if !p.is_absolute() || p.extension().is_none_or(|x| x != "wav") {
        return Some("not an absolute .wav path".into());
    }
    match (p.canonicalize(), root.canonicalize()) {
        (Ok(f), Ok(r)) if f.starts_with(&r) && f.is_file() => None,
        (Ok(_), Ok(_)) => Some("outside VOICEPRINT_ROOT".into()),
        _ => Some("no such file".into()),
    }
}

/// The reply line of `--serve` for one request line.
fn serve_answer(speaker: &Speaker, line: &str, root: &Path) -> String {
    let path = line.trim();
    if let Some(why) = serve_refusal(path, root) {
        return format!("error {why}");
    }
    match read_wav(Path::new(path)) {
        Ok(audio) => speaker
            .score(&audio)
            .map_or("none".into(), |s| format!("{s:.3}")),
        Err(e) => format!("error {e}"),
    }
}

/// The directory `--serve` may read WAV files from: env VOICEPRINT_ROOT, default
/// `~/.local/share/iris`.
fn serve_root() -> Result<PathBuf> {
    if let Some(r) = std::env::var_os("VOICEPRINT_ROOT") {
        return Ok(PathBuf::from(r));
    }
    let home = std::env::var_os("HOME").ok_or_else(|| anyhow!("HOME unset"))?;
    Ok(PathBuf::from(home).join(".local/share/iris"))
}

/// The hidden name `socket` is bound under before it is renamed into place: `.<name>.<pid>.tmp`
/// beside it.
fn staging_name(socket: &Path) -> PathBuf {
    let name = socket
        .file_name()
        .map_or_else(String::new, |n| n.to_string_lossy().into_owned());
    socket.with_file_name(format!(".{name}.{}.tmp", std::process::id()))
}

/// A Unix socket listening at `socket`, with mode 0600 from the moment it has that name: it is
/// bound under a hidden name, made 0600 and only then renamed over `socket`, which replaces a
/// stale socket file in one step. Anything at `socket` that is not a socket (a file, a directory,
/// a symlink) is never touched and is an error.
fn bind_private(socket: &str) -> Result<UnixListener> {
    let target = Path::new(socket);
    match std::fs::symlink_metadata(target) {
        Ok(found) if !found.file_type().is_socket() => bail!("{socket} exists and is not a socket"),
        Ok(_) => {}
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => {}
        Err(e) => return Err(e).with_context(|| format!("look at {socket}")),
    }
    let staging = staging_name(target);
    let _ = std::fs::remove_file(&staging);
    let listener =
        UnixListener::bind(&staging).with_context(|| format!("bind {}", staging.display()))?;
    let private = std::fs::Permissions::from_mode(0o600);
    let named = std::fs::set_permissions(&staging, private)
        .and_then(|()| std::fs::rename(&staging, target));
    if let Err(e) = named {
        let _ = std::fs::remove_file(&staging);
        return Err(e).with_context(|| format!("make {socket} private"));
    }
    Ok(listener)
}

/// How long `--serve` gives one client to send its line and, apart, to take the answer.
const SERVE_IO: Duration = Duration::from_secs(2);

/// Whether `e` is what a socket read or write gives when its timeout ran out.
fn timed_out(e: &std::io::Error) -> bool {
    matches!(
        e.kind(),
        std::io::ErrorKind::WouldBlock | std::io::ErrorKind::TimedOut
    )
}

/// Read one request line from `conn`: at most [`SERVE_LINE_MAX`] bytes, up to the newline, all
/// within `limit` from now. A client that sends a byte every second is cut off like one that
/// sends nothing: the deadline is for the whole line, not for each read.
fn read_request(conn: &UnixStream, limit: Duration) -> std::io::Result<String> {
    let deadline = Instant::now() + limit;
    let mut line: Vec<u8> = Vec::new();
    let mut chunk = [0u8; 256];
    while line.len() < SERVE_LINE_MAX as usize && !line.contains(&b'\n') {
        let left = deadline.saturating_duration_since(Instant::now());
        if left.is_zero() {
            return Err(std::io::ErrorKind::TimedOut.into());
        }
        conn.set_read_timeout(Some(left))?;
        let got = (&*conn).read(&mut chunk)?;
        if got == 0 {
            break;
        }
        line.extend_from_slice(&chunk[..got]);
    }
    let end = line
        .iter()
        .position(|&b| b == b'\n')
        .map_or(line.len(), |i| i + 1);
    String::from_utf8(line[..end].to_vec())
        .map_err(|_| std::io::Error::new(std::io::ErrorKind::InvalidData, "request is not UTF-8"))
}

/// Serve one client: read its line ([`read_request`]) and write back what `answer` makes of it.
/// A client that does not send its line in `limit`, or does not take the reply in `limit`, is
/// closed and left behind, so the next one is served.
fn serve_conn(mut conn: UnixStream, limit: Duration, answer: impl Fn(&str) -> String) {
    if let Err(e) = conn.set_write_timeout(Some(limit)) {
        eprintln!("serve: cannot set a write timeout: {e}");
        return;
    }
    let reply = match read_request(&conn, limit) {
        Ok(line) => answer(&line),
        Err(e) if timed_out(&e) => {
            eprintln!("serve: no request line within {limit:?}, client closed");
            return;
        }
        Err(e) => format!("error {e}"),
    };
    if let Err(e) = writeln!(conn, "{reply}") {
        eprintln!("serve: reply failed: {e}");
    }
}

/// `--serve`: load the voiceprint once, then answer one path per connection on `socket`.
fn serve(model: &str, socket: &str) -> Result<()> {
    let speaker = load_scorer(model)?;
    let root = serve_root()?;
    let listener = bind_private(socket)?;
    println!("SERVING {socket}");
    std::io::stdout().flush()?;
    for conn in listener.incoming().flatten() {
        serve_conn(conn, SERVE_IO, |line| serve_answer(&speaker, line, &root));
    }
    Ok(())
}

struct Collector {
    speaker: Speaker,
    vad: VoiceActivityDetector,
    /// Samples given to `vad` since its last reset.
    vad_heard: u64,
    store: Store,
    pause: PathBuf,
    min_s: f32,
    threshold: f32,
    hour: Hour,
    hour_start: u128,
}

impl Collector {
    fn new(model: &str, vad_model: &str) -> Result<Collector> {
        let speaker = load_speaker(model, &env_path("ENROLL_DIR")?, &env_path("COHORT_MEAN")?)?;
        let c = Collector {
            speaker,
            vad: build_vad(vad_model)?,
            vad_heard: 0,
            store: open_store()?,
            pause: pause_file(),
            min_s: env_f32("CORPUS_MIN_S", 1.5)?,
            threshold: env_f32("CORPUS_THRESHOLD", 0.55)?,
            hour: Hour::default(),
            hour_start: now_ms(),
        };
        println!(
            "LISTENING threshold={} min_s={} pause_file={}",
            c.threshold,
            c.min_s,
            c.pause.display()
        );
        Ok(c)
    }

    /// Judge every finished stretch of speech the VAD holds.
    fn take(&mut self) {
        while let Some(seg) = self.vad.front() {
            let audio = seg.samples().to_vec();
            self.vad.pop();
            self.judge(&audio);
        }
    }

    /// Give the VAD the next samples, judge what it finished, and reset it when that is due
    /// ([`vad_reset_due`]). Speech still open at a reset is judged first, so none is lost.
    fn hear(&mut self, audio: &[f32]) {
        self.vad.accept_waveform(audio);
        self.vad_heard += audio.len() as u64;
        self.take();
        if vad_reset_due(self.vad_heard, self.vad.detected()) {
            self.vad.flush();
            self.take();
            self.vad.reset();
            self.vad_heard = 0;
        }
    }

    fn judge(&mut self, audio: &[f32]) {
        let secs = audio.len() as f32 / SR as f32;
        let paused = self.pause.exists();
        let speaker = &self.speaker;
        let (verdict, score) = decide(
            secs,
            paused,
            self.store.full,
            self.min_s,
            self.threshold,
            || speaker.score(audio),
        );
        if let Some(s) = score {
            self.hour.hist[bucket(s)] += 1;
        }
        match verdict {
            Verdict::Keep => self.keep(audio, score.unwrap_or_default(), secs),
            Verdict::Other => self.hour.other += 1,
            Verdict::Short => self.hour.short += 1,
            Verdict::Paused => self.hour.paused += 1,
            Verdict::Full => self.hour.full += 1,
        }
    }

    fn keep(&mut self, audio: &[f32], score: f32, secs: f32) {
        if let Err(e) = self.store.keep(audio, score) {
            println!("ERROR keep failed: {e}");
            return;
        }
        self.hour.kept += 1;
        self.hour.kept_s += secs;
    }

    /// Once an hour: the counts line, then expired clips and the size cap.
    fn tick(&mut self) {
        if now_ms() - self.hour_start < HOUR_MS {
            return;
        }
        println!("HOUR {}", self.hour.line());
        self.hour = Hour::default();
        self.hour_start = now_ms();
        self.store.tidy();
    }

    /// Read stdin until it closes. The speech still in the VAD at the end counts too, and
    /// the counts since the last HOUR line are reported as END.
    fn run(&mut self) {
        let mut stdin = std::io::stdin().lock();
        let mut buf = vec![0u8; 3200]; // 100 ms
        while stdin.read_exact(&mut buf).is_ok() {
            self.hear(&pcm_to_f32(&buf));
            self.tick();
        }
        self.vad.flush();
        self.take();
        println!("END {}", self.hour.line());
    }
}

fn main() -> Result<()> {
    let args: Vec<String> = std::env::args().collect();
    if args.len() >= 3 && args[1] == "--score" {
        return print_scores(&args[2], &args[3..]);
    }
    if args.len() == 3 && args[1] == CHECK_MODEL {
        return extractor(&args[2]).map(drop);
    }
    if args.len() == 4 && args[1] == "--serve" {
        return serve(&args[2], &args[3]);
    }
    if args.len() != 3 {
        bail!("usage: iris-corpus <speaker-model.onnx> <silero_vad.onnx>\n       iris-corpus --score <speaker-model.onnx> <file.wav>...\n       iris-corpus --serve <speaker-model.onnx> <socket>");
    }
    Collector::new(&args[1], &args[2])?.run();
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    /// The time `--serve` is given for one client in these tests.
    const LIMIT: Duration = Duration::from_millis(300);

    /// Run `serve_conn` for `server` on a thread; the receiver gets how long it took.
    fn serving(
        server: UnixStream,
        answer: impl Fn(&str) -> String + Send + 'static,
    ) -> std::sync::mpsc::Receiver<Duration> {
        let (done, took) = std::sync::mpsc::channel();
        std::thread::spawn(move || {
            let start = Instant::now();
            serve_conn(server, LIMIT, answer);
            let _ = done.send(start.elapsed());
        });
        took
    }

    #[test]
    fn a_client_that_sends_nothing_is_dropped_and_the_next_one_is_served() {
        let (mut client, server) = UnixStream::pair().unwrap();
        let took = serving(server, |_| "never asked".to_string());
        let took = took
            .recv_timeout(Duration::from_secs(5))
            .expect("serve_conn never returned for a client that sends nothing");
        assert!(took < LIMIT * 5, "{took:?}");
        let mut rest = String::new();
        client.read_to_string(&mut rest).unwrap();
        assert_eq!(rest, "", "a client that sent nothing gets nothing");
        // and the one after it is answered
        let (mut next, server) = UnixStream::pair().unwrap();
        let took = serving(server, |l| format!("got {}", l.trim()));
        next.write_all(b"/a.wav\n").unwrap();
        let mut reply = String::new();
        next.read_to_string(&mut reply).unwrap();
        assert_eq!(reply, "got /a.wav\n");
        assert!(took.recv_timeout(Duration::from_secs(5)).is_ok());
    }

    #[test]
    fn a_client_that_dribbles_bytes_is_cut_off_at_the_deadline() {
        let (mut client, server) = UnixStream::pair().unwrap();
        let took = serving(server, |_| "never asked".to_string());
        std::thread::spawn(move || {
            // one byte every 50 ms and never a newline: each read would succeed in time
            for _ in 0..200 {
                if client.write_all(b"a").is_err() {
                    break;
                }
                std::thread::sleep(Duration::from_millis(50));
            }
        });
        let took = took
            .recv_timeout(Duration::from_secs(5))
            .expect("serve_conn kept reading a client that never finishes its line");
        assert!(took < LIMIT * 5, "{took:?}");
    }

    #[test]
    fn a_client_that_does_not_read_its_answer_does_not_hold_the_server() {
        let (mut client, server) = UnixStream::pair().unwrap();
        let took = serving(server, |_| "x".repeat(16 << 20));
        client.write_all(b"/a.wav\n").unwrap();
        let took = took
            .recv_timeout(Duration::from_secs(5))
            .expect("serve_conn never returned for a client that does not read");
        assert!(took < LIMIT * 5, "{took:?}");
        drop(client);
    }

    /// A fresh directory for a socket test.
    fn socket_dir(name: &str) -> PathBuf {
        let dir = std::env::temp_dir().join(format!("iris-sock-{name}-{}", std::process::id()));
        if dir.exists() {
            std::fs::remove_dir_all(&dir).expect("an old scratch directory goes");
        }
        std::fs::create_dir_all(&dir).expect("a scratch directory");
        dir
    }

    #[test]
    fn bind_private_makes_a_0600_socket_and_replaces_a_stale_one() {
        let dir = socket_dir("stale");
        let path = dir.join("v.sock");
        let path_str = path.to_str().unwrap();
        drop(bind_private(path_str).unwrap()); // leaves a socket file nobody listens on
        let listener = bind_private(path_str).unwrap();
        let mode = std::fs::metadata(&path).unwrap().permissions().mode() & 0o777;
        assert_eq!(mode, 0o600);
        assert!(
            UnixStream::connect(&path).is_ok(),
            "the socket is reachable by its name"
        );
        let names: Vec<_> = std::fs::read_dir(&dir)
            .unwrap()
            .map(|e| e.unwrap().file_name())
            .collect();
        assert_eq!(names, ["v.sock"], "nothing else is left in the directory");
        drop(listener);
        std::fs::remove_dir_all(&dir).unwrap();
    }

    #[test]
    fn bind_private_never_removes_a_path_that_is_not_a_socket() {
        let dir = socket_dir("not-a-socket");
        let file = dir.join("file");
        std::fs::write(&file, "precious").unwrap();
        let folder = dir.join("folder");
        std::fs::create_dir(&folder).unwrap();
        let link = dir.join("link");
        std::os::unix::fs::symlink(&file, &link).unwrap();
        for path in [&file, &folder, &link] {
            let err = bind_private(path.to_str().unwrap()).unwrap_err();
            assert!(err.to_string().contains("not a socket"), "{err}");
        }
        assert_eq!(std::fs::read_to_string(&file).unwrap(), "precious");
        assert!(folder.is_dir() && link.is_symlink());
        let mut names: Vec<_> = std::fs::read_dir(&dir)
            .unwrap()
            .map(|e| e.unwrap().file_name())
            .collect();
        names.sort();
        assert_eq!(names, ["file", "folder", "link"], "no staging file is left");
        std::fs::remove_dir_all(&dir).unwrap();
    }

    #[test]
    fn serve_scores_only_wav_files_under_the_root() {
        let base = std::env::temp_dir().join(format!("iris-serve-{}", std::process::id()));
        let root = base.join("root");
        std::fs::create_dir_all(&root).unwrap();
        let inside = root.join("a.wav");
        let outside = base.join("b.wav");
        let text = root.join("c.txt");
        for f in [&inside, &outside, &text] {
            std::fs::write(f, b"x").unwrap();
        }
        let link = root.join("link.wav");
        let _ = std::os::unix::fs::symlink(&outside, &link);
        let s = |p: &Path| p.to_str().unwrap().to_string();
        assert_eq!(serve_refusal(&s(&inside), &root), None);
        assert!(serve_refusal(&s(&outside), &root)
            .unwrap()
            .contains("outside"));
        assert!(serve_refusal(&s(&link), &root).unwrap().contains("outside"));
        assert!(serve_refusal(&s(&text), &root).unwrap().contains(".wav"));
        assert!(serve_refusal("a.wav", &root).unwrap().contains("absolute"));
        assert!(serve_refusal(&s(&root.join("gone.wav")), &root)
            .unwrap()
            .contains("no such"));
        std::fs::remove_dir_all(&base).unwrap();
    }

    #[test]
    fn the_vad_is_reset_when_quiet_after_an_hour_and_always_before_its_counter_overflows() {
        let hour = 3600 * SR as u64;
        assert!(!vad_reset_due(hour - 1, false));
        assert!(vad_reset_due(hour, false));
        assert!(!vad_reset_due(hour, true), "speech is not cut for it");
        // speech without a pause (a TV left on) must not carry it to the overflow
        let first = (0..100 * 36_000)
            .map(|i| i * SR as u64 / 10)
            .find(|&n| vad_reset_due(n, true))
            .expect("a reset comes even while somebody speaks");
        assert!(first < i32::MAX as u64 / 2, "{first}");
    }

    #[test]
    fn decide_keeps_only_a_long_enough_stretch_above_the_threshold() {
        assert_eq!(
            decide(3.0, false, false, 1.5, 0.45, || Some(0.6)),
            (Verdict::Keep, Some(0.6))
        );
        assert_eq!(
            decide(3.0, false, false, 1.5, 0.45, || Some(0.45)),
            (Verdict::Other, Some(0.45))
        );
        assert_eq!(
            decide(3.0, false, false, 1.5, 0.45, || None),
            (Verdict::Other, None)
        );
        assert_eq!(
            decide(1.0, false, false, 1.5, 0.45, || panic!(
                "scored a short one"
            ))
            .0,
            Verdict::Short
        );
    }

    #[test]
    fn decide_scores_nothing_while_paused_or_full() {
        assert_eq!(
            decide(3.0, true, false, 1.5, 0.45, || panic!(
                "scored while paused"
            ))
            .0,
            Verdict::Paused
        );
        assert_eq!(
            decide(3.0, false, true, 1.5, 0.45, || panic!("scored while full")).0,
            Verdict::Full
        );
    }

    #[test]
    fn a_set_is_off_unless_it_is_named() {
        assert_eq!(set_dir(None), None);
        assert_eq!(set_dir(Some("".into())), None);
        assert_eq!(set_dir(Some("off".into())), None);
        assert_eq!(set_dir(Some("/a/set".into())), Some("/a/set".into()));
    }

    #[test]
    fn a_set_file_names_the_model_and_the_scale() {
        let dir = Path::new("/s");
        assert_eq!(
            parse_set("# c\nmodel m.onnx\n\nscale 0.5\noffset -0.1\n", dir).unwrap(),
            SetConfig {
                model: "/s/m.onnx".into(),
                scale: 0.5,
                offset: -0.1
            }
        );
        assert_eq!(
            parse_set("model /models/m.onnx", dir).unwrap(),
            SetConfig {
                model: "/models/m.onnx".into(),
                scale: 1.0,
                offset: 0.0
            }
        );
        for bad in [
            "scale 1",
            "model m\nscale 0",
            "model m\nscale -1",
            "model m\noffset nan",
            "model m\nthreshold 0.1",
            "model",
        ] {
            assert!(parse_set(bad, dir).is_err(), "{bad:?}");
        }
    }

    #[test]
    fn a_model_check_that_dies_is_an_error() {
        let sh = |script: &str| {
            let mut command = std::process::Command::new("sh");
            command.args(["-c", script]);
            command
        };
        assert!(survives(&mut sh("exit 0")).is_ok());
        assert!(survives(&mut sh("exit 1")).is_err());
        assert!(survives(&mut sh("kill -ABRT $$")).is_err());
    }

    #[test]
    fn the_best_voiceprint_gives_the_score() {
        let prints = vec![vec![1.0, 0.0], vec![0.0, 1.0]];
        assert_eq!(best(&[0.6, 0.8], &prints), 0.8);
        assert_eq!(best(&[-0.6, -0.8], &prints), -0.6);
    }

    #[test]
    fn each_folder_of_enroll_is_one_voiceprint() {
        let dir = std::env::temp_dir().join(format!("iris-set-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        assert_eq!(enroll_groups(&dir).unwrap(), vec![dir.clone()]);
        std::fs::create_dir_all(dir.join("near")).unwrap();
        std::fs::create_dir_all(dir.join("far")).unwrap();
        std::fs::write(dir.join("loose.wav"), b"").unwrap();
        assert_eq!(
            enroll_groups(&dir).unwrap(),
            vec![dir.join("far"), dir.join("near")]
        );
        assert_eq!(wav_files(&dir).unwrap(), vec![dir.join("loose.wav")]);
        std::fs::remove_dir_all(&dir).unwrap();
    }

    #[test]
    fn centring_removes_the_shared_direction() {
        let mu = [0.7, 0.7, 0.0];
        let a = centre(&[1.0, 1.0, 0.1], &mu);
        let b = centre(&[1.0, 1.0, -0.1], &mu);
        assert!(
            dot(&a, &b) < 0.0,
            "centred, the two differ only in the third axis"
        );
        let raw = dot(&[0.705, 0.705, 0.07], &[0.705, 0.705, -0.07]);
        assert!(raw > 0.9, "raw they look alike");
    }

    #[test]
    fn the_mean_file_is_one_number_per_line() {
        assert_eq!(parse_mean("0.5\n\n-1e-3\n").unwrap(), vec![0.5, -0.001]);
        assert!(parse_mean("0.5\nx\n").is_err());
    }

    #[test]
    fn only_clips_past_the_keep_time_expire() {
        let names = ["1000.wav", "5000.wav", "index.jsonl", "abc.wav"].map(String::from);
        let gone = expired(&names, 6000, 2000);
        assert_eq!(gone, vec![&names[0]]);
    }

    #[test]
    fn buckets_are_tenths_clamped_to_the_ends() {
        assert_eq!(bucket(-0.3), 0);
        assert_eq!(bucket(0.47), 4);
        assert_eq!(bucket(1.0), 9);
    }

    #[test]
    fn a_written_wav_reads_back() {
        let audio = vec![0.0, 0.5, -0.5];
        let p = std::env::temp_dir().join(format!("iris-corpus-test-{}.wav", std::process::id()));
        std::fs::write(&p, wav_bytes(&audio)).unwrap();
        let back = read_wav(&p).unwrap();
        std::fs::remove_file(&p).unwrap();
        assert_eq!(back.len(), 3);
        assert!((back[1] - 0.5).abs() < 1e-3 && (back[2] + 0.5).abs() < 1e-3);
    }

    /// Properties of the `--serve` socket: what is at the socket path, and how one client's
    /// request line is read.
    mod properties {
        use super::*;
        use proptest::prelude::*;

        /// What may already stand at the path a socket is bound to.
        #[derive(Clone, Copy, Debug)]
        enum Standing {
            Nothing,
            StaleSocket,
            File,
            Folder,
            LinkToFile,
            LinkToFolder,
            DanglingLink,
        }

        /// Make `what` at `path`, with `precious` as the content of any file; the file or folder
        /// a link points at is `<dir>/target`.
        fn make(what: Standing, dir: &Path, path: &Path, precious: &str) {
            let target = dir.join("target");
            match what {
                Standing::Nothing => {}
                Standing::StaleSocket => drop(UnixListener::bind(path).unwrap()),
                Standing::File => std::fs::write(path, precious).unwrap(),
                Standing::Folder => std::fs::create_dir(path).unwrap(),
                Standing::LinkToFile | Standing::LinkToFolder | Standing::DanglingLink => {
                    match what {
                        Standing::LinkToFile => std::fs::write(&target, precious).unwrap(),
                        Standing::LinkToFolder => std::fs::create_dir(&target).unwrap(),
                        _ => {}
                    }
                    std::os::unix::fs::symlink(&target, path).unwrap();
                }
            }
        }

        /// The names in `dir`, sorted.
        fn listing(dir: &Path) -> Vec<String> {
            let mut all: Vec<String> = std::fs::read_dir(dir)
                .unwrap()
                .map(|e| e.unwrap().file_name().to_string_lossy().into_owned())
                .collect();
            all.sort();
            all
        }

        /// A request line's bytes: printable ASCII, with or without newlines.
        fn request_bytes() -> impl Strategy<Value = Vec<u8>> {
            let printable = 0x20u8..0x7f;
            prop_oneof![
                prop::collection::vec(
                    prop_oneof![9 => printable.clone(), 1 => Just(b'\n')],
                    0..6000
                ),
                prop::collection::vec(printable, 0..6000),
            ]
        }

        /// A connection whose client has sent `data` and nothing more, and kept it open.
        fn client_sent(data: &[u8]) -> (UnixStream, UnixStream) {
            let (mut client, server) = UnixStream::pair().unwrap();
            client.write_all(data).unwrap();
            (client, server)
        }

        proptest! {
            #![proptest_config(ProptestConfig::with_cases(48))]

            /// Whatever is at the path, a socket ends up there with mode 0600 when it was nothing
            /// or a stale socket, and anything else is left exactly as it was with an error.
            #[test]
            fn binding_replaces_only_a_socket_and_never_touches_anything_else(
                what in prop::sample::select(&[
                    Standing::Nothing, Standing::StaleSocket, Standing::File, Standing::Folder,
                    Standing::LinkToFile, Standing::LinkToFolder, Standing::DanglingLink,
                ][..]),
                precious in "[a-z ]{1,20}",
            ) {
                let dir = socket_dir("prop-bind");
                let path = dir.join("v.sock");
                make(what, &dir, &path, &precious);
                let before = listing(&dir);
                let bound = bind_private(path.to_str().unwrap());
                match what {
                    Standing::Nothing | Standing::StaleSocket => {
                        let listener = bound.expect("a socket can be bound here");
                        let mode = std::fs::metadata(&path).unwrap().permissions().mode() & 0o777;
                        prop_assert_eq!(mode, 0o600);
                        prop_assert!(UnixStream::connect(&path).is_ok());
                        let mut want = before.clone();
                        if !want.contains(&"v.sock".to_string()) {
                            want.push("v.sock".to_string());
                            want.sort();
                        }
                        prop_assert_eq!(listing(&dir), want);
                        drop(listener);
                    }
                    _ => {
                        let err = bound.map(drop).expect_err("not a socket");
                        prop_assert!(err.to_string().contains("not a socket"), "{err}");
                        prop_assert_eq!(listing(&dir), before);
                        let kept = std::fs::symlink_metadata(&path).unwrap();
                        prop_assert_eq!(kept.file_type().is_symlink(), matches!(what, Standing::LinkToFile | Standing::LinkToFolder | Standing::DanglingLink));
                        if matches!(what, Standing::File | Standing::LinkToFile) {
                            prop_assert_eq!(std::fs::read_to_string(&path).unwrap(), precious);
                        }
                    }
                }
                std::fs::remove_dir_all(&dir).unwrap();
            }

            /// A request line has the time it was given from the moment it is asked for, not
            /// per read: with none left, nothing is read, whatever the client has sent.
            #[test]
            fn a_request_line_asked_for_with_no_time_left_is_never_read(data in request_bytes()) {
                let (_client, server) = client_sent(&data);
                let err = read_request(&server, Duration::ZERO).expect_err("no time left");
                prop_assert_eq!(err.kind(), std::io::ErrorKind::TimedOut);
            }

            /// With time, the request is the first line the client sent, newline included, cut
            /// at SERVE_LINE_MAX bytes.
            #[test]
            fn a_request_line_is_the_first_line_the_client_sent_up_to_the_cap(data in request_bytes()) {
                let (client, server) = client_sent(&data);
                client.shutdown(std::net::Shutdown::Write).unwrap();
                let cap = SERVE_LINE_MAX as usize;
                let want = match data.iter().position(|b| *b == b'\n') {
                    Some(i) if i < cap => &data[..=i],
                    _ => &data[..data.len().min(cap)],
                };
                let got = read_request(&server, Duration::from_secs(30)).unwrap();
                prop_assert_eq!(got.as_bytes(), want);
            }

            /// Each client's line gets its own answer, and a client that sent nothing before
            /// closing is answered for an empty line, not skipped or confused with the last.
            #[test]
            fn a_client_gets_the_answer_for_the_line_it_sent(line in "[ -~]{0,200}", newline in any::<bool>()) {
                let (client, server) = UnixStream::pair().unwrap();
                let mut client = client;
                let sent = if newline { format!("{line}\n") } else { line.clone() };
                client.write_all(sent.as_bytes()).unwrap();
                client.shutdown(std::net::Shutdown::Write).unwrap();
                serve_conn(server, Duration::from_secs(30), |l| format!("got {}", l.trim()));
                let mut reply = String::new();
                client.read_to_string(&mut reply).unwrap();
                prop_assert_eq!(reply, format!("got {}\n", line.trim()));
            }
        }
    }
}
