> Historical: not maintained. Kept for the record.

# Rust audio feasibility on the desk box (A4-S2)

Measured 2026-10-10 on the desk box (Kali, AMD Ryzen 9 5900HX, 16 threads, 15 GB RAM, CPU only), between 13:26 and 13:43 local time. Test A4-T3 asks for wake word, STT and TTS each marked "works" or "sidecar" with timings. All three work from Rust. No component needs a Python sidecar.

No microphone is attached, so the wake word was tested on synthesised clips, not live audio. Everything below was run as `nice -n 10`, with `CARGO_BUILD_JOBS=8`, no sudo and no system package installed.

## Result

| Component | Verdict | Crate | Model | Run time on the box |
|---|---|---|---|---|
| Wake word | works (synthetic audio only, no live mic) | `sherpa-onnx` =1.13.8 | `sherpa-onnx-kws-zipformer-gigaspeech-3.3M-2024-01-01` | load 0.36 s, 0.016 to 0.024 x real time on one thread, 62 MB RSS |
| STT | works | `sherpa-onnx` =1.13.8 | Parakeet TDT 0.6B v3 int8 (641 MB on disk), plus Whisper tiny.en int8 as a light comparison | Parakeet: 0.31 s for a 6.6 s clip, 4 threads; Whisper tiny.en: 0.47 s |
| TTS | works, two routes | `sherpa-onnx` =1.13.8 (Kokoro built in) and `ort` =2.0.0-rc.13 (direct) | Kokoro multi-lang v1.0 fp32 (384 MB on disk), voice `bf_emma` | sherpa route 0.33 x real time, ort route 0.22 x real time, 4 threads, CPU |
| Audio capture (extra, `cpal` 0.16) | works after a user-space `pkg-config` and ALSA headers | `cpal` 0.16.0 | none | enumerates ALSA; no microphone attached |

One-line recommendations for B1:

- Wake word: build it on `sherpa-onnx` pinned to =1.13.8 with the typed phrase "hey iris"; start at `keywords_threshold` 0.15, then re-tune on live speakerphone audio.
- STT: build it on `sherpa-onnx` with Parakeet v3 int8 as the default (it needs about 1.1 GB RAM); keep Whisper tiny.en as the light fallback behind the same trait; the accuracy benchmark on real commands is still open.
- TTS: use the `sherpa-onnx` Kokoro path with the fp32 model (the int8 model is 2.7 times slower here); `ort` direct is faster but is a release candidate and needs its own phonemiser.
- Plan correction: the Rust binaries are not fully static (see "Linking and images"), so A4-S3 and test A4-T4 cannot assume `scratch` images.

## Environment

| Item | Value |
|---|---|
| Rust | rustc 1.99.0 (b940084d7 2026-09-28), cargo 1.99.0 (5f94df478 2026-08-27), rustup 1.29.1, `--profile minimal`, installed under the user's home (`~/.rustup` 593 MB, `~/.cargo` 178 MB) |
| Compilers present | `gcc`, `g++`, `clang`, `make`, `curl`, `python3`, `ffmpeg` |
| Absent | `cmake`, `pkg-config`, `espeak-ng`, `piper`, `sox`, `libasound2-dev`, `libssl-dev` (only `libclang1-21` and its common dev files are installed) |
| Network from the box | GitHub, Hugging Face and `index.crates.io` reachable; no proxy |

The absent packages mattered twice: `ort` with default features fails (OpenSSL), and `cpal` fails (ALSA headers). Both have user-space fixes, below.

## Wake word

