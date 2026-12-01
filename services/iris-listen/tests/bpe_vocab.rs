//! The committed hotword files (`data/`) must fit the Parakeet model: the BPE vocabulary
//! lists the model's 8,192 SentencePiece pieces, and the id of a piece is its line number, so
//! piece `i` has to be the token with id `i` in the model's `tokens.txt`. The comparison with
//! `tokens.txt` runs only when `IRIS_TEST_PARAKEET_DIR` names a model directory (the
//! `sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8` one); without it that test says so and passes.

use std::path::Path;

const DATA: &str = concat!(env!("CARGO_MANIFEST_DIR"), "/data");
/// Pieces in the Parakeet TDT 0.6B v3 SentencePiece model; `tokens.txt` adds the blank at 8192.
const PIECES: usize = 8192;

fn read(name: &str) -> String {
    std::fs::read_to_string(Path::new(DATA).join(name)).expect("committed file")
}

/// The pieces of `parakeet-tdt-0.6b-v3.bpe.vocab`, one per line (`<piece>\t<score>`).
fn vocab_pieces() -> Vec<(String, f64)> {
    read("parakeet-tdt-0.6b-v3.bpe.vocab")
        .lines()
        .map(|l| {
            let (piece, score) = l.rsplit_once('\t').expect("piece<TAB>score");
            (piece.to_string(), score.parse().expect("numeric score"))
        })
        .collect()
}

/// FNV-1a (64-bit) of the committed vocab, the file generated from the model's tokenizer and
/// checked against `tokens.txt` (sha256 41d5e71b3591642eff088151efd7acd4e750124cc0054c8ba9fa3245187a4804).
/// CI has no model directory, so this pin is what catches an edited or wrongly regenerated
/// vocab there; after a deliberate regeneration, run the `tokens.txt` test and update it.
const VOCAB_FNV1A: u64 = 0xfefa_5c67_656c_fccf;

fn fnv1a(bytes: &[u8]) -> u64 {
    bytes.iter().fold(0xcbf2_9ce4_8422_2325, |h, &b| {
        (h ^ u64::from(b)).wrapping_mul(0x0000_0100_0000_01b3)
    })
}

#[test]
fn the_vocab_is_the_file_that_was_checked_against_the_model() {
    let bytes = std::fs::read(Path::new(DATA).join("parakeet-tdt-0.6b-v3.bpe.vocab"))
        .expect("committed file");
    assert_eq!(
        fnv1a(&bytes),
        VOCAB_FNV1A,
        "the vocab changed; re-check it against tokens.txt"
    );
}

#[test]
fn the_vocab_lists_the_8192_pieces_of_the_model() {
    let v = vocab_pieces();
    assert_eq!(v.len(), PIECES);
    assert!(v.iter().all(|(piece, _)| !piece.is_empty()));
    assert_eq!(v[0].0, "<unk>");
}

/// Piece `i` of `vocab` (one `<piece>\t<score>` per line) must be the token with id `i` in the
/// `tokens.txt` of the model directory named by the environment variable `var`, which must
/// hold `pieces` of them and then the blank. Without the variable the check says so and passes.
fn assert_pieces_are_the_model_tokens(var: &str, vocab: &str, pieces: usize) {
    let Ok(dir) = std::env::var(var) else {
        eprintln!("skipped: {var} is not set");
        return;
    };
    let text = std::fs::read_to_string(Path::new(&dir).join("tokens.txt")).expect("tokens.txt");
    let tokens: Vec<(&str, usize)> = text
        .lines()
        .map(|l| {
            let (token, id) = l.rsplit_once(' ').expect("token id");
            (token, id.parse().expect("numeric id"))
        })
        .collect();
    assert_eq!(tokens.len(), pieces + 1, "the pieces plus the blank");
    assert_eq!(vocab.lines().count(), pieces);
    for (i, line) in vocab.lines().enumerate() {
        let piece = line.rsplit_once('\t').expect("piece<TAB>score").0;
        assert_eq!(tokens[i], (piece, i), "line {}", i + 1);
    }
    assert_eq!(tokens[pieces], ("<blk>", pieces));
}

