//! The journal line.
//!
//! Iris's Rust services print one event per line on stdout, flushed at once, and leave the
//! timestamp to the journal that collects the unit's output: the listener's `log_event` and
//! the speech server's `log` do exactly what [`line`] does. A new program calls this instead
//! of writing its own, so every line in the journal has the same shape. It adds no timestamp
//! of its own, because journald stamps each line and a second one would only repeat it.
//!
//! The caller passes one line: a newline inside `text` would make two journal entries, so
//! anything that holds text from outside (a reply, a message) is summarised, not logged.

use std::io::{self, Write};

/// Write `text` and a newline to `out`, then flush.
pub fn write_line<W: Write>(out: &mut W, text: &str) -> io::Result<()> {
    writeln!(out, "{text}")?;
    out.flush()
}

/// Print one event line on stdout and flush, so the unit's journal sees it at once. A closed
/// stdout must not stop a service, so a failure to write is dropped on purpose.
pub fn line(text: &str) {
    let _ = write_line(&mut io::stdout().lock(), text);
}

#[cfg(test)]
mod tests {
    use super::write_line;
    use std::io::{self, Write};

    /// Records what is written and how often it is flushed.
    #[derive(Default)]
    struct Spy {
        written: Vec<u8>,
        flushes: usize,
    }

    impl Write for Spy {
        fn write(&mut self, buf: &[u8]) -> io::Result<usize> {
            self.written.extend_from_slice(buf);
            Ok(buf.len())
        }
        fn flush(&mut self) -> io::Result<()> {
            self.flushes += 1;
            Ok(())
        }
    }

    #[test]
    fn a_line_is_the_text_and_a_newline_and_is_flushed() {
        let mut spy = Spy::default();
        write_line(&mut spy, "t=1.0 LISTENING").unwrap();
        assert_eq!(spy.written, b"t=1.0 LISTENING\n");
        assert!(spy.flushes >= 1);
    }

    struct Closed;

    impl Write for Closed {
        fn write(&mut self, _: &[u8]) -> io::Result<usize> {
            Err(io::ErrorKind::BrokenPipe.into())
        }
        fn flush(&mut self) -> io::Result<()> {
            Err(io::ErrorKind::BrokenPipe.into())
        }
    }

    #[test]
    fn a_closed_output_is_an_error_the_caller_can_see() {
        assert_eq!(
            write_line(&mut Closed, "x").unwrap_err().kind(),
            io::ErrorKind::BrokenPipe
        );
    }
}