- Crate: `sherpa-onnx` 1.13.8, the official k2-fsa crate (published 2026-09-11, Apache-2.0). `sherpa-rs` 0.6.8 was last published 2025-10-05 and was not tried; use the official crate. Its `build.rs` downloads prebuilt static libraries from the GitHub release `v1.13.8`, so no CMake or system library is needed.
- Model: `sherpa-onnx-kws-zipformer-gigaspeech-3.3M-2024-01-01` (17 MB download, 20 MB extracted; the fp32 encoder is 12 MB, int8 files are also shipped). The test used the fp32 files.
- Keyword file: BPE tokens, produced with the model's own `bpe.model` through `sentencepiece` in a throwaway `python:3.12-slim` container on devbox. "HEY IRIS" tokenises as `▁HE Y ▁I RI S`. A decoy entry for "HEY SIRI" was added to check the model discriminates.
- Program: `/home/owner/Developer/feasibility/wakeword` feeds a WAV in 100 ms chunks, as a microphone callback would, then 0.5 s of silence.
- Sanity check on the model's own clips: its `test_wavs/0.wav` and `1.wav` with the model's `test_keywords.txt` gave "LIGHT UP", "LOVELY CHILD" and "FOREVER", as expected. (With the wrong keyword file the same clips gave 0 detections, which is also correct.)

Fixtures are Kokoro-synthesised (voices `bf_emma`, `af_heart`, `am_adam`, `bf_isabella`, `bm_george`), resampled by sherpa from 24 kHz to 16 kHz. Synthetic speech is an easy proxy: no room, no noise, no accent spread.

| Threshold (score 1.0) | "Hey Iris" hits on 7 positive clips | "Hey Iris" false hits on 11 negative clips (about 47 s) |
|---|---|---|
| 0.10 | 7 of 7 | 0 |
| 0.15 | 7 of 7 | 0 |
| 0.20 | 7 of 7 | 0 |
| 0.25 (default) | 6 of 7 (`am_adam` missed) | 0 |
| 0.35 | 5 of 7 | 0 |

A score of 2.0 lowered recall at every threshold, so leave `keywords_score` at 1.0. The negatives were: "Hey Siri", "Hey Chris", "Hey, is this the right place?", a sentence containing "iris" as a word, "Okay Google", "Hey Alexa", an unrelated sentence, 3 s of silence, and three real-speech clips (6.6 s, 16.7 s, 4.8 s). "Hey Siri" fired its own `HEY_SIRI` entry and nothing else.

Cost: 0.016 to 0.024 x real time on one thread; 66.9 s of speech took 1.04 s (1.4 s wall, includes load). A resident wake word is therefore about 2 percent of one core. Peak RSS 62 MB.

Not shown by this data: the false-trigger rate over hours of ambient audio, performance on the owner's voice, at 3 m, with the TV on, or through the speakerphone's hardware pipeline. 47 s of negatives cannot estimate a false-accept rate.

## STT

- Crate: `sherpa-onnx` 1.13.8, `OfflineRecognizer`. Parakeet is configured as a transducer with `model_type = "nemo_transducer"`. Program: `/home/owner/Developer/feasibility/stt`.
- Parakeet: `sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8`, 487 MB download, 641 MB extracted (encoder 652 MB). Peak RSS 1108 MB.
- Whisper: `sherpa-onnx-whisper-tiny.en`, 118 MB download; the int8 encoder and decoder used are 103 MB together. Peak RSS 293 MB.
- Clips: `test_wavs/0.wav` (6.6 s) and `1.wav` (16.7 s) from the sherpa models (LibriSpeech-style reads), and two Kokoro-synthesised clips. The first has the reference "AFTER EARLY NIGHTFALL THE YELLOW LAMPS WOULD LIGHT UP HERE AND THERE THE SQUALID QUARTER OF THE BROTHELS".

| Model, 4 threads | Load | 1.75 s clip | 6.6 s clip | 16.7 s clip | Transcript of the 6.6 s clip |
|---|---|---|---|---|---|
| Parakeet TDT 0.6B v3 int8 | 1.6 s | 0.10 s | 0.31 s (0.047 x real time) | 0.76 s | "After early nightfall the yellow lamps would light up here and there the squalid quarter of the brothers." (1 word wrong of 19) |
| Whisper tiny.en int8 | 0.25 s | 0.16 s | 0.47 s (0.072 x real time) | 1.18 s | matches the reference ("brothels"), with punctuation |