#[test]
fn every_piece_is_the_token_with_the_same_id_in_tokens_txt() {
    let vocab = read("parakeet-tdt-0.6b-v3.bpe.vocab");
    assert_pieces_are_the_model_tokens("IRIS_TEST_PARAKEET_DIR", &vocab, PIECES);
}

#[test]
fn the_hotwords_file_is_the_name_in_its_own_casing() {
    // "IRIS" would be split into the common token "▁I" and break ordinary transcripts
    let text = read("hotwords-iris.txt");
    assert_eq!(
        text.lines().next(),
        Some("Iris"),
        "the name, with the default boost"
    );
}

/// The lamp's words, one per line as `word :score` (sherpa-onnx's per-hotword boost): lower
/// case, as they come out mid-sentence, and a boost below the name's `HOTWORDS_SCORE` (2.5), so
/// a mishearing of "lamp" or "chill" is pulled toward the word without turning other speech
/// into one. The repo's lamp vocabulary check also tests that each is a word the lamp knows.
#[test]
fn the_lamp_words_are_boosted_below_the_name() {
    let text = read("hotwords-iris.txt");
    let words: Vec<(&str, f64)> = text
        .lines()
        .skip(1)
        .map(|l| {
            let (w, score) = l.rsplit_once(" :").expect("word :score");
            (w, score.parse().expect("numeric score"))
        })
        .collect();
    assert!(text.ends_with('\n'));
    for want in [
        "lamp", "party", "chill", "disco", "breathe", "rainbow", "warm", "cozy", "candle",
        "sunset", "brighter", "dimmer",
    ] {
        assert!(
            words.iter().any(|(w, _)| *w == want),
            "{want} is not a hotword"
        );
    }
    for (w, score) in &words {
        assert!(
            w.chars().all(|c| c.is_ascii_lowercase()),
            "{w}: one lower case word"
        );
        assert!(
            *score > 0.0 && *score < 2.5,
            "{w}: boost {score} not in (0, 2.5)"
        );
    }
}

// Parakeet Unified EN 0.6B: the same checks for the second vocabulary, written by
// the vocabulary generator script (docs/voice-loop.md, "Parakeet Unified") from the model's own tokenizer. The `tokens.txt`
// comparison runs when `IRIS_TEST_UNIFIED_DIR` names the
// `sherpa-onnx-nemo-parakeet-unified-en-0.6b-int8-non-streaming` directory.

const UNIFIED_VOCAB: &str = "parakeet-unified-en-0.6b.bpe.vocab";
/// Pieces in the Unified SentencePiece model; `tokens.txt` adds the blank at 1024.
const UNIFIED_PIECES: usize = 1024;
/// FNV-1a of the committed Unified vocab (sha256 5b8cc3e6f5ed1a6642fe2fe0aed8708927fe43bc03c154a5e8c51b51b242204f,
/// the sha256 the generator script pins).
const UNIFIED_FNV1A: u64 = 0xeeb6_bbdc_b736_7706;

#[test]
fn the_unified_vocab_is_the_file_the_generator_pins() {
    let bytes = std::fs::read(Path::new(DATA).join(UNIFIED_VOCAB)).expect("committed file");
    assert_eq!(
        fnv1a(&bytes),
        UNIFIED_FNV1A,
        "the vocab changed; regenerate it with the generator script (docs/voice-loop.md, Parakeet Unified)"
    );
}

#[test]
fn the_unified_vocab_lists_the_1024_pieces_of_the_model() {
    let text = read(UNIFIED_VOCAB);
    let pieces: Vec<&str> = text
        .lines()
        .map(|l| l.rsplit_once('\t').expect("piece<TAB>score").0)
        .collect();
    assert_eq!(pieces.len(), UNIFIED_PIECES);
    assert_eq!(pieces[0], "<unk>");
    assert!(pieces.iter().all(|p| !p.is_empty()));
}

#[test]
fn every_unified_piece_is_the_token_with_the_same_id_in_tokens_txt() {
    let vocab = read(UNIFIED_VOCAB);
    assert_pieces_are_the_model_tokens("IRIS_TEST_UNIFIED_DIR", &vocab, UNIFIED_PIECES);
}
