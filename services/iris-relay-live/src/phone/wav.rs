//! The audio of a request: a WAV in memory in, 16 kHz mono 16-bit samples out, and her voice as
//! base64 text.

/// A minute of samples, the recogniser's limit.
pub const PCM_MOST: usize = 60 * 16_000 * 2;
/// A recording this much longer is cut to a minute: the recorder stops a moment late.
const TRIM_MOST: usize = 16_000 * 2;
const NO_WAV: &str = "not a PCM WAV file";

/// A chunk: its name, the size it declares, what is there of it, and what comes after it.
struct Chunk<'a> {
    name: &'a [u8],
    size: usize,
    body: &'a [u8],
    next: &'a [u8],
}

/// Channels, samples a second and bytes a sample.
type Format = (u16, u32, u16);

/// The chunk `data` starts with.
fn chunk(data: &[u8]) -> Option<Chunk<'_>> {
    let (name, rest) = data.split_at_checked(4)?;
    let (size, rest) = rest.split_at_checked(4)?;
    let size = u32::from_le_bytes(size.try_into().ok()?) as usize;
    let body = &rest[..size.min(rest.len())];
    // a chunk of an odd size is followed by one byte of padding
    let next = &rest[(size + size % 2).min(rest.len())..];
    Some(Chunk {
        name,
        size,
        body,
        next,
    })
}

/// The format in a `fmt ` chunk with plain PCM.
fn format(chunk: &[u8]) -> Option<Format> {
    /// The rest of the id that says "PCM" in the extensible form.
    const PCM_ID: &[u8] = b"\x01\0\0\0\0\0\x10\0\x80\0\0\xaa\0\x38\x9b\x71";
    let short = |at: usize| Some(u16::from_le_bytes(chunk.get(at..at + 2)?.try_into().ok()?));
    let tag = short(0)?;
    if tag != 1 && !(tag == 0xFFFE && chunk.get(24..40) == Some(PCM_ID)) {
        return None;
    }
    let rate = u32::from_le_bytes(chunk.get(4..8)?.try_into().ok()?);
    let (channels, width) = (short(2)?, short(14)?.div_ceil(8));
    (channels > 0 && width > 0).then_some((channels, rate, width))
}

/// The format and the samples of a WAV.
fn parts(wav: &[u8]) -> Option<(Format, &[u8])> {
    let riff = chunk(wav).filter(|c| c.name == b"RIFF")?;
    let mut rest = riff.body.strip_prefix(b"WAVE")?;
    let mut found = None;
    loop {
        let now = chunk(rest)?;
        match now.name {
            b"fmt " => found = Some(format(now.body)?),
            b"data" => {
                let format = found?;
                let frame = usize::from(format.0) * usize::from(format.2);
                let whole = now.size / frame * frame;
                return Some((format, &now.body[..whole.min(now.body.len())]));
            }
            _ => {}
        }
        rest = now.next;
    }
}

/// The samples of the recording `wav`, or why it is refused.
pub fn samples(wav: &[u8]) -> Result<&[u8], String> {
    let ((channels, rate, width), mut pcm) = parts(wav).ok_or(NO_WAV)?;
    if (channels, rate, width) != (1, 16_000, 2) {
        return Err(format!(
            "need 16 kHz mono 16-bit, got {rate} Hz, {channels} channel(s), {}-bit",
            8 * width
        ));
    }
    if pcm.len() > PCM_MOST && pcm.len() <= PCM_MOST + TRIM_MOST {
        pcm = &pcm[..PCM_MOST];
    }
    let why = match pcm.len() {
        0 => "no audio",
        n if n % 2 == 1 => "audio is not whole 16-bit samples",
        n if n > PCM_MOST => "audio is longer than 60 seconds",
        _ => return Ok(pcm),
    };
    Err(why.to_string())
}

/// `bytes` as base64, with padding.
pub fn base64(bytes: &[u8]) -> String {
    const LETTERS: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    let mut out = String::with_capacity(bytes.len().div_ceil(3) * 4);
    for three in bytes.chunks(3) {
        let at = |i: usize| u32::from(three.get(i).copied().unwrap_or(0));
        let bits = at(0) << 16 | at(1) << 8 | at(2);
        for i in 0..4 {
            let letter = LETTERS[(bits >> (18 - 6 * i) & 63) as usize];
            out.push(if i <= three.len() {
                letter as char
            } else {
                '='
            });
        }
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    fn riff(chunks: &[(&[u8], &[u8])]) -> Vec<u8> {
        let mut body = b"WAVE".to_vec();
        for (name, data) in chunks {
            body.extend(*name);
            body.extend((data.len() as u32).to_le_bytes());
            body.extend(*data);
            body.resize(body.len() + data.len() % 2, 0);
        }
        [b"RIFF", &(body.len() as u32).to_le_bytes()[..], &body].concat()
    }

    const PCM: &[u8] = b"\x01\0\x01\0\x80\x3e\0\0\0\x7d\0\0\x02\0\x10\0";

    #[test]
    fn the_samples_are_found_behind_other_chunks() {
        let wav = riff(&[(b"FLLR", &[7; 4001]), (b"fmt ", PCM), (b"data", b"abcd")]);
        assert_eq!(samples(&wav), Ok(&b"abcd"[..]));
        let mut open = riff(&[(b"fmt ", PCM), (b"data", b"abcd")]);
        open.truncate(open.len() - 1);
        assert!(
            samples(&open).is_err_and(|e| e.contains("whole")),
            "cut off"
        );
        let odd = riff(&[(b"fmt ", PCM), (b"data", b"abc")]);
        assert_eq!(samples(&odd), Ok(&b"ab"[..]));
        let float = [b"\x03\0", &PCM[2..]].concat();
        for bad in [
            riff(&[(b"data", b"abcd"), (b"fmt ", PCM)]),
            riff(&[(b"fmt ", PCM)]),
            riff(&[(b"fmt ", &float), (b"data", b"ab")]),
            riff(&[(b"fmt ", b"\x01\0"), (b"data", b"ab")]),
            b"RIFF".to_vec(),
            Vec::new(),
        ] {
            assert_eq!(samples(&bad), Err(NO_WAV.to_string()));
        }
    }

    #[test]
    fn a_minute_and_a_bit_is_cut_and_more_is_refused() {
        let of = |n: usize| riff(&[(b"fmt ", PCM), (b"data", &vec![1; n])]);
        assert_eq!(samples(&of(PCM_MOST)).map(<[u8]>::len), Ok(PCM_MOST));
        let over = of(PCM_MOST + TRIM_MOST);
        assert_eq!(samples(&over).map(<[u8]>::len), Ok(PCM_MOST));
        assert!(samples(&of(PCM_MOST + TRIM_MOST + 2)).is_err());
    }

    #[test]
    fn base64_is_the_standards() {
        for (text, want) in [("", ""), ("f", "Zg=="), ("fo", "Zm8="), ("foo", "Zm9v")] {
            assert_eq!(base64(text.as_bytes()), want);
        }
        assert_eq!(base64(b"\xfb\xff\xfe"), "+//+");
    }
}