With 8 threads Parakeet took 0.26 to 0.28 s on the 6.6 s clip, so threads beyond 4 buy little. Both models transcribed "Hey Iris, what is the time?" correctly. On a 5.6 s synthesised sentence Parakeet wrote "the build on the desk bark's finis without errors" where Whisper tiny wrote "desk box finished" correctly. That is one clip of synthetic speech and says nothing about ranking the models; the plan's 50-command benchmark on the owner's recordings is still needed.

Both are offline (whole-utterance) decodes after VAD endpointing. They meet the plan's 0.5 s STT target for utterances up to about 8 s. A streaming model was not tried.

## TTS

Voice `bf_emma` is speaker id 21 in `kokoro-multi-lang-v1_0`; the upstream docs list 53 voices, and the model reports 54 speakers.

### Route A: `sherpa-onnx` Kokoro (program `/home/owner/Developer/feasibility/tts`)

- Files: `model.onnx` 325.6 MB, `voices.bin` 28.2 MB, plus espeak-ng data, lexicons and a Chinese dictionary; 384 MB on disk, 350 MB download. The configuration follows the upstream `kokoro_tts_zh_en` Rust example. Provider `cpu`. Peak RSS up to 646 MB.
- Load 1.05 s. The two-sentence test (5.6 s of audio): 1.82 s at 4 threads (0.326 x real time), 1.86 s at 8 threads, 2.73 s at 2, 4.40 s at 1. A 1.5 s reply ("It is ten past three.") took 0.49 s.
- The int8 model (`model.int8.onnx`, 114 MB; 132 MB download) ran at 0.90 x real time on the same sentence, 2.7 times slower than fp32. On this CPU, use fp32.
- The test used the US lexicon with a British voice. The model ships `lexicon-gb-en.txt`; whether that sounds better was not listened to.

### Route B: `ort` directly (program `/home/owner/Developer/feasibility/tts-ort`)

- Crate: `ort` 2.0.0-rc.13 (2026-07-28). There is no stable 2.0.0 yet (crates.io reports no stable version), so pin the release candidate exactly.
- It loads sherpa's `model.onnx` unchanged. Inputs: `tokens` int64 [1, N], `style` float32 [1, 256], `speed` float32 [1]; output `audio` float32. `voices.bin` is float32 [54][510][256]; the style row is chosen by the token count. Tokens come from `tokens.txt`; the program pads with 0 on both ends.
- Text to phonemes here is a bare lookup in the shipped lexicon. That is enough for the test and not for production: the word "errors" is not in the lexicon and aborted one run. Production needs espeak-ng or a misaki port (sherpa-onnx includes espeak-ng data and does this inside the library).
- Load 0.62 s. "Hey Iris, it is time." (22 tokens): 0.51 s for 2.35 s of audio, 0.22 x real time at 4 threads; a 32-token line with the GB lexicon: 0.64 s for 2.85 s. Peak RSS 718 MB.
- Round trip: Parakeet transcribed both outputs correctly ("Hey Iris, it is time." and "Hello world, it is time Iris.").
- Why route B is faster than route A (0.22 against 0.33) was not investigated: UNCONFIRMED.

### Latency against the plan

The plan's TTS first-audio target is 0.3 s. Whole-sentence synthesis of a short 1.5 s reply took 0.49 s (route A) and 0.51 s for 2.35 s of audio (route B), so the target is missed by about 0.2 s at one sentence per call. Options for B1: cut the first chunk shorter (a clause), or start playing a short earcon. Streaming inside a sentence was not tried.

## Build times and sizes

| Build | Wall time |
|---|---|
| First sherpa project (cold registry, downloads about 146 packages and the prebuilt library) | 64 s |
| Sherpa project with a clean target directory, registry warm, prebuilt library fetched again | 33 s |
| Second and third sherpa projects in the same target directory | under 1 s |
| `ort` project, clean target directory, ONNX Runtime already cached in `~/.cache/ort.pyke.io` | 7 s |
| Combined `sherpa-onnx` plus `ort` project, clean target directory | 23 s |

Binaries: 36.5 MB for each sherpa program; 28.5 MB for the `ort` program. Disk: `target` 674 MB, `target-ort` 216 MB, models 1.5 GB (download tarballs deleted after extraction).

