//! The device tokens: a file with one `<sha256 of the token> <name>` line per device, written by
//! the `iris-phone` command and read again when it changes, so a revoked token stops at once.

use std::path::{Path, PathBuf};
use std::sync::Mutex;
use std::time::SystemTime;

use iris_core::text::lines;
use ring::digest::{digest, SHA256};

use crate::clock::lock;

/// What says that the file changed: its time and size.
type Stamp = (SystemTime, u64);

struct Device {
    hash: String,
    name: String,
}

/// The token file.
pub struct Tokens {
    file: PathBuf,
    read: Mutex<Option<(Stamp, Vec<Device>)>>,
}

fn hex(bytes: &[u8]) -> String {
    bytes.iter().map(|b| format!("{b:02x}")).collect()
}

/// The devices of the well-formed lines of `text`.
fn devices(text: &str) -> Vec<Device> {
    let device = |line: &str| {
        let mut parts = line.split_whitespace();
        let (hash, name, None) = (parts.next()?, parts.next()?, parts.next()) else {
            return None;
        };
        let hashed =
            hash.len() == 64 && hash.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'));
        let named = name
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b"_.-".contains(&b));
        (hashed && named && name.len() <= 32).then(|| Device {
            hash: hash.to_string(),
            name: name.to_string(),
        })
    };
    lines(text).into_iter().filter_map(device).collect()
}

/// Whether two hashes are the same, in a time that does not say where they differ.
fn is_same(a: &str, b: &str) -> bool {
    let pairs = a.bytes().zip(b.bytes());
    a.len() == b.len() && pairs.fold(0, |seen, (x, y)| seen | (x ^ y)) == 0
}

fn stamp(file: &Path) -> Option<Stamp> {
    let about = file.metadata().ok()?;
    Some((about.modified().ok()?, about.len()))
}

impl Tokens {
    pub fn new(file: PathBuf) -> Tokens {
        Tokens {
            file,
            read: Mutex::new(None),
        }
    }

    /// Look at the devices of the file as it is now.
    fn with_devices<R>(&self, look: impl FnOnce(&[Device]) -> R) -> R {
        let Some(now) = stamp(&self.file) else {
            return look(&[]);
        };
        let mut read = lock(&self.read);
        if read.as_ref().is_none_or(|(at, _)| *at != now) {
            let text = std::fs::read_to_string(&self.file).unwrap_or_default();
            *read = Some((now, devices(&text)));
        }
        look(read.as_ref().map_or(&[], |(_, devices)| devices))
    }

    /// Whether any device may use the endpoint.
    pub fn any(&self) -> bool {
        self.with_devices(|devices| !devices.is_empty())
    }

    /// The device `token` belongs to. Every hash is compared, so the time taken does not say
    /// which one it was.
    pub fn device(&self, token: &str) -> Option<String> {
        if token.is_empty() {
            return None;
        }
        let hash = hex(digest(&SHA256, token.as_bytes()).as_ref());
        self.with_devices(|devices| {
            let mut found = None;
            for device in devices {
                if is_same(&device.hash, &hash) {
                    found = Some(device.name.clone());
                }
            }
            found
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use iris_core::scratch::Scratch;

    #[test]
    fn a_token_is_known_by_its_hash_until_its_line_goes() {
        let dir = Scratch::new("tokens").expect("scratch");
        let file = dir.join("phone-tokens");
        let tokens = Tokens::new(file.clone());
        assert!(!tokens.any());
        assert_eq!(tokens.device("abc"), None);
        // sha256("abc"), the standard's own example
        let abc = "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad";
        let bad = format!(
            "{} upper\nshort name\n{abc} two words\n",
            abc.to_uppercase()
        );
        std::fs::write(&file, &bad).expect("write");
        assert!(!tokens.any());
        std::fs::write(&file, format!("{bad}{abc} phone\n")).expect("write");
        assert_eq!(tokens.device("abc").as_deref(), Some("phone"));
        assert_eq!(tokens.device("abd"), None);
        assert_eq!(tokens.device(""), None);
        std::fs::write(&file, "").expect("write");
        assert_eq!(tokens.device("abc"), None, "revoked at once");
    }
}
