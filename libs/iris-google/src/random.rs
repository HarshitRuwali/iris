//! Random bytes for the OAuth `state` and the PKCE verifier, read from `/dev/urandom` (Linux
//! only), so no random-number crate is needed.

use std::fs::File;
use std::io::{self, Read};

use crate::encode::base64url_encode;

/// `len` bytes from the kernel's random source.
pub fn bytes(len: usize) -> io::Result<Vec<u8>> {
    let mut buffer = vec![0u8; len];
    File::open("/dev/urandom")?.read_exact(&mut buffer)?;
    Ok(buffer)
}

/// `len` random bytes as URL-safe base64 text (43 characters for 32 bytes).
pub fn token(len: usize) -> io::Result<String> {
    Ok(base64url_encode(&bytes(len)?))
}

#[cfg(test)]
mod tests {
    use super::{bytes, token};

    #[test]
    fn random_tokens_have_the_expected_length_and_differ() {
        let a = token(32).unwrap();
        let b = token(32).unwrap();
        assert_eq!(a.len(), 43);
        assert_ne!(a, b);
        assert!(a
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || c == '-' || c == '_'));
        assert_eq!(bytes(0).unwrap().len(), 0);
    }
}