## Failures and workarounds (exact errors)

1. `ort` with default features:

   ```
   Could not find directory of OpenSSL installation, and this `-sys` crate cannot proceed without this knowledge.
   ... it requires the `pkg-config` utility to find OpenSSL but unfortunately `pkg-config` could not be found.
   ```

   Cause: the default `tls-native` feature pulls `openssl-sys`. Fix, in `Cargo.toml`:

   ```toml
   ort = { version = "=2.0.0-rc.13", default-features = false, features = ["std", "download-binaries", "tls-rustls", "copy-dylibs", "api-27"] }
   ```

   `ort` errors are not `Send + Sync`, so `anyhow`'s `?` does not accept them; the spike's `main` returns `Box<dyn std::error::Error>`.

2. `cpal` 0.16 (`alsa-sys` 0.3.1):

   ```
   Could not run `PKG_CONFIG_ALLOW_SYSTEM_LIBS=1 PKG_CONFIG_ALLOW_SYSTEM_CFLAGS=1 pkg-config --libs --cflags alsa`
   The pkg-config command could not be found.
   ```

   User-space fix, no root: `apt-get download pkgconf-bin libpkgconf7 libasound2-dev`, unpack with `dpkg -x` into `/home/owner/Developer/feasibility/sysroot`, symlink `pkg-config` to `pkgconf`, point `libasound.so` at the system `libasound.so.2.0.0`, then build with `PATH`, `LD_LIBRARY_PATH`, `PKG_CONFIG_PATH` and `PKG_CONFIG_SYSROOT_DIR` set to that directory. `cpal` then builds and lists one ALSA input ("HD-Audio Generic") and no output devices. The speakerphone-specific behaviour (device names, 16 kHz capture, duplex) cannot be checked until it is attached. In CI and in the image build, install `libasound2-dev` and `pkg-config` normally.

## Linking and images

- `ldd` on a sherpa program and on the `ort` program shows only `libstdc++`, `libgcc_s`, `libm`, `libc` and the loader. The ONNX Runtime and sherpa code are linked in statically, but the C++ runtime is dynamic. Plan section 15 assumes "static, `scratch` or distroless"; on glibc this needs a base image with glibc and libstdc++ (a distroless `cc` image), unless a musl or static-libstdc++ build is made and tested (not tried). Test A4-T4 expects `ldd` to report static; that expectation needs rewording for the Rust audio binary.
- The two ONNX Runtime users can share one binary. A program using `sherpa-onnx` (bundled ONNX Runtime 1.28.2) and `ort` (bundled 1.28.0) together linked and ran: it created an `ort` session on the Kokoro model and a sherpa keyword spotter in one process, and detected "hey iris". The binary grew by about 0.07 MB over the sherpa-only binary, and `strings` finds only the 1.28.2 build id (`33ca96282`), against `da9b5e3` in the `ort`-only binary. So the linker kept one copy and `ort` ran on sherpa's 1.28.2, not its own 1.28.0. It works today, but a version bump on either crate can change which runtime `ort` sees. If that is a risk, give `ort` the `load-dynamic` feature or keep the two in separate processes.

## Not tested, and why

- Live audio, the speakerphone, echo cancellation, barge-in: no microphone or speaker attached.
- Wake word on real voices, noise and distance, and any false-accept rate: needs live or recorded real audio. Fixtures were synthetic.
- The 50-command STT accuracy benchmark, Hindi or Hinglish, streaming STT, Silero VAD, speaker embeddings: out of the spike's scope.
- `whisper-rs` and `sherpa-rs`: the official `sherpa-onnx` crate covered the need.
- Audio quality of the TTS output: files were generated and round-tripped through STT, not listened to. They are in `/home/owner/Developer/feasibility/out`.
- Musl or static-libstdc++ builds; GPU (not used on the box).
- Effect on the Hermes gateway: builds and runs were niced; load average stayed near 1; responsiveness was not measured.

## Re-run

