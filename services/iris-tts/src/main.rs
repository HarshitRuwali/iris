//! iris-tts: Kokoro text-to-speech for Iris through the official sherpa-onnx crate. It
//! replaces the `iris-spike-tts` spike with the same one-shot command line, and adds a
//! resident server so that speech no longer pays a model load per reply.
//!
//! One-shot mode (what `iris-spike-tts` did; the voice relay's fallback, `make-clips.sh` and
//! `smoke-test.sh` call it):
//!
//! `iris-tts <model-dir> <out.wav> <speaker-id> <threads> <text...>`
//!
//! Loads the model, synthesises the words of `<text>` joined with spaces and writes a WAV
//! to `<out.wav>`. It prints the same progress lines as the spike. Unlike the spike it
//! generates once (the spike ran twice to time a warm model); `ONE_SHOT_RUNS` sets that.
//!
//! Serve mode:
//!
//! `iris-tts --serve <socket-path> <model-dir> [--speaker N] [--threads N]`
//!
//! Loads the model once, warms it up, then listens on a Unix stream socket created with mode
//! 0600 (a stale socket file is removed first) and serves one connection at a time. The
//! socket appears only when the model is loaded and warm. The protocol is documented in the
//! library (`src/lib.rs`): one JSON line in, one JSON line out. One line per request is
//! logged to stdout with the length of the text and never the text.
//!
//! `IRIS_TTS_CACHE=N` (serve mode, default 0: off) keeps the audio of the last N short
//! replies in memory and writes a repeated one without synthesising it. With the cache on,
//! `IRIS_TTS_WARM=FILE` names replies (one per line) to synthesise after the start, one at a
//! time while no client is waiting, and to keep for good.
//!
//! `<model-dir>` holds a Kokoro model (`model.int8.onnx` when present, else `model.onnx`,
//! plus `voices.bin`, `tokens.txt`, `espeak-ng-data`, `dict` and the lexicons).

use anyhow::{anyhow, bail, Context, Result};
use iris_tts::{
    accept_or_idle, bind_private_socket, clear_stale_socket, handle_connection, parse_args,
    parse_cache_entries, usage, warm_texts, write_atomic, Cached, Command, Engine, Job, OneShot,
    Serve, ServerSettings, Synthesized, CACHE_ENV, DEFAULT_SPEED, WARM_ENV,
};
use sherpa_onnx::{
    GeneratedAudio, GenerationConfig, OfflineTts, OfflineTtsConfig, OfflineTtsKokoroModelConfig,
    OfflineTtsModelConfig,
};
use std::collections::VecDeque;
use std::io::Write;
use std::os::unix::net::{UnixListener, UnixStream};
use std::path::Path;
use std::time::{Duration, Instant};

/// Generations in one-shot mode; the last one is saved. One: the relay's fallback, the
/// clip maker and the smoke test only need the audio, not the spike's warm-model timing.
const ONE_SHOT_RUNS: u32 = 1;
/// Longest a client may take to send its request or read the reply. The server has one
/// model and serves one connection at a time, so a stalled client must not hold it.
const IO_TIMEOUT: Duration = Duration::from_secs(10);

/// One event line on stdout, flushed at once so the unit's journal sees it.
fn log(line: &str) {
    let mut out = std::io::stdout();
    // A closed stdout must not stop the server: the result is dropped on purpose.
    let _ = writeln!(out, "{line}").and_then(|()| out.flush());
}

