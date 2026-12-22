//! Reading the output of a child process without waiting for it.

use std::io::Read;
use std::sync::mpsc::{channel, Receiver};

/// Read `pipe` to its end on a thread of its own, so a child that fills it never blocks. The bytes
/// come once, at the end of the pipe: wait for them with a limit, since a child of the child can
/// keep it open for longer than the child lives.
pub fn drain<R: Read + Send + 'static>(pipe: Option<R>) -> Receiver<Vec<u8>> {
    let (tx, rx) = channel();
    std::thread::spawn(move || {
        let mut bytes = Vec::new();
        if let Some(mut pipe) = pipe {
            let _ = pipe.read_to_end(&mut bytes);
        }
        let _ = tx.send(bytes);
    });
    rx
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::Write;
    use std::time::Duration;

    #[test]
    fn the_bytes_come_at_the_end_of_the_pipe_and_not_before() {
        let (reader, mut writer) = std::io::pipe().expect("pipe");
        let bytes = drain(Some(reader));
        writer.write_all(b"half").expect("write");
        assert!(bytes.recv_timeout(Duration::from_millis(50)).is_err());
        writer.write_all(b" and whole").expect("write");
        drop(writer);
        let got = bytes.recv_timeout(Duration::from_secs(5)).expect("bytes");
        assert_eq!(got, b"half and whole");
        assert_eq!(drain(None::<std::io::Empty>).recv(), Ok(Vec::new()));
    }
}