The scripts below are what produced the numbers. Run them on the box as `ssh owner@100.64.0.1 'bash -s' < script.sh`. The model tarballs come from the `k2-fsa/sherpa-onnx` GitHub release tags `kws-models`, `asr-models` and `tts-models`.

```bash
# toolchain
curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs -o rustup-init.sh
nice -n 10 sh rustup-init.sh -y --profile minimal && . "$HOME/.cargo/env"

# models, into /home/owner/Developer/feasibility/models (extract each with: tar xjf <name>.tar.bz2)
B=https://github.com/k2-fsa/sherpa-onnx/releases/download
curl -sLO $B/kws-models/sherpa-onnx-kws-zipformer-gigaspeech-3.3M-2024-01-01.tar.bz2
curl -sLO $B/asr-models/sherpa-onnx-whisper-tiny.en.tar.bz2
curl -sLO $B/asr-models/sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8.tar.bz2
curl -sLO $B/tts-models/kokoro-multi-lang-v1_0.tar.bz2

# build (three sherpa programs share one target directory)
export CARGO_BUILD_JOBS=8 CARGO_TARGET_DIR=/home/owner/Developer/feasibility/target
for p in tts stt wakeword; do (cd /home/owner/Developer/feasibility/$p && nice -n 10 cargo build --release); done

# TTS, then a fixture; arguments: model dir, output wav, speaker id, threads, text
cd /home/owner/Developer/feasibility
target/release/iris-spike-tts models/kokoro-multi-lang-v1_0 fixtures/hey_iris_kokoro.wav 21 4 "Hey Iris."

# wake word; arguments: model dir, keywords file, wavs...
K=models/sherpa-onnx-kws-zipformer-gigaspeech-3.3M-2024-01-01
target/release/iris-spike-wakeword $K wakeword/config/keywords-iris.txt fixtures/hey_iris_kokoro.wav
KWS_THRESHOLD=0.15 target/release/iris-spike-wakeword $K wakeword/config/keywords-iris.txt fixtures/voices/*.wav

# STT; arguments: parakeet|whisper, model dir, wav, threads
target/release/iris-spike-stt parakeet models/sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8 models/sherpa-onnx-whisper-tiny.en/test_wavs/0.wav 4
target/release/iris-spike-stt whisper models/sherpa-onnx-whisper-tiny.en models/sherpa-onnx-whisper-tiny.en/test_wavs/0.wav 4

# TTS through ort; arguments: model dir, us|gb lexicon, speaker id, threads, output wav, text
(cd tts-ort && CARGO_TARGET_DIR=/home/owner/Developer/feasibility/target-ort nice -n 10 cargo build --release)
target-ort/release/iris-spike-tts-ort models/kokoro-multi-lang-v1_0 us 21 4 out/ort.wav "Hey Iris, it is time."
```

Source of every program and the scripts used for each measurement: `/home/owner/Developer/feasibility/{wakeword,stt,tts,tts-ort,capture,both}` on the box. The keyword file `wakeword/config/keywords-iris.txt` holds the two BPE lines `▁HE Y ▁I RI S @HEY_IRIS` and `▁HE Y ▁S I RI @HEY_SIRI`.

## Paths on the box

| Path | Content |
|---|---|
| `/home/owner/Developer/feasibility/` | spike root (3.1 GB) |
| `.../{wakeword,stt,tts,tts-ort,capture,both}` | the cargo projects |
| `.../models/` | `sherpa-onnx-kws-zipformer-gigaspeech-3.3M-2024-01-01` (20 MB), `sherpa-onnx-whisper-tiny.en` (245 MB), `sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8` (641 MB), `kokoro-multi-lang-v1_0` (384 MB), `kokoro-int8-multi-lang-v1_0` (183 MB) |
| `.../fixtures/`, `.../out/` | synthesised test clips and generated speech |
| `.../target`, `.../target-ort`, `.../target-both` | build outputs |
| `.../sysroot/` | user-space `pkgconf` and ALSA headers for `cpal` |
| `/home/owner/.cargo`, `/home/owner/.rustup` | the toolchain |

Nothing under `/home/owner/.hermes` was touched and no service was stopped or restarted.
