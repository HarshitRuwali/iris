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
//! dropped in memory: other voices, the TV, music and Iris herself are never written to disk.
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
//! `--serve` loads the voiceprint once and answers on a Unix socket (mode 0600, a stale one is
//! replaced): each connection sends one line, the absolute path of a WAV file under
//! `VOICEPRINT_ROOT` (default `~/.local/share/iris`), and gets one line back: the score with
//! three decimals, `none` when the audio is too short to embed, or `error <reason>`. The voice
//! relay asks it whether a request was his voice (docs/voice-loop.md, "The voiceprint gate").

use anyhow::{anyhow, bail, Context, Result};
use iris_listen::{now_ms, silero_vad_config, wav_bytes, SR};
use sherpa_onnx::{
    SpeakerEmbeddingExtractor, SpeakerEmbeddingExtractorConfig, VoiceActivityDetector,
};
use std::io::{BufRead, BufReader, Read, Write};
use std::os::unix::fs::PermissionsExt;
use std::os::unix::fs::{DirBuilderExt, OpenOptionsExt};
use std::os::unix::net::UnixListener;
use std::path::{Path, PathBuf};

const HOUR_MS: u128 = 3_600_000;
const DAY_MS: u128 = 24 * HOUR_MS;

/// What happens to one stretch of speech.
#[derive(Debug, PartialEq)]
enum Verdict {
    Keep,
    Other,
    Short,
    Paused,
    Full,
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
    print: Vec<f32>,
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
        Some(dot(&centre(&self.embed(audio)?, &self.mu), &self.print))
    }
}

fn load_speaker(model: &str, enroll: &Path, mean: &Path) -> Result<Speaker> {
    let ex = SpeakerEmbeddingExtractor::create(&SpeakerEmbeddingExtractorConfig {
        model: Some(model.to_string()),
        num_threads: 1,
        debug: false,
        provider: Some("cpu".into()),
    })
    .ok_or_else(|| anyhow!("SpeakerEmbeddingExtractor::create failed for {model}"))?;
    let mu = parse_mean(&std::fs::read_to_string(mean)?)?;
    if mu.len() as i32 != ex.dim() {
        bail!(
            "COHORT_MEAN has {} numbers, the model gives {}",
            mu.len(),
            ex.dim()
        );
    }
    let mut sp = Speaker {
        ex,
        mu,
        print: vec![],
    };
    let mut sum = vec![0f32; sp.mu.len()];
    let mut n = 0;
    let mut files: Vec<PathBuf> = std::fs::read_dir(enroll)
        .with_context(|| format!("ENROLL_DIR {}", enroll.display()))?
        .filter_map(|e| e.ok().map(|e| e.path()))
        .filter(|p| p.extension().is_some_and(|x| x == "wav"))
        .collect();
    files.sort();
    for f in &files {
        let e = sp
            .embed(&read_wav(f)?)
            .ok_or_else(|| anyhow!("no embedding for {}", f.display()))?;
        centre(&e, &sp.mu)
            .iter()
            .zip(sum.iter_mut())
            .for_each(|(x, s)| *s += x);
        n += 1;
    }
    if n == 0 {
        bail!("ENROLL_DIR {} has no .wav files", enroll.display());
    }
    l2(&mut sum);
    sp.print = sum;
    println!("READY enroll_clips={n} dim={}", sp.mu.len());
    Ok(sp)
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
    let speaker = load_speaker(model, &env_path("ENROLL_DIR")?, &env_path("COHORT_MEAN")?)?;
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

/// A Unix socket listening at `socket` (mode 0600), replacing a stale one.
fn bind_private(socket: &str) -> Result<UnixListener> {
    let _ = std::fs::remove_file(socket);
    let listener = UnixListener::bind(socket).with_context(|| format!("bind {socket}"))?;
    std::fs::set_permissions(socket, std::fs::Permissions::from_mode(0o600))?;
    Ok(listener)
}

/// Read one request line from `conn` and write its answer back.
fn serve_one(speaker: &Speaker, root: &Path, mut conn: std::os::unix::net::UnixStream) {
    let mut line = String::new();
    let answer = match BufReader::new(&conn)
        .take(SERVE_LINE_MAX)
        .read_line(&mut line)
    {
        Ok(_) => serve_answer(speaker, &line, root),
        Err(e) => format!("error {e}"),
    };
    if let Err(e) = writeln!(conn, "{answer}") {
        eprintln!("serve: reply failed: {e}");
    }
}

/// `--serve`: load the voiceprint once, then answer one path per connection on `socket`.
fn serve(model: &str, socket: &str) -> Result<()> {
    let speaker = load_speaker(model, &env_path("ENROLL_DIR")?, &env_path("COHORT_MEAN")?)?;
    let root = serve_root()?;
    let listener = bind_private(socket)?;
    println!("SERVING {socket}");
    std::io::stdout().flush()?;
    for conn in listener.incoming().flatten() {
        serve_one(&speaker, &root, conn);
    }
    Ok(())
}

struct Collector {
    speaker: Speaker,
    vad: VoiceActivityDetector,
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
            self.vad.accept_waveform(&pcm_to_f32(&buf));
            self.take();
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
}