/// Load the Kokoro model from `dir`; also returns the model file used.
fn build_engine(dir: &str, threads: i32) -> Result<(OfflineTts, &'static str)> {
    let model = if Path::new(&format!("{dir}/model.int8.onnx")).exists() {
        "model.int8.onnx"
    } else {
        "model.onnx"
    };
    let config = OfflineTtsConfig {
        model: OfflineTtsModelConfig {
            kokoro: OfflineTtsKokoroModelConfig {
                model: Some(format!("{dir}/{model}")),
                voices: Some(format!("{dir}/voices.bin")),
                tokens: Some(format!("{dir}/tokens.txt")),
                data_dir: Some(format!("{dir}/espeak-ng-data")),
                dict_dir: Some(format!("{dir}/dict")),
                lexicon: Some(format!("{dir}/lexicon-us-en.txt,{dir}/lexicon-zh.txt")),
                length_scale: 1.0,
                ..Default::default()
            },
            num_threads: threads,
            provider: Some("cpu".into()),
            ..Default::default()
        },
        ..Default::default()
    };
    let tts = OfflineTts::create(&config)
        .ok_or_else(|| anyhow!("OfflineTts::create returned None (model directory {dir})"))?;
    Ok((tts, model))
}

/// Synthesise `text` with speaker `sid` at `speed`.
fn generate(tts: &OfflineTts, text: &str, sid: i32, speed: f32) -> Option<GeneratedAudio> {
    let config = GenerationConfig {
        sid,
        speed,
        ..Default::default()
    };
    tts.generate_with_config(text, &config, None::<fn(&[f32], f32) -> bool>)
}

/// Length of the audio in seconds.
fn audio_seconds(audio: &GeneratedAudio) -> f64 {
    audio.samples().len() as f64 / f64::from(audio.sample_rate().max(1))
}

/// Save the audio as a WAV at `out`, atomically.
fn save_audio(audio: &GeneratedAudio, out: &Path) -> std::io::Result<()> {
    write_atomic(out, |tmp| tmp.to_str().is_some_and(|p| audio.save(p)))
}

/// The Kokoro model behind the server.
struct KokoroEngine {
    tts: OfflineTts,
}

impl Engine for KokoroEngine {
    fn synthesize(&self, job: &Job) -> Result<Synthesized, String> {
        let started = Instant::now();
        let audio =
            generate(&self.tts, &job.text, job.speaker, job.speed).ok_or("synthesis failed")?;
        let synth_s = started.elapsed().as_secs_f64();
        if audio.samples().is_empty() {
            return Err("the text produced no audio".to_string());
        }
        save_audio(&audio, &job.out)
            .map_err(|e| format!("could not write the output file: {e}"))?;
        Ok(Synthesized {
            audio_s: audio_seconds(&audio),
            synth_s,
        })
    }
}

/// The original command line, with the original output.
fn one_shot(args: &OneShot) -> Result<()> {
    let started = Instant::now();
    let (tts, model) = build_engine(&args.model_dir, args.threads)?;
    println!("model={model} provider=cpu threads={}", args.threads);
    println!(
        "load_s={:.3} sample_rate={} speakers={}",
        started.elapsed().as_secs_f64(),
        tts.sample_rate(),
        tts.num_speakers()
    );
    for run in 1..=ONE_SHOT_RUNS {
        let started = Instant::now();
        let audio = generate(&tts, &args.text, args.speaker, DEFAULT_SPEED)
            .ok_or_else(|| anyhow!("generate returned None"))?;
        let gen_s = started.elapsed().as_secs_f64();
        let audio_s = audio_seconds(&audio);
        println!(
            "run={run} gen_s={gen_s:.3} audio_s={audio_s:.3} rtf={:.3}",
            gen_s / audio_s
        );
        if run == ONE_SHOT_RUNS {
            save_audio(&audio, Path::new(&args.out))
                .map_err(|_| anyhow!("failed to save {}", args.out))?;
        }
    }
    println!("saved={}", args.out);
    Ok(())
}

/// Generate a short phrase and drop it, so the first real request does not pay for the
/// model's lazy first-run work.
fn warm_up(tts: &OfflineTts, speaker: i32) {
    let started = Instant::now();
    let ok = generate(tts, "Ready.", speaker, DEFAULT_SPEED).is_some();
    log(&format!(
        "warm_up ok={ok} warm_s={:.3}",
        started.elapsed().as_secs_f64()
    ));
}

