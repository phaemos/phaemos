//! reads input lines with a length cap, so one endless line cannot use up the memory.

use std::io::{self, BufRead};

#[derive(Debug, PartialEq, Eq)]
pub enum Line {
    Text(String),
    /// the line was longer than the cap. It was read and thrown away up to its end.
    TooLong(usize),
    Eof,
    /// reading the input failed (a serial device unplugged, an I/O error). No more input will come.
    Failed(String),
}

/// reads lines until the input ends or fails and hands each one to `deliver`, which returns false to
/// stop. The last line handed over is `Line::Eof` or `Line::Failed`: a failure is never passed off as
/// the end of the input.
pub fn pump<R: BufRead>(reader: &mut R, max: usize, mut deliver: impl FnMut(Line) -> bool) {
    loop {
        let line = match read_line(reader, max) {
            Err(error) => Line::Failed(error.to_string()),
            Ok(line) => line,
        };
        let last = matches!(line, Line::Eof | Line::Failed(_));
        if !deliver(line) || last {
            return;
        }
    }
}

/// reads one line of at most `max` bytes (not counting the newline). An interrupted read is tried
/// again here, inside the line, so the part of the line already taken is kept.
///
/// # Errors
///
/// returns any other error from the reader.
pub fn read_line<R: BufRead>(reader: &mut R, max: usize) -> io::Result<Line> {
    let mut line: Vec<u8> = Vec::new();
    let mut total = 0usize;
    let mut seen_any = false;
    loop {
        let (used, found_end) = {
            let chunk = match reader.fill_buf() {
                Ok(chunk) => chunk,
                Err(error) if error.kind() == io::ErrorKind::Interrupted => continue,
                Err(error) => return Err(error),
            };
            if chunk.is_empty() {
                break;
            }
            seen_any = true;
            let end = chunk.iter().position(|&b| b == b'\n');
            let part = end.unwrap_or(chunk.len());
            // keep bytes only while the line still fits: past the cap they are only counted
            if total < max {
                let room = max - total;
                line.extend_from_slice(&chunk[..part.min(room)]);
            }
            total += part;
            (end.map_or(chunk.len(), |i| i + 1), end.is_some())
        };
        reader.consume(used);
        if found_end {
            return Ok(finish(&line, total, max));
        }
    }
    if !seen_any {
        return Ok(Line::Eof);
    }
    Ok(finish(&line, total, max))
}

fn finish(line: &[u8], total: usize, max: usize) -> Line {
    if total > max {
        Line::TooLong(total)
    } else {
        // a stray carriage return from a serial bridge is not part of the reading
        Line::Text(
            String::from_utf8_lossy(line)
                .trim_end_matches('\r')
                .to_string(),
        )
    }
}

#[cfg(test)]
mod tests {
    use super::{read_line, Line};
    use std::io::{BufReader, Cursor};

    #[test]
    fn reads_lines_and_eof() {
        let mut r = Cursor::new(b"one\ntwo\r\nthree".to_vec());
        assert_eq!(read_line(&mut r, 100).unwrap(), Line::Text("one".into()));
        assert_eq!(read_line(&mut r, 100).unwrap(), Line::Text("two".into()));
        assert_eq!(read_line(&mut r, 100).unwrap(), Line::Text("three".into()));
        assert_eq!(read_line(&mut r, 100).unwrap(), Line::Eof);
    }

    #[test]
    fn long_line_is_dropped_and_the_next_still_read() {
        let mut data = vec![b'x'; 1000];
        data.extend_from_slice(b"\nok\n");
        let mut r = Cursor::new(data);
        assert_eq!(read_line(&mut r, 10).unwrap(), Line::TooLong(1000));
        assert_eq!(read_line(&mut r, 10).unwrap(), Line::Text("ok".into()));
    }

    #[test]
    fn line_of_exactly_the_cap_is_kept() {
        let mut r = Cursor::new(b"abcde\nabcdef\n".to_vec());
        assert_eq!(read_line(&mut r, 5).unwrap(), Line::Text("abcde".into()));
        assert_eq!(read_line(&mut r, 5).unwrap(), Line::TooLong(6));
    }

    #[test]
    fn cap_holds_across_small_buffers() {
        let data = vec![b'y'; 5000];
        let mut r = BufReader::with_capacity(7, Cursor::new(data));
        assert_eq!(read_line(&mut r, 100).unwrap(), Line::TooLong(5000));
        assert_eq!(read_line(&mut r, 100).unwrap(), Line::Eof);
    }

    /// a reader that hands out its lines and then fails the way a serial device that was unplugged does.
    struct Unplugged {
        data: Cursor<Vec<u8>>,
        interrupted: bool,
    }

    impl std::io::Read for Unplugged {
        fn read(&mut self, buf: &mut [u8]) -> std::io::Result<usize> {
            if !self.interrupted {
                self.interrupted = true;
                return Err(std::io::ErrorKind::Interrupted.into());
            }
            match self.data.read(buf)? {
                0 => Err(std::io::Error::other("input/output error (simulated)")),
                n => Ok(n),
            }
        }
    }

    #[test]
    fn a_read_error_is_reported_and_never_passed_off_as_the_end_of_input() {
        use super::pump;
        let mut reader = BufReader::new(Unplugged {
            data: Cursor::new(b"one\ntwo\n".to_vec()),
            interrupted: false,
        });
        let mut seen = Vec::new();
        pump(&mut reader, 100, |line| {
            seen.push(line);
            true
        });
        assert_eq!(
            seen,
            vec![
                Line::Text("one".into()),
                Line::Text("two".into()),
                Line::Failed("input/output error (simulated)".into()),
            ]
        );
    }

    #[test]
    fn pump_ends_with_eof_and_stops_when_asked() {
        use super::pump;
        let mut seen = Vec::new();
        pump(&mut Cursor::new(b"a\nb\n".to_vec()), 100, |line| {
            seen.push(line);
            true
        });
        assert_eq!(
            seen,
            vec![Line::Text("a".into()), Line::Text("b".into()), Line::Eof]
        );
        let mut count = 0;
        pump(&mut Cursor::new(b"a\nb\n".to_vec()), 100, |_| {
            count += 1;
            false
        });
        assert_eq!(count, 1);
    }

    /// hands out its chunks one read at a time, with an interrupted read before the second.
    struct Chunks {
        parts: Vec<&'static [u8]>,
        interrupt_before: usize,
        reads: usize,
    }

    impl std::io::Read for Chunks {
        fn read(&mut self, buf: &mut [u8]) -> std::io::Result<usize> {
            if self.reads == self.interrupt_before {
                self.interrupt_before = usize::MAX;
                return Err(std::io::ErrorKind::Interrupted.into());
            }
            let Some(chunk) = self.parts.get(self.reads) else {
                return Ok(0);
            };
            self.reads += 1;
            buf[..chunk.len()].copy_from_slice(chunk);
            Ok(chunk.len())
        }
    }

    #[test]
    fn an_interrupted_read_in_the_middle_of_a_line_keeps_the_part_already_read() {
        use super::pump;
        let mut reader = BufReader::new(Chunks {
            parts: vec![br#"{"device_id":"a","#, b"\"v\":1}\n"],
            interrupt_before: 1,
            reads: 0,
        });
        let mut seen = Vec::new();
        pump(&mut reader, 100, |line| {
            seen.push(line);
            true
        });
        assert_eq!(
            seen,
            vec![Line::Text(r#"{"device_id":"a","v":1}"#.into()), Line::Eof]
        );
    }
}