/// Serve one accepted connection and log the outcome.
fn serve_stream<E: Engine>(stream: UnixStream, engine: &E, settings: &ServerSettings) {
    let timeouts = stream
        .set_read_timeout(Some(IO_TIMEOUT))
        .and_then(|()| stream.set_write_timeout(Some(IO_TIMEOUT)));
    if let Err(e) = timeouts {
        log(&format!("connection dropped: {e}"));
        return;
    }
    log(&format!(
        "request {}",
        handle_connection(stream, engine, settings)
    ));
}

/// The warm list named by [`WARM_ENV`], empty when unset or unreadable (logged: a
/// missing list must not stop the server).
fn warm_list() -> VecDeque<String> {
    let Ok(path) = std::env::var(WARM_ENV) else {
        return VecDeque::new();
    };
    if path.is_empty() {
        return VecDeque::new();
    }
    match std::fs::read_to_string(&path) {
        Ok(list) => warm_texts(&list),
        Err(e) => {
            log(&format!("warm list not read: {e}"));
            VecDeque::new()
        }
    }
}

/// Accept connections for ever, one at a time, making the warm list while none waits.
fn accept_loop(
    listener: &UnixListener,
    engine: &Cached<KokoroEngine>,
    settings: &ServerSettings,
    mut warm: VecDeque<String>,
    scratch: &Path,
) {
    let mut idle = || {
        let Some(text) = warm.pop_front() else {
            return false;
        };
        let job = Job {
            text,
            out: scratch.to_path_buf(),
            speaker: settings.speaker,
            speed: settings.speed,
        };
        if let Err(e) = engine.pin(&job) {
            log(&format!("warm failed: {e}"));
        }
        let _ = std::fs::remove_file(scratch);
        if warm.is_empty() {
            log("warm done");
        }
        true
    };
    loop {
        match accept_or_idle(listener, &mut idle) {
            Ok(stream) => serve_stream(stream, engine, settings),
            Err(e) => {
                log(&format!("accept failed: {e}"));
                std::thread::sleep(Duration::from_millis(100));
            }
        }
    }
}

/// Serve mode: load, warm up, then listen.
fn serve(args: &Serve) -> Result<()> {
    let socket = Path::new(&args.socket);
    let cache =
        parse_cache_entries(std::env::var(CACHE_ENV).ok().as_deref()).map_err(|e| anyhow!(e))?;
    // Fail before the model load when another server owns the socket.
    clear_stale_socket(socket).with_context(|| format!("cannot use {}", args.socket))?;
    let started = Instant::now();
    let (tts, model) = build_engine(&args.model_dir, args.threads)?;
    let speakers = tts.num_speakers();
    if speakers > 0 && args.speaker >= speakers {
        bail!(
            "--speaker {} is out of range: the model has {speakers} speakers",
            args.speaker
        );
    }
    log(&format!(
        "model={model} provider=cpu threads={} sample_rate={} speakers={speakers} cache={cache} load_s={:.3}",
        args.threads,
        tts.sample_rate(),
        started.elapsed().as_secs_f64()
    ));
    warm_up(&tts, args.speaker);
    let listener =
        bind_private_socket(socket).with_context(|| format!("cannot listen on {}", args.socket))?;
    log(&format!(
        "listening on {} speaker={}",
        args.socket, args.speaker
    ));
    let settings = ServerSettings {
        speaker: args.speaker,
        speed: DEFAULT_SPEED,
        num_speakers: speakers,
    };
    let warm = if cache > 0 {
        warm_list()
    } else {
        VecDeque::new()
    };
    accept_loop(
        &listener,
        &Cached::new(KokoroEngine { tts }, cache),
        &settings,
        warm,
        &socket.with_extension("warm.wav"),
    );
    Ok(())
}

fn main() -> Result<()> {
    let argv: Vec<String> = std::env::args().collect();
    match parse_args(&argv).map_err(|e| anyhow!(e))? {
        Command::OneShot(args) => one_shot(&args),
        Command::Serve(args) => serve(&args),
        Command::Help => {
            println!("{}", usage(argv.first().map_or("iris-tts", String::as_str)));
            Ok(())
        }
    }
}
