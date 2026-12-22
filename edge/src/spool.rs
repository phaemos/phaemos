//! a disk-backed queue of readings waiting to be forwarded.
//!
//! each reading is one record in an append-only file, synced to disk before it is acknowledged, so a
//! power cut or network outage never loses telemetry. A record is `<unix seconds>\t<json>\n` and the
//! file starts with a header line `#phaemos-spool <generation>`. When the first records may have been
//! sent before (they were loaded without the cursor) the header says how many:
//! `#phaemos-spool <generation> resend=<n>`. It is written in the same rename as the records, so the
//! mark holds across any number of restarts.
//!
//! the waiting readings are also held in memory, so a forwarding pass never rereads the file. How far
//! the forwarder has got is kept in a small cursor file beside the spool (`<generation> <offset>`).
//! The cursor is saved after a batch rather than after every reading. The file itself is only
//! rewritten once enough has been consumed, so forwarding a long backlog does not rewrite the whole
//! spool for each reading. A crash can send the last unsaved batch again, never lose one.
//!
//! the spool is capped by bytes and by age. When a cap is hit the oldest readings are dropped first
//! and the count is returned so it can be logged.
//!
//! a damaged record (bytes that are not UTF-8, no time stamp or not a reading) is never forwarded. It is
//! copied as it was to `<spool>.damaged` with the time and the reason, so an operator can look at it, and
//! the records after it load as usual.

use std::collections::VecDeque;
use std::fs::{self, File, OpenOptions};
use std::io::{self, Read, Write};
use std::path::{Path, PathBuf};
use std::time::Instant;

use crate::backoff;
use crate::fsutil;
use crate::reading;

const HEADER: &str = "#phaemos-spool ";
/// the spool file is rewritten once this much of its front has been consumed.
const COMPACT_BYTES: u64 = 1024 * 1024;
/// the rejected file is rotated once it passes this size, so it cannot fill the disk either.
/// the API honours `observed_at` up to seven days back and refuses an older one (`observed_at_too_old`). A
/// reading older than this is dropped and counted, because stamping a week-old reading as arriving now would
/// put it in the wrong place in the history. An hour is left off so a reading never crosses the line on the way.
const OBSERVED_MAX_AGE_SECS: u64 = 7 * 24 * 3600 - 3600;
const REJECTED_MAX_BYTES: u64 = 4 * 1024 * 1024;
/// the most bytes one start writes to the damaged file. A badly damaged spool (a disk fault that
/// turned it into many short lines) would otherwise copy itself many times over in one go, because
/// each line gains a time and a reason. What is past this is counted in the log and in one line at
/// the end of the file.
const DAMAGED_KEEP_BYTES: usize = 4 * 1024 * 1024;

#[derive(Clone, Copy, Debug)]
pub struct Limits {
    pub max_bytes: u64,
    pub max_age_secs: u64,
}

impl Default for Limits {
    fn default() -> Self {
        Self {
            max_bytes: 8 * 1024 * 1024,
            max_age_secs: 7 * 24 * 3600,
        }
    }
}

/// a forward jump of the wall clock larger than this is not believed at once.
const JUMP_SECS: u64 = 3600;
/// a jump is believed once it has held, still consistent, for this long (on the monotonic clock).
const CONFIRM_SECS: u64 = 60;

/// guards the age cap against a wall clock that jumps. A clock that steps forward by years (a
/// Raspberry Pi with no real-time clock being set by the network or a bad time source) would make
/// every spooled reading look old and drop the lot. The wall clock is compared with the monotonic
/// clock: a jump of more than an hour is ignored (the time is taken as the last good time plus the
/// monotonic time since) until a later reading, at least a minute on, shows the new time has held.
#[derive(Default)]
pub struct ClockGuard {
    anchor_wall: Option<u64>,
    anchor_mono: u64,
    pending: Option<(u64, u64)>,
}

impl ClockGuard {
    /// returns the wall time to judge ages with. `mono` is seconds on a clock that only moves forward.
    pub fn trusted(&mut self, wall: u64, mono: u64) -> u64 {
        let Some(anchor_wall) = self.anchor_wall else {
            self.anchor_wall = Some(wall);
            self.anchor_mono = mono;
            return wall;
        };
        let expected = anchor_wall.saturating_add(mono.saturating_sub(self.anchor_mono));
        if wall.abs_diff(expected) <= JUMP_SECS {
            self.anchor_wall = Some(wall);
            self.anchor_mono = mono;
            self.pending = None;
            return wall;
        }
        match self.pending {
            Some((seen_wall, seen_mono)) if mono.saturating_sub(seen_mono) >= CONFIRM_SECS => {
                let consistent =
                    wall.abs_diff(seen_wall.saturating_add(mono - seen_mono)) <= JUMP_SECS;
                if consistent {
                    self.anchor_wall = Some(wall);
                    self.anchor_mono = mono;
                    self.pending = None;
                    return wall;
                }
                self.pending = Some((wall, mono));
            }
            Some(_) => {}
            None => self.pending = Some((wall, mono)),
        }
        expected
    }
}

pub struct Entry {
    pub ts: u64,
    pub line: String,
    size: u64,
}

pub struct Spool {
    path: PathBuf,
    cursor_path: PathBuf,
    rejected_path: PathBuf,
    limits: Limits,
    generation: u64,
    header_len: u64,
    /// file offset of the first reading not yet consumed.
    consumed: u64,
    /// the offset last written to the cursor file.
    saved: u64,
    file_len: u64,
    live_bytes: u64,
    entries: VecDeque<Entry>,
    guard: ClockGuard,
    started: Instant,
    /// damaged records set aside when the spool was opened.
    damaged: usize,
    /// a failed append may have left part of a record at the end of the file. It is cut back to
    /// `file_len` before the next append, so the next record never joins onto it.
    torn: bool,
    /// a rewrite that failed after a reading was already spooled. The reading is safe, so the push
    /// succeeds and the caller collects the fault with `take_fault` to report it and back off.
    fault: Option<String>,
    /// how many rewrites after a push have failed in a row and when the next may be tried. Until
    /// then a push does not try again, so a full disk does not cost a full rewrite on every reading.
    rewrite_failures: u32,
    rewrite_after: Option<Instant>,
    /// how many readings at the front were loaded without the cursor (a damaged or missing header, a
    /// cursor file that is there but cannot be used) or were marked so in the header. Some of them
    /// may have been sent already.
    resend: usize,
}

fn record(ts: u64, line: &str) -> String {
    format!("{ts}\t{line}\n")
}

/// writes one record and syncs it.
fn append(file: &mut File, bytes: &[u8]) -> io::Result<()> {
    #[cfg(test)]
    if let Some(error) = tests::fail_write(file, bytes) {
        return Err(error);
    }
    file.write_all(bytes)?;
    file.sync_data()
}

/// cuts the file back to `len` bytes.
fn cut(file: &File, len: u64) -> io::Result<()> {
    #[cfg(test)]
    if let Some(error) = tests::fail_cut() {
        return Err(error);
    }
    file.set_len(len)
}

enum Record {
    Blank,
    /// the time it was spooled (`None` for a record from before the time stamp existed) and the reading.
    Reading(Option<u64>, String),
    /// why it is damaged.
    Damaged(&'static str),
}

/// reads one record of the spool file: `<unix seconds>\t<reading>`. Without a trusted header (a spool
/// from before the header existed or one whose header is damaged) a record may also be the reading
/// alone, so the records after a damaged header still load.
fn parse_record(raw: &[u8], legacy: bool) -> Record {
    let Ok(text) = std::str::from_utf8(raw) else {
        return Record::Damaged("not UTF-8");
    };
    let text = text.trim_end_matches(['\n', '\r']);
    if text.trim().is_empty() {
        return Record::Blank;
    }
    let stamped = text
        .split_once('\t')
        .and_then(|(ts, line)| Some((ts.parse::<u64>().ok()?, line)));
    let (ts, line) = match stamped {
        Some((ts, line)) => (Some(ts), line),
        None if legacy => (None, text.trim()),
        None => return Record::Damaged("no time stamp"),
    };
    if reading::parse_line(line).is_err() {
        return Record::Damaged("not a reading");
    }
    Record::Reading(ts, line.to_string())
}

/// the header line. `resend` is how many records at the front may have been sent before.
fn header_line(generation: u64, resend: usize) -> String {
    if resend > 0 {
        format!("{HEADER}{generation} resend={resend}\n")
    } else {
        format!("{HEADER}{generation}\n")
    }
}

/// reads what follows `#phaemos-spool`: the generation and how many records at the front may have
/// been sent before. Anything else makes it a damaged header, which marks every record anyway.
fn parse_header(rest: &str) -> Option<(u64, usize)> {
    let mut parts = rest.split_whitespace();
    let generation = parts.next()?.parse().ok()?;
    let resend = match parts.next() {
        None => 0,
        Some(part) => part.strip_prefix("resend=")?.parse().ok()?,
    };
    parts.next().is_none().then_some((generation, resend))
}

fn sibling(path: &Path, suffix: &str) -> PathBuf {
    let mut name = path.as_os_str().to_os_string();
    name.push(suffix);
    PathBuf::from(name)
}

impl Spool {
    /// opens the spool, creating it and its folder if needed. A spool from before the header
    /// existed is read and rewritten in the new format.
    ///
    /// returns the spool and the number of readings dropped on opening because they were over a cap.
    ///
    /// # Errors
    ///
    /// returns any error from creating, reading or writing the files.
    pub fn open(path: impl AsRef<Path>, limits: Limits, now: u64) -> io::Result<(Self, usize)> {
        let path = path.as_ref().to_path_buf();
        if let Some(parent) = path.parent().filter(|p| !p.as_os_str().is_empty()) {
            fsutil::ensure_private_dir(parent)?;
        }
        let mut spool = Self {
            cursor_path: sibling(&path, ".cursor"),
            rejected_path: sibling(&path, ".rejected"),
            path,
            limits,
            generation: 1,
            header_len: 0,
            consumed: 0,
            saved: 0,
            file_len: 0,
            live_bytes: 0,
            entries: VecDeque::new(),
            guard: ClockGuard::default(),
            started: Instant::now(),
            damaged: 0,
            torn: false,
            fault: None,
            rewrite_failures: 0,
            rewrite_after: None,
            resend: 0,
        };
        let mut rewrite = false;
        if spool.path.exists() {
            rewrite = spool.load(now)?;
        } else {
            spool.write_fresh()?;
        }
        let dropped = spool.expire(now);
        if rewrite || dropped > 0 {
            spool.compact()?;
        }
        Ok((spool, dropped))
    }

    fn load(&mut self, now: u64) -> io::Result<bool> {
        let meta = fs::symlink_metadata(&self.path)?;
        if meta.file_type().is_symlink() || !meta.is_file() {
            return Err(io::Error::new(
                io::ErrorKind::PermissionDenied,
                format!("{} is a link or not a regular file", self.path.display()),
            ));
        }
        let mut bytes = Vec::new();
        File::open(&self.path)?.read_to_end(&mut bytes)?;
        // a crash in the middle of an append leaves a last line with no newline. It is not a
        // whole reading, so it is cut off.
        let whole = bytes.iter().rposition(|&b| b == b'\n').map_or(0, |i| i + 1);
        if whole < bytes.len() {
            eprintln!(
                "spool: cut off {} bytes of an unfinished last line",
                bytes.len() - whole
            );
            bytes.truncate(whole);
            OpenOptions::new()
                .write(true)
                .open(&self.path)?
                .set_len(whole as u64)?;
        }
        // the bytes are split on newlines first and each line is converted on its own, so every
        // offset below counts raw bytes and agrees with the cursor check
        let mut lines = bytes.split_inclusive(|&b| b == b'\n').peekable();
        let mut offset = 0u64;
        let mut legacy = true;
        // how many records after the header a rewrite marked as possible resends
        let mut marked = 0usize;
        let mut damaged: Vec<(&str, &[u8])> = Vec::new();
        if let Some(first) = lines.peek().copied() {
            let text = String::from_utf8_lossy(first);
            if let Some(rest) = text.trim_end().strip_prefix(HEADER.trim_end()) {
                if let Some((generation, resend)) = parse_header(rest) {
                    self.generation = generation;
                    marked = resend;
                    self.header_len = first.len() as u64;
                    offset = self.header_len;
                    legacy = false;
                    lines.next();
                }
            }
            if legacy && first.starts_with(b"#") {
                // a damaged header: it is set aside like any damaged line and the records after it
                // load as usual. The cursor cannot be matched to this file without the header, so
                // forwarding starts again from the first record. Readings already sent go again
                // and are answered as duplicates or 409: a few sent twice rather than any lost
                eprintln!("spool: the header line is damaged: starting again from the first record, so some readings may be sent twice");
                damaged.push(("damaged header", first));
                offset = first.len() as u64;
                lines.next();
            }
        }
        if legacy {
            // the file is rewritten below under the next generation. It must not be one an old
            // cursor still names: a crash between the rename and the new cursor would leave that
            // cursor matching the rewritten file, pointing past readings never sent
            if let Some(generation) = self.saved_generation() {
                self.generation = generation;
            }
        }
        let (start, doubtful) = if legacy {
            (0, true)
        } else {
            self.read_cursor(offset, bytes.len() as u64, &bytes)
        };
        self.consumed = start;
        self.saved = start;
        let mut position = offset;
        for (index, raw) in lines.enumerate() {
            let size = raw.len() as u64;
            if position >= start {
                match parse_record(raw, legacy) {
                    Record::Blank => {}
                    Record::Reading(ts, line) => {
                        self.live_bytes += size;
                        self.entries.push_back(Entry {
                            ts: ts.unwrap_or(now),
                            line,
                            size,
                        });
                        // the marked records are the first ones after the header, so those loaded
                        // are at the front of the queue
                        if index < marked {
                            self.resend += 1;
                        }
                    }
                    Record::Damaged(why) => damaged.push((why, raw)),
                }
            }
            position += size;
        }
        self.file_len = position;
        if doubtful && !legacy {
            eprintln!("spool: the cursor file is damaged: starting again from the first record, so some readings may be sent twice");
        }
        if doubtful {
            // loaded without a cursor that can be trusted: any of them may have been sent. The
            // rewrite below puts the count in the header, so a restart before they are through
            // keeps the mark
            self.resend = self.entries.len();
        }
        if !damaged.is_empty() {
            // set aside (and synced) before the spool is rewritten without them, so a crash in between
            // can only copy a line twice and never lose one
            let not_kept = self.set_aside(&damaged, now)?;
            self.damaged = damaged.len();
            eprintln!(
                "spool: set aside {} damaged lines in {} (they are not forwarded)",
                damaged.len(),
                self.damaged_path().display()
            );
            if not_kept > 0 {
                eprintln!("spool: {not_kept} of those damaged lines were not copied there, because one start copies at most {DAMAGED_KEEP_BYTES} bytes. The file ends with a line that counts them");
            }
        }
        Ok(doubtful || !damaged.is_empty())
    }

    fn damaged_path(&self) -> PathBuf {
        sibling(&self.path, ".damaged")
    }

    /// appends damaged records to `<spool>.damaged` as `<now>\t<reason>\t<the bytes as they were>`, up to
    /// `DAMAGED_KEEP_BYTES` in all. The first lines are the ones an operator needs to find the fault, so
    /// those are kept. The rest are counted in a last line. Returns how many were not copied.
    fn set_aside(&self, damaged: &[(&str, &[u8])], now: u64) -> io::Result<usize> {
        let path = self.damaged_path();
        if fs::metadata(&path).map_or(0, |m| m.len()) > REJECTED_MAX_BYTES {
            fs::rename(&path, sibling(&path, ".old"))?;
        }
        let mut file = fsutil::open_private_append(&path)?;
        let mut written = 0usize;
        let (mut not_kept, mut not_kept_bytes) = (0usize, 0usize);
        for (why, raw) in damaged {
            let line = raw.strip_suffix(b"\n").unwrap_or(raw);
            let whole = format!("{now}\t{why}\t");
            let (prefix, kept) = if written + whole.len() + line.len() < DAMAGED_KEEP_BYTES {
                (whole, line)
            } else {
                // too long for the room left: its start is kept and the reason says how much. The
                // room is worked out with the longest label (the line's own length in it) and the
                // label then names the bytes really kept. That label is never longer, so the count
                // is exact and the bound still holds
                let label = |kept: usize| {
                    format!("{now}\t{why} (the first {kept} of {} bytes)\t", line.len())
                };
                let room = DAMAGED_KEEP_BYTES.saturating_sub(written + label(line.len()).len() + 1);
                if room == 0 {
                    not_kept += 1;
                    not_kept_bytes += raw.len();
                    continue;
                }
                let kept = room.min(line.len());
                (label(kept), &line[..kept])
            };
            file.write_all(prefix.as_bytes())?;
            file.write_all(kept)?;
            file.write_all(b"\n")?;
            written += prefix.len() + kept.len() + 1;
        }
        if not_kept > 0 {
            writeln!(
                file,
                "{now}\tnot kept\t{not_kept} more damaged lines ({not_kept_bytes} bytes) were not copied here"
            )?;
        }
        file.sync_data()?;
        Ok(not_kept)
    }

    /// the fault of a rewrite that failed after a push had already spooled its reading, if there was
    /// one since the last call.
    pub fn take_fault(&mut self) -> Option<String> {
        self.fault.take()
    }

    /// how many damaged records were set aside when the spool was opened.
    #[must_use]
    pub fn damaged(&self) -> usize {
        self.damaged
    }

    /// whether the oldest waiting reading was loaded without the cursor, at this start or an earlier
    /// one. It may have been sent before: a 409 for it says nothing about the gateway's counter.
    #[must_use]
    pub fn front_may_be_a_resend(&self) -> bool {
        self.resend > 0
    }

    /// the generation the saved cursor names, if it can be read.
    fn saved_generation(&self) -> Option<u64> {
        fs::read_to_string(&self.cursor_path)
            .ok()?
            .split_whitespace()
            .next()?
            .parse()
            .ok()
    }

    /// the saved cursor if it belongs to this file and points at the start of a record, else the
    /// start of the records: sending a few readings twice is better than losing any. The flag says
    /// whether the readings from there on may have been sent before beyond what a crash can leave
    /// (at most 149). A missing cursor or one naming another generation is the normal crash case and
    /// is not. A cursor file that is there but cannot be read or does not point at a record start is
    /// damaged, so any of the readings may have been sent.
    fn read_cursor(&self, header_len: u64, file_len: u64, bytes: &[u8]) -> (u64, bool) {
        let text = match fs::read_to_string(&self.cursor_path) {
            Ok(text) => text,
            Err(error) if error.kind() == io::ErrorKind::NotFound => return (header_len, false),
            Err(_) => return (header_len, true),
        };
        let mut parts = text.split_whitespace();
        let (Some(generation), Some(offset)) = (parts.next(), parts.next()) else {
            return (header_len, true);
        };
        let (Ok(generation), Ok(offset)) = (generation.parse::<u64>(), offset.parse::<u64>())
        else {
            return (header_len, true);
        };
        if generation != self.generation {
            return (header_len, false);
        }
        let aligned = offset == header_len
            || (offset > header_len
                && offset <= file_len
                && bytes.get(usize::try_from(offset - 1).unwrap_or(usize::MAX)) == Some(&b'\n'));
        if aligned {
            (offset, false)
        } else {
            (header_len, true)
        }
    }

    fn write_fresh(&mut self) -> io::Result<()> {
        let header = header_line(self.generation, 0);
        let mut file = fsutil::create_private_new(&self.path)?;
        file.write_all(header.as_bytes())?;
        file.sync_data()?;
        self.header_len = header.len() as u64;
        self.consumed = self.header_len;
        self.saved = self.header_len;
        self.file_len = self.header_len;
        Ok(())
    }

    #[must_use]
    pub fn len(&self) -> usize {
        self.entries.len()
    }

    #[must_use]
    pub fn is_empty(&self) -> bool {
        self.entries.is_empty()
    }

    #[must_use]
    pub fn live_bytes(&self) -> u64 {
        self.live_bytes
    }

    #[must_use]
    pub fn front(&self) -> Option<&Entry> {
        self.entries.front()
    }

    /// the oldest `n` waiting readings, oldest first.
    #[must_use]
    pub fn front_lines(&self, n: usize) -> Vec<String> {
        self.entries
            .iter()
            .take(n)
            .map(|e| e.line.clone())
            .collect()
    }

    #[must_use]
    pub fn lines(&self) -> Vec<String> {
        self.entries.iter().map(|e| e.line.clone()).collect()
    }

    /// appends one reading and syncs it to disk, then drops the oldest readings if a cap is
    /// passed. Returns how many were dropped.
    ///
    /// # Errors
    ///
    /// returns any error from writing or syncing the file.
    pub fn push(&mut self, line: &str, now: u64) -> io::Result<usize> {
        let line = line.trim();
        let text = record(now, line);
        let mut file = fsutil::open_private_append(&self.path)?;
        if self.torn {
            cut(&file, self.file_len)?;
            self.torn = false;
        }
        if let Err(error) = append(&mut file, text.as_bytes()) {
            // part of the record may be on disk. It is cut off now (if that fails too, before the next
            // append) so the next record starts on a line of its own
            self.torn = cut(&file, self.file_len).is_err();
            return Err(error);
        }
        let size = text.len() as u64;
        self.file_len += size;
        self.live_bytes += size;
        self.entries.push_back(Entry {
            ts: now,
            line: line.to_string(),
            size,
        });
        let dropped = self.expire(now);
        // the reading is on disk now. A rewrite that fails from here on is not a failed push: it is
        // kept as a fault for the caller and the rewrite waits before it is tried again
        let waiting = self.rewrite_after.is_some_and(|at| Instant::now() < at);
        if (dropped > 0 || self.consumed - self.header_len >= COMPACT_BYTES) && !waiting {
            match self.compact_if_due() {
                Ok(()) => {
                    self.rewrite_failures = 0;
                    self.rewrite_after = None;
                }
                Err(error) => {
                    self.rewrite_failures = self.rewrite_failures.saturating_add(1);
                    self.rewrite_after =
                        Some(Instant::now() + backoff::delay(self.rewrite_failures));
                    self.fault = Some(format!(
                        "the spool was written but could not be rewritten: {error}"
                    ));
                }
            }
        }
        Ok(dropped)
    }

    /// drops readings over the byte cap or older than the age cap, oldest first. Returns how many.
    pub fn expire(&mut self, now: u64) -> usize {
        let now = self.guard.trusted(now, self.started.elapsed().as_secs());
        let mut dropped = 0;
        while let Some(front) = self.entries.front() {
            let too_old =
                now.saturating_sub(front.ts) > self.limits.max_age_secs.min(OBSERVED_MAX_AGE_SECS);
            let too_big = self.live_bytes > self.limits.max_bytes;
            if !(too_old || too_big) {
                break;
            }
            self.pop_front();
            dropped += 1;
        }
        dropped
    }

    /// takes the oldest reading off the queue. Call `commit` to make that survive a restart.
    pub fn pop_front(&mut self) -> Option<Entry> {
        let entry = self.entries.pop_front()?;
        self.consumed += entry.size;
        self.live_bytes -= entry.size;
        self.resend = self.resend.saturating_sub(1);
        Some(entry)
    }

    /// moves the oldest reading to the rejected file with the API's status and the time, then
    /// takes it off the queue.
    ///
    /// # Errors
    ///
    /// returns any error from writing the rejected file. The reading stays queued then.
    pub fn reject(&mut self, status: u16, code: &str, now: u64) -> io::Result<()> {
        let Some(front) = self.entries.front() else {
            return Ok(());
        };
        if fs::metadata(&self.rejected_path).map_or(0, |m| m.len()) > REJECTED_MAX_BYTES {
            fs::rename(&self.rejected_path, sibling(&self.rejected_path, ".old"))?;
        }
        let mut file = fsutil::open_private_append(&self.rejected_path)?;
        writeln!(
            file,
            "{now}\t{status}\t{code}\t{}\t{}",
            front.ts, front.line
        )?;
        file.sync_data()?;
        self.pop_front();
        Ok(())
    }

    /// makes what has been consumed survive a restart: rewrites the file when it is empty or a
    /// good deal of its front is consumed, otherwise saves the cursor.
    ///
    /// # Errors
    ///
    /// returns any error from writing the files.
    pub fn commit(&mut self) -> io::Result<()> {
        if self.consumed == self.saved {
            return Ok(());
        }
        if self.entries.is_empty() || self.consumed - self.header_len >= COMPACT_BYTES {
            return self.compact();
        }
        self.write_cursor()
    }

    fn compact_if_due(&mut self) -> io::Result<()> {
        if self.entries.is_empty() || self.consumed - self.header_len >= COMPACT_BYTES {
            self.compact()
        } else {
            Ok(())
        }
    }

    fn write_cursor(&mut self) -> io::Result<()> {
        let temp = sibling(&self.cursor_path, ".tmp");
        {
            let mut file = fsutil::create_private_new(&temp)?;
            writeln!(file, "{} {}", self.generation, self.consumed)?;
            file.sync_data()?;
        }
        fs::rename(&temp, &self.cursor_path)?;
        self.saved = self.consumed;
        Ok(())
    }

    /// writes the waiting readings to a new file under the next generation and renames it over the
    /// spool. A cursor left from the old generation no longer matches, so a crash between the
    /// rename and the cursor write cannot point into the wrong place.
    fn compact(&mut self) -> io::Result<()> {
        // a header written by someone else can hold the largest number: start again at 1 then
        let generation = self.generation.checked_add(1).unwrap_or(1);
        // the readings that may have been sent before stay marked in the new file
        let header = header_line(generation, self.resend.min(self.entries.len()));
        let temp = sibling(&self.path, ".tmp");
        let mut written = header.len() as u64;
        {
            let mut file = fsutil::create_private_new(&temp)?;
            file.write_all(header.as_bytes())?;
            for entry in &mut self.entries {
                let text = record(entry.ts, &entry.line);
                file.write_all(text.as_bytes())?;
                // the record written may differ in length from the one read (a record from before
                // the time stamp existed gains one), so the sizes are brought up to date
                entry.size = text.len() as u64;
                written += entry.size;
            }
            file.sync_data()?;
        }
        fs::rename(&temp, &self.path)?;
        self.live_bytes = self.entries.iter().map(|e| e.size).sum();
        self.generation = generation;
        self.header_len = header.len() as u64;
        self.consumed = self.header_len;
        self.file_len = written;
        self.write_cursor()
    }
}

#[cfg(test)]
mod tests {
    use super::{ClockGuard, Limits, Spool};
    use crate::scratch::Scratch;
    use std::cell::Cell;
    use std::fs::File;
    use std::io::{self, Write};
    use std::path::PathBuf;

    thread_local! {
        /// when set, the next append writes only this many bytes and then fails, as a full disk does.
        static FAIL_AFTER: Cell<Option<usize>> = const { Cell::new(None) };
    }

    thread_local! {
        /// how many of the next cuts fail.
        static FAIL_CUTS: Cell<usize> = const { Cell::new(0) };
    }

    pub(super) fn fail_write(file: &mut File, bytes: &[u8]) -> Option<io::Error> {
        let keep = FAIL_AFTER.with(Cell::take)?;
        let _ = file.write_all(&bytes[..keep.min(bytes.len())]);
        Some(io::Error::other("no space left on device (simulated)"))
    }

    pub(super) fn fail_cut() -> Option<io::Error> {
        FAIL_CUTS.with(|n| {
            let left = n.get();
            (left > 0).then(|| {
                n.set(left - 1);
                io::Error::other("input/output error (simulated)")
            })
        })
    }

    /// the spool's path in a folder of the test's own, removed when the test ends.
    fn temp_spool(name: &str) -> Scratch {
        Scratch::new("test", name, "spool.jsonl")
    }

    fn open(path: &PathBuf) -> Spool {
        Spool::open(path, Limits::default(), 1000).unwrap().0
    }

    fn reading(id: &str) -> String {
        format!(r#"{{"device_id":"{id}"}}"#)
    }

    #[test]
    fn keeps_readings_in_order() {
        let path = temp_spool("order");
        let mut spool = open(&path);
        spool.push(&reading("a"), 1000).unwrap();
        spool.push(&reading("b"), 1001).unwrap();
        assert_eq!(spool.lines(), vec![reading("a"), reading("b")]);
    }

    #[test]
    fn pop_and_commit_survive_a_restart() {
        let path = temp_spool("restart");
        let mut spool = open(&path);
        for id in ["a", "b", "c"] {
            spool.push(&reading(id), 1000).unwrap();
        }
        spool.pop_front();
        spool.pop_front();
        spool.commit().unwrap();
        drop(spool);
        assert_eq!(open(&path).lines(), vec![reading("c")]);
    }

    #[test]
    fn uncommitted_pops_are_sent_again_not_lost() {
        let path = temp_spool("uncommitted");
        let mut spool = open(&path);
        spool.push(&reading("a"), 1000).unwrap();
        spool.push(&reading("b"), 1000).unwrap();
        spool.pop_front();
        drop(spool);
        assert_eq!(open(&path).lines(), vec![reading("a"), reading("b")]);
    }

    #[test]
    fn cursor_without_compaction_is_used() {
        let path = temp_spool("cursor");
        let mut spool = open(&path);
        for id in ["a", "b", "c"] {
            spool.push(&reading(id), 1000).unwrap();
        }
        spool.pop_front();
        spool.commit().unwrap();
        // the file is not rewritten for one pop: the cursor alone records it
        let on_disk = std::fs::read_to_string(&path).unwrap();
        assert!(on_disk.contains(r#""a""#));
        drop(spool);
        assert_eq!(open(&path).lines(), vec![reading("b"), reading("c")]);
    }

    #[test]
    fn stale_cursor_after_a_rewrite_is_ignored() {
        let path = temp_spool("stale");
        let mut spool = open(&path);
        spool.push(&reading("a"), 1000).unwrap();
        spool.push(&reading("b"), 1000).unwrap();
        spool.pop_front();
        spool.commit().unwrap(); // cursor of generation 1
        let cursor = std::fs::read_to_string(path.with_extension("jsonl.cursor")).unwrap();
        spool.pop_front();
        spool.commit().unwrap(); // empty: rewritten as generation 2
        spool.push(&reading("c"), 1000).unwrap();
        drop(spool);
        // put the old cursor back, as if the crash came before the new one was written
        std::fs::write(path.with_extension("jsonl.cursor"), cursor).unwrap();
        assert_eq!(open(&path).lines(), vec![reading("c")]);
    }

    #[test]
    fn byte_cap_drops_oldest_first_and_counts() {
        let path = temp_spool("bytes");
        let limits = Limits {
            max_bytes: 120,
            max_age_secs: 1_000_000,
        };
        let (mut spool, _) = Spool::open(&path, limits, 1000).unwrap();
        let mut dropped = 0;
        for i in 0..10 {
            dropped += spool.push(&reading(&format!("n{i}")), 1000).unwrap();
        }
        assert!(dropped > 0);
        assert!(spool.live_bytes() <= 120);
        assert_eq!(spool.lines().last().unwrap(), &reading("n9"));
        assert_eq!(spool.len() + dropped, 10);
        drop(spool);
        let (again, _) = Spool::open(&path, limits, 1000).unwrap();
        assert_eq!(again.len(), 10 - dropped);
    }

    #[test]
    fn age_cap_drops_old_readings() {
        let path = temp_spool("age");
        let limits = Limits {
            max_bytes: 1 << 20,
            max_age_secs: 100,
        };
        let (mut spool, _) = Spool::open(&path, limits, 1000).unwrap();
        spool.push(&reading("old"), 1000).unwrap();
        spool.push(&reading("new"), 1190).unwrap();
        assert_eq!(spool.lines(), vec![reading("new")]);
        assert_eq!(spool.expire(1400), 1);
        assert!(spool.is_empty());
    }

    #[test]
    fn age_cap_applies_when_opening() {
        let path = temp_spool("age-open");
        let mut spool = open(&path);
        spool.push(&reading("a"), 1000).unwrap();
        drop(spool);
        let limits = Limits {
            max_bytes: 1 << 20,
            max_age_secs: 10,
        };
        let (spool, dropped) = Spool::open(&path, limits, 5000).unwrap();
        assert_eq!((dropped, spool.len()), (1, 0));
    }

    #[test]
    fn old_format_spool_is_read_and_converted() {
        let path = temp_spool("legacy");
        std::fs::create_dir_all(path.parent().unwrap()).unwrap();
        std::fs::write(&path, format!("{}\n\n{}\n", reading("a"), reading("b"))).unwrap();
        let mut spool = open(&path);
        assert_eq!(spool.lines(), vec![reading("a"), reading("b")]);
        assert_eq!(spool.front().unwrap().ts, 1000);
        spool.push(&reading("c"), 1001).unwrap();
        drop(spool);
        assert_eq!(open(&path).lines().len(), 3);
    }

    #[test]
    fn unfinished_last_line_is_cut_off() {
        let path = temp_spool("torn");
        let mut spool = open(&path);
        spool.push(&reading("a"), 1000).unwrap();
        drop(spool);
        let mut text = std::fs::read_to_string(&path).unwrap();
        text.push_str("1000\t{\"device_id\":\"hal");
        std::fs::write(&path, text).unwrap();
        let mut spool = open(&path);
        assert_eq!(spool.lines(), vec![reading("a")]);
        spool.push(&reading("b"), 1001).unwrap();
        drop(spool);
        assert_eq!(open(&path).lines(), vec![reading("a"), reading("b")]);
    }

    #[test]
    fn reject_moves_the_line_with_status_and_time() {
        let path = temp_spool("reject");
        let mut spool = open(&path);
        spool.push(&reading("bad"), 1000).unwrap();
        spool.push(&reading("good"), 1000).unwrap();
        spool.reject(422, "invalid_reading", 2000).unwrap();
        spool.commit().unwrap();
        assert_eq!(spool.lines(), vec![reading("good")]);
        let rejected = std::fs::read_to_string(path.with_extension("jsonl.rejected")).unwrap();
        assert_eq!(
            rejected,
            format!("2000\t422\tinvalid_reading\t1000\t{}\n", reading("bad"))
        );
    }

    #[test]
    fn many_pops_compact_without_losing_the_rest() {
        let path = temp_spool("compact");
        let mut spool = open(&path);
        let big = format!(r#"{{"device_id":"{}"}}"#, "x".repeat(50_000));
        for _ in 0..25 {
            spool.push(&big, 1000).unwrap();
        }
        spool.push(&reading("tail"), 1000).unwrap();
        for _ in 0..25 {
            spool.pop_front();
        }
        spool.commit().unwrap();
        let size = std::fs::metadata(&path).unwrap().len();
        assert!(size < 1000, "file was not rewritten: {size}");
        drop(spool);
        assert_eq!(open(&path).lines(), vec![reading("tail")]);
    }

    #[test]
    fn largest_generation_in_a_header_does_not_panic() {
        let path = temp_spool("hostile-gen");
        let mut spool = open(&path);
        spool.push(&reading("a"), 1000).unwrap();
        drop(spool);
        let text = std::fs::read_to_string(&path).unwrap();
        let hostile = text.replacen("#phaemos-spool 1", "#phaemos-spool 18446744073709551615", 1);
        assert_ne!(hostile, text);
        std::fs::write(&path, hostile).unwrap();
        let mut spool = open(&path);
        spool.pop_front();
        spool.commit().unwrap(); // empty: rewritten, which adds one to the generation
        spool.push(&reading("b"), 1001).unwrap();
        drop(spool);
        assert_eq!(open(&path).lines(), vec![reading("b")]);
    }

    #[test]
    fn invalid_utf8_does_not_misalign_the_cursor() {
        // offsets count raw bytes: bytes that are not UTF-8 in a record already forwarded (before the
        // cursor) must not shift where the cursor points
        let path = temp_spool("lossy");
        let mut spool = open(&path);
        spool.push(&reading("a"), 1000).unwrap();
        spool.push(&reading("b"), 1000).unwrap();
        spool.push(&reading("c"), 1000).unwrap();
        spool.pop_front();
        spool.commit().unwrap();
        drop(spool);
        let mut bytes = std::fs::read(&path).unwrap();
        let first = bytes.iter().position(|&b| b == b'\n').unwrap() + 1;
        // a multi-byte character would be cut by a lossy decode: three bytes for one
        bytes.splice(first + 8..first + 9, [0xFF]);
        std::fs::write(&path, &bytes).unwrap();
        let mut spool = open(&path);
        assert_eq!(spool.lines(), vec![reading("b"), reading("c")]);
        assert_eq!(
            spool.damaged(),
            0,
            "a record before the cursor is not judged"
        );
        spool.pop_front();
        spool.commit().unwrap();
        drop(spool);
        assert_eq!(open(&path).lines(), vec![reading("c")]);
    }

    fn damaged_file(path: &std::path::Path) -> Vec<u8> {
        std::fs::read(format!("{}.damaged", path.display())).unwrap_or_default()
    }

    #[test]
    fn a_record_that_is_not_utf8_is_set_aside_and_the_rest_still_load() {
        let path = temp_spool("not-utf8");
        let mut spool = open(&path);
        for id in ["a", "b", "c"] {
            spool.push(&reading(id), 1000).unwrap();
        }
        drop(spool);
        let mut bytes = std::fs::read(&path).unwrap();
        let first = bytes.iter().position(|&b| b == b'\n').unwrap() + 1;
        bytes.splice(first + 8..first + 9, [0xFF, 0xFE, 0xFD]);
        std::fs::write(&path, &bytes).unwrap();
        let spool = Spool::open(&path, Limits::default(), 2000).unwrap().0;
        assert_eq!(spool.lines(), vec![reading("b"), reading("c")]);
        assert_eq!(spool.damaged(), 1);
        let aside = damaged_file(&path);
        assert!(aside.starts_with(b"2000\tnot UTF-8\t1000\t"));
        assert!(
            aside.windows(3).any(|w| w == [0xFF, 0xFE, 0xFD]),
            "kept as it was"
        );
        drop(spool);
        // it is gone from the spool for good and not set aside twice
        let spool = open(&path);
        assert_eq!((spool.len(), spool.damaged()), (2, 0));
        assert_eq!(damaged_file(&path).split(|&b| b == b'\n').count() - 1, 1);
    }

    #[test]
    fn garbage_in_the_middle_is_set_aside_and_never_blocks_the_lines_after_it() {
        let path = temp_spool("garbage");
        let mut spool = open(&path);
        spool.push(&reading("a"), 1000).unwrap();
        drop(spool);
        let mut text = std::fs::read_to_string(&path).unwrap();
        text.push_str("1000\tthis is not json\n");
        text.push_str("no time stamp at all\n");
        text.push_str("x1\t{\"device_id\":\"q\"}\n");
        text.push_str("1000\t{\"temperature\":1}\n");
        text.push_str("1001\t");
        text.push_str(&reading("z"));
        text.push('\n');
        std::fs::write(&path, text).unwrap();
        let spool = Spool::open(&path, Limits::default(), 2000).unwrap().0;
        assert_eq!(spool.lines(), vec![reading("a"), reading("z")]);
        assert_eq!(spool.damaged(), 4);
        let aside = String::from_utf8(damaged_file(&path)).unwrap();
        assert_eq!(
            aside,
            "2000\tnot a reading\t1000\tthis is not json\n\
             2000\tno time stamp\tno time stamp at all\n\
             2000\tno time stamp\tx1\t{\"device_id\":\"q\"}\n\
             2000\tnot a reading\t1000\t{\"temperature\":1}\n"
        );
    }

    #[test]
    fn a_damaged_spool_whose_aside_file_cannot_be_written_is_refused_and_not_forwarded() {
        let path = temp_spool("aside-blocked");
        let mut spool = open(&path);
        spool.push(&reading("a"), 1000).unwrap();
        drop(spool);
        let mut text = std::fs::read_to_string(&path).unwrap();
        text.push_str("1000\tgarbage\n");
        std::fs::write(&path, &text).unwrap();
        // a folder where the file should be: the write fails for root too
        std::fs::create_dir(format!("{}.damaged", path.display())).unwrap();
        assert!(Spool::open(&path, Limits::default(), 2000).is_err());
        assert_eq!(
            std::fs::read_to_string(&path).unwrap(),
            text,
            "the spool is untouched"
        );
    }

    #[test]
    fn a_failed_append_is_cut_off_and_the_next_record_starts_on_its_own_line() {
        let path = temp_spool("full-disk");
        let mut spool = open(&path);
        spool.push(&reading("a"), 1000).unwrap();
        FAIL_AFTER.with(|f| f.set(Some(7)));
        assert!(spool.push(&reading("lost"), 1000).is_err());
        assert_eq!(
            spool.lines(),
            vec![reading("a")],
            "a failed push is not queued"
        );
        spool.push(&reading("b"), 1001).unwrap();
        drop(spool);
        let spool = open(&path);
        assert_eq!(spool.lines(), vec![reading("a"), reading("b")]);
        assert_eq!(spool.damaged(), 0);
    }

    #[test]
    fn a_failed_push_to_an_unwritable_spool_is_an_error_and_queues_nothing() {
        let path = temp_spool("push-blocked");
        let mut spool = open(&path);
        spool.push(&reading("a"), 1000).unwrap();
        // the spool file replaced by a folder: the open for append fails, for root too
        std::fs::remove_file(&path).unwrap();
        std::fs::create_dir(&path).unwrap();
        assert!(spool.push(&reading("b"), 1000).is_err());
        assert_eq!(spool.lines(), vec![reading("a")]);
    }

    #[test]
    fn a_failed_reject_keeps_the_reading_queued() {
        let path = temp_spool("reject-blocked");
        let mut spool = open(&path);
        spool.push(&reading("bad"), 1000).unwrap();
        std::fs::create_dir(format!("{}.rejected", path.display())).unwrap();
        assert!(spool.reject(422, "-", 2000).is_err());
        assert_eq!(spool.lines(), vec![reading("bad")]);
    }

    #[test]
    fn a_failed_commit_is_an_error_and_the_readings_come_back_after_a_restart() {
        let path = temp_spool("commit-blocked");
        let mut spool = open(&path);
        for id in ["a", "b"] {
            spool.push(&reading(id), 1000).unwrap();
        }
        // a folder at the cursor's temporary name cannot be replaced
        std::fs::create_dir(format!("{}.cursor.tmp", path.display())).unwrap();
        spool.pop_front();
        assert!(spool.commit().is_err());
        drop(spool);
        std::fs::remove_dir(format!("{}.cursor.tmp", path.display())).unwrap();
        // sent twice rather than lost
        assert_eq!(open(&path).lines(), vec![reading("a"), reading("b")]);
    }

    #[test]
    #[cfg(unix)]
    fn files_are_private_and_a_linked_spool_is_refused() {
        use std::os::unix::fs::PermissionsExt;
        let path = temp_spool("private");
        let mut spool = open(&path);
        spool.push(&reading("a"), 1000).unwrap();
        spool.reject(400, "-", 1001).unwrap();
        spool.push(&reading("b"), 1000).unwrap();
        spool.pop_front();
        spool.commit().unwrap();
        let dir = path.parent().unwrap();
        assert_eq!(
            std::fs::metadata(dir).unwrap().permissions().mode() & 0o777,
            0o700
        );
        for entry in std::fs::read_dir(dir).unwrap() {
            let entry = entry.unwrap();
            let mode = entry.metadata().unwrap().permissions().mode() & 0o777;
            assert_eq!(mode, 0o600, "{:?}", entry.path());
        }
        drop(spool);
        let real = dir.join("elsewhere");
        std::fs::write(&real, "").unwrap();
        let linked = dir.join("linked.jsonl");
        std::os::unix::fs::symlink(&real, &linked).unwrap();
        assert!(Spool::open(&linked, Limits::default(), 1000).is_err());
    }

    #[test]
    fn a_forward_clock_jump_is_not_believed_at_once() {
        let mut guard = ClockGuard::default();
        assert_eq!(guard.trusted(1_000_000, 0), 1_000_000);
        assert_eq!(guard.trusted(1_000_010, 10), 1_000_010);
        // ten years forward in one step: judged by the last good time plus the time since
        let jumped = 1_000_010 + 10 * 365 * 86_400;
        assert_eq!(guard.trusted(jumped, 20), 1_000_020);
        assert_eq!(guard.trusted(jumped + 30, 50), 1_000_050);
        // a minute later it has held, so it is believed
        assert_eq!(guard.trusted(jumped + 90, 110), jumped + 90);
        assert_eq!(guard.trusted(jumped + 100, 120), jumped + 100);
    }

    #[test]
    fn a_clock_that_keeps_changing_is_never_believed() {
        let mut guard = ClockGuard::default();
        guard.trusted(1_000_000, 0);
        let far = 1_000_000 + 400 * 86_400;
        assert_eq!(guard.trusted(far, 10), 1_000_010);
        assert_eq!(guard.trusted(far + 400 * 86_400, 100), 1_000_100);
        assert_eq!(guard.trusted(far, 200), 1_000_200);
    }

    #[test]
    fn a_backward_jump_does_not_age_anything_either() {
        let mut guard = ClockGuard::default();
        guard.trusted(1_000_000, 0);
        assert_eq!(guard.trusted(500_000, 10), 1_000_010);
    }

    #[test]
    fn a_forward_jump_does_not_drop_the_spool() {
        let path = temp_spool("jump");
        let limits = Limits {
            max_bytes: 1 << 20,
            max_age_secs: 7 * 86_400,
        };
        let (mut spool, _) = Spool::open(&path, limits, 1_000_000).unwrap();
        spool.push(&reading("a"), 1_000_000).unwrap();
        // the clock steps forward a year: nothing is dropped on this pass
        assert_eq!(spool.expire(1_000_000 + 365 * 86_400), 0);
        assert_eq!(spool.len(), 1);
    }

    #[test]
    fn a_reading_too_old_for_observed_at_is_dropped_and_counted_even_with_a_longer_cap() {
        let path = temp_spool("observed-cap");
        // the cap asked for is 30 days, but the API refuses an observed_at older than seven days
        let limits = Limits {
            max_bytes: 1 << 20,
            max_age_secs: 30 * 86_400,
        };
        let day = 86_400;
        let (mut spool, _) = Spool::open(&path, limits, 100 * day).unwrap();
        spool
            .push(&reading("old"), 100 * day - 7 * day - 60)
            .unwrap_or(0);
        drop(spool);
        // a spool written earlier holds readings of several ages
        std::fs::remove_file(&path).unwrap();
        let (mut spool, _) = Spool::open(&path, limits, 94 * day).unwrap();
        for (id, age) in [("old", 7 * day), ("edge", 6 * day), ("new", 60)] {
            spool.push(&reading(id), 94 * day + 6 * day - age).unwrap();
        }
        drop(spool);
        let (spool, dropped) = Spool::open(&path, limits, 100 * day).unwrap();
        assert_eq!(
            (dropped, spool.lines()),
            (1, vec![reading("edge"), reading("new")])
        );
        drop(spool);
        let (spool, dropped) = Spool::open(&path, limits, 101 * day).unwrap();
        assert_eq!((dropped, spool.lines()), (1, vec![reading("new")]));
    }

    #[test]
    fn a_damaged_header_is_set_aside_and_the_records_after_it_still_load() {
        let path = temp_spool("bad-header");
        let mut spool = open(&path);
        for id in ["a", "b", "c"] {
            spool.push(&reading(id), 1000).unwrap();
        }
        drop(spool);
        // one byte of the header changed
        let text = std::fs::read_to_string(&path).unwrap();
        let damaged = text.replacen("#phaemos-spool", "#phaemos-spoon", 1);
        assert_ne!(damaged, text);
        std::fs::write(&path, damaged).unwrap();
        let spool = Spool::open(&path, Limits::default(), 2000).unwrap().0;
        assert_eq!(
            spool.lines(),
            vec![reading("a"), reading("b"), reading("c")]
        );
        assert_eq!(spool.front().unwrap().ts, 1000, "the time stamps are kept");
        assert_eq!(spool.damaged(), 1);
        let aside = String::from_utf8(damaged_file(&path)).unwrap();
        assert_eq!(aside, "2000\tdamaged header\t#phaemos-spoon 1\n");
        drop(spool);
        // the spool was rewritten with a good header: nothing is set aside again
        let spool = open(&path);
        assert_eq!((spool.len(), spool.damaged()), (3, 0));
    }

    #[test]
    fn a_header_damaged_past_recognition_is_one_damaged_line_and_the_rest_still_load() {
        let path = temp_spool("bad-header2");
        let mut spool = open(&path);
        spool.push(&reading("a"), 1000).unwrap();
        drop(spool);
        let mut bytes = std::fs::read(&path).unwrap();
        bytes[0] = 0xFF;
        std::fs::write(&path, &bytes).unwrap();
        let spool = Spool::open(&path, Limits::default(), 2000).unwrap().0;
        assert_eq!((spool.lines(), spool.damaged()), (vec![reading("a")], 1));
    }

    #[test]
    fn a_rewrite_that_fails_after_a_push_keeps_the_reading_and_is_reported_as_a_fault() {
        let path = temp_spool("rewrite-fault");
        let mut spool = open(&path);
        let big = format!(r#"{{"device_id":"{}"}}"#, "x".repeat(50_000));
        for _ in 0..25 {
            spool.push(&big, 1000).unwrap();
        }
        for _ in 0..25 {
            spool.pop_front();
        }
        let blocker = format!("{}.tmp", path.display());
        std::fs::create_dir(&blocker).unwrap();
        // the push itself worked: the reading is on disk and queued
        assert_eq!(spool.push(&reading("kept"), 1000).unwrap(), 0);
        assert_eq!(spool.lines(), vec![reading("kept")]);
        let fault = spool.take_fault().expect("the failed rewrite is reported");
        assert!(fault.contains("could not be rewritten"), "{fault}");
        assert_eq!(spool.take_fault(), None, "reported once");
        // it is not tried again on every reading while it waits
        spool.push(&reading("next"), 1000).unwrap();
        assert_eq!(
            spool.take_fault(),
            None,
            "a rewrite was tried again at once"
        );
        // once the wait is over it is tried again. A second failure waits longer than the first (1 s)
        spool.rewrite_after = Some(std::time::Instant::now());
        let before = std::time::Instant::now();
        spool.push(&reading("third"), 1000).unwrap();
        assert!(spool.take_fault().is_some());
        assert_eq!(spool.rewrite_failures, 2);
        assert!(
            spool.rewrite_after >= Some(before + std::time::Duration::from_secs(2)),
            "the wait before the next rewrite does not grow"
        );
        // it works once there is room
        std::fs::remove_dir(&blocker).unwrap();
        spool.rewrite_after = Some(std::time::Instant::now());
        spool.push(&reading("fourth"), 1000).unwrap();
        assert_eq!((spool.take_fault(), spool.rewrite_failures), (None, 0));
        assert!(std::fs::metadata(&path).unwrap().len() < 1000, "rewritten");
        drop(spool);
        assert_eq!(
            open(&path).lines(),
            vec![
                reading("kept"),
                reading("next"),
                reading("third"),
                reading("fourth")
            ]
        );
    }

    #[test]
    fn a_cut_that_fails_is_tried_again_before_the_next_append() {
        let path = temp_spool("cut-again");
        let mut spool = open(&path);
        spool.push(&reading("a"), 1000).unwrap();
        // the append fails part way and so does the cut straight after it
        FAIL_AFTER.with(|f| f.set(Some(7)));
        FAIL_CUTS.with(|n| n.set(1));
        assert!(spool.push(&reading("lost"), 1000).is_err());
        assert!(spool.torn);
        assert!(std::fs::read_to_string(&path)
            .unwrap()
            .ends_with("1000\t{\""));
        spool.push(&reading("b"), 1001).unwrap();
        drop(spool);
        let spool = open(&path);
        assert_eq!(spool.lines(), vec![reading("a"), reading("b")]);
        assert_eq!(spool.damaged(), 0);
    }

    #[test]
    fn a_cut_that_keeps_failing_fails_the_next_push_too() {
        let path = temp_spool("cut-fails");
        let mut spool = open(&path);
        spool.push(&reading("a"), 1000).unwrap();
        FAIL_AFTER.with(|f| f.set(Some(7)));
        FAIL_CUTS.with(|n| n.set(2));
        assert!(spool.push(&reading("lost"), 1000).is_err());
        // the torn tail is still there, so nothing may be appended after it
        assert!(spool.push(&reading("b"), 1000).is_err());
        assert_eq!(spool.lines(), vec![reading("a")]);
        spool.push(&reading("c"), 1000).unwrap();
        drop(spool);
        assert_eq!(open(&path).lines(), vec![reading("a"), reading("c")]);
    }

    #[test]
    fn one_start_copies_at_most_a_bounded_amount_to_the_damaged_file() {
        let path = temp_spool("damaged-bound");
        let mut spool = open(&path);
        spool.push(&reading("first"), 1000).unwrap();
        drop(spool);
        // a disk fault that turned the spool into short lines: each would gain a time and a reason
        let mut bytes = std::fs::read(&path).unwrap();
        let junk = format!("{}\n", "x".repeat(70));
        for _ in 0..60_000 {
            bytes.extend_from_slice(junk.as_bytes());
        }
        bytes.extend_from_slice(format!("1000\t{}\n", reading("last")).as_bytes());
        std::fs::write(&path, &bytes).unwrap();
        let spool = Spool::open(&path, Limits::default(), 2000).unwrap().0;
        assert_eq!(spool.lines(), vec![reading("first"), reading("last")]);
        assert_eq!(spool.damaged(), 60_000);
        let aside = damaged_file(&path);
        let limit = super::DAMAGED_KEEP_BYTES;
        assert!(aside.len() <= limit + 100, "{} bytes copied", aside.len());
        // the first damaged lines are kept as they were, the rest counted at the end
        assert!(aside.starts_with(format!("2000\tno time stamp\t{junk}").as_bytes()));
        let last = String::from_utf8_lossy(&aside[aside.len() - 100..]).into_owned();
        assert!(
            last.contains("\tnot kept\t") && last.contains("more damaged lines"),
            "{last}"
        );
        let kept = aside
            .split(|&b| b == b'\n')
            .filter(|l| l.ends_with(b"xxx"))
            .count();
        assert!(kept > 1000, "the first lines are kept");
        assert!(last.contains(&format!("{} more", 60_000 - kept)), "{last}");
    }

    #[test]
    fn one_huge_damaged_line_is_cut_to_the_bound_and_says_so() {
        let path = temp_spool("damaged-huge");
        let mut spool = open(&path);
        spool.push(&reading("a"), 1000).unwrap();
        drop(spool);
        let mut bytes = std::fs::read(&path).unwrap();
        bytes.resize(bytes.len() + 5 * 1024 * 1024, b'z');
        bytes.push(b'\n');
        std::fs::write(&path, &bytes).unwrap();
        let spool = Spool::open(&path, Limits::default(), 2000).unwrap().0;
        assert_eq!((spool.lines(), spool.damaged()), (vec![reading("a")], 1));
        let aside = damaged_file(&path);
        assert!(aside.len() <= super::DAMAGED_KEEP_BYTES);
        let (reason, kept) = aside_line(&aside, 0);
        assert!(kept.iter().all(|&b| b == b'z'));
        assert_eq!(
            reason,
            format!(
                "no time stamp (the first {} of {} bytes)",
                kept.len(),
                5 * 1024 * 1024
            ),
            "the label must name the bytes really kept"
        );
    }

    /// the reason and the bytes kept on line `n` (from 0) of the damaged file.
    fn aside_line(aside: &[u8], n: usize) -> (String, Vec<u8>) {
        let line = aside.split(|&b| b == b'\n').nth(n).unwrap();
        let mut parts = line.splitn(3, |&b| b == b'\t');
        let _time = parts.next().unwrap();
        let reason = String::from_utf8(parts.next().unwrap().to_vec()).unwrap();
        (reason, parts.next().unwrap().to_vec())
    }

    #[test]
    fn a_line_cut_after_others_were_copied_says_exactly_how_many_bytes_were_kept() {
        // the first damaged line leaves 50,000 bytes of room, so the second (1,000,000 bytes) is cut to
        // a length with fewer digits than its own. The label must still name the bytes kept
        let path = temp_spool("damaged-second-cut");
        let mut spool = open(&path);
        spool.push(&reading("a"), 1000).unwrap();
        drop(spool);
        let mut bytes = std::fs::read(&path).unwrap();
        bytes.resize(bytes.len() + 4_144_227, b'y');
        bytes.push(b'\n');
        bytes.resize(bytes.len() + 1_000_000, b'z');
        bytes.push(b'\n');
        std::fs::write(&path, &bytes).unwrap();
        let spool = Spool::open(&path, Limits::default(), 2000).unwrap().0;
        assert_eq!((spool.lines(), spool.damaged()), (vec![reading("a")], 2));
        let aside = damaged_file(&path);
        assert!(
            aside.len() <= super::DAMAGED_KEEP_BYTES,
            "{} bytes copied",
            aside.len()
        );
        let (reason, kept) = aside_line(&aside, 0);
        assert_eq!((reason.as_str(), kept.len()), ("no time stamp", 4_144_227));
        let (reason, kept) = aside_line(&aside, 1);
        assert!(kept.len() < 100_000 && kept.iter().all(|&b| b == b'z'));
        assert_eq!(
            reason,
            format!("no time stamp (the first {} of 1000000 bytes)", kept.len()),
            "the label must name the bytes really kept"
        );
    }

    #[test]
    fn a_rewrite_after_a_damaged_header_never_takes_the_generation_an_old_cursor_names() {
        // a spool at generation 2 with the cursor after r2. A damaged line before the cursor is as long
        // as r3's record, so in a rewrite without it the old cursor would land just after r3
        let path = temp_spool("bad-header-generation");
        std::fs::create_dir_all(path.parent().unwrap()).unwrap();
        let record = |id: &str| format!("1000\t{}\n", reading(id));
        let junk = format!("{}\n", "j".repeat(record("r3").len() - 1));
        let header = "#phaemos-spool 2\n";
        let text = format!(
            "{header}{}{junk}{}{}{}",
            record("r1"),
            record("r2"),
            record("r3"),
            record("r4")
        );
        std::fs::write(&path, &text).unwrap();
        let after_r2 = header.len() + record("r1").len() + junk.len() + record("r2").len();
        let cursor_path = format!("{}.cursor", path.display());
        let old_cursor = format!("2 {after_r2}\n");
        std::fs::write(&cursor_path, &old_cursor).unwrap();
        assert_eq!(open(&path).lines(), vec![reading("r3"), reading("r4")]);
        // the header is damaged: every record loads again and the file is rewritten without the
        // damaged lines
        std::fs::write(&path, text.replacen("#phaemos-spool", "#phaemos-spoon", 1)).unwrap();
        let all = vec![reading("r1"), reading("r2"), reading("r3"), reading("r4")];
        assert_eq!(open(&path).lines(), all);
        // a crash between the rename and the new cursor leaves the old cursor behind
        std::fs::write(&cursor_path, &old_cursor).unwrap();
        assert_eq!(
            open(&path).lines(),
            all,
            "the old cursor matched the rewritten file and readings never sent were skipped"
        );
    }

    #[test]
    fn the_readings_loaded_behind_a_damaged_header_are_marked_as_possible_resends() {
        let path = temp_spool("resend-count");
        let mut spool = open(&path);
        for id in ["a", "b"] {
            spool.push(&reading(id), 1000).unwrap();
        }
        assert!(!spool.front_may_be_a_resend(), "a fresh spool");
        drop(spool);
        // the same readings loaded from disk under a good header and with no cursor yet (a crash
        // before the first save) are not marked: what a crash leaves is bounded by the cursor
        let spool = open(&path);
        assert_eq!(spool.len(), 2);
        assert!(!spool.front_may_be_a_resend(), "a trusted spool from disk");
        drop(spool);
        let text = std::fs::read_to_string(&path).unwrap();
        std::fs::write(&path, text.replacen("#phaemos-spool", "#phaemos-spoon", 1)).unwrap();
        let mut spool = open(&path);
        // a reading taken in after the start is new
        spool.push(&reading("c"), 1001).unwrap();
        assert_eq!(marks(&mut spool), vec![true, true, false]);
    }

    /// whether each waiting reading may be a resend, front first. Empties the spool.
    fn marks(spool: &mut Spool) -> Vec<bool> {
        let mut marks = Vec::new();
        while !spool.is_empty() {
            marks.push(spool.front_may_be_a_resend());
            spool.pop_front();
        }
        marks
    }

    #[test]
    fn the_resend_mark_survives_a_restart_part_way_through_the_readings_sent_again() {
        let path = temp_spool("resend-restart");
        let mut spool = open(&path);
        for id in ["a", "b", "c", "d"] {
            spool.push(&reading(id), 1000).unwrap();
        }
        drop(spool);
        let text = std::fs::read_to_string(&path).unwrap();
        std::fs::write(&path, text.replacen("#phaemos-spool", "#phaemos-spoon", 1)).unwrap();
        // the first start after the damage marks all four. Two go and the cursor is saved, then a new
        // reading comes in and the gateway stops before the other two are through
        let mut spool = open(&path);
        spool.pop_front();
        spool.pop_front();
        spool.commit().unwrap();
        spool.push(&reading("e"), 1001).unwrap();
        drop(spool);
        let mut spool = open(&path);
        assert_eq!(
            spool.lines(),
            vec![reading("c"), reading("d"), reading("e")]
        );
        assert_eq!(
            marks(&mut spool),
            vec![true, true, false],
            "a restart lost the mark on readings that may have been sent before"
        );
        // a rewrite keeps the mark too: a damaged line makes the next start rewrite the file while
        // one marked reading is still waiting
        let mut spool = open(&path);
        spool.pop_front();
        spool.commit().unwrap();
        drop(spool);
        let mut text = std::fs::read_to_string(&path).unwrap();
        text.push_str("junk\n");
        std::fs::write(&path, text).unwrap();
        drop(open(&path));
        let mut spool = open(&path);
        assert_eq!(
            spool.damaged(),
            0,
            "the damaged line was set aside at the start before"
        );
        assert_eq!(spool.lines(), vec![reading("d"), reading("e")]);
        assert_eq!(marks(&mut spool), vec![true, false]);
        // once the queue empties the file is rewritten without the mark
        spool.commit().unwrap();
        drop(spool);
        let mut spool = open(&path);
        spool.push(&reading("f"), 1002).unwrap();
        drop(spool);
        assert_eq!(
            marks(&mut open(&path)),
            vec![false],
            "the mark outlived its readings"
        );
    }

    #[test]
    fn a_rewrite_writes_the_mark_into_the_header_and_a_header_it_does_not_know_is_damaged() {
        let path = temp_spool("resend-header");
        let mut spool = open(&path);
        for id in ["a", "b", "c"] {
            spool.push(&reading(id), 1000).unwrap();
        }
        drop(spool);
        let text = std::fs::read_to_string(&path).unwrap();
        std::fs::write(&path, text.replacen("#phaemos-spool", "#phaemos-spoon", 1)).unwrap();
        drop(open(&path));
        let text = std::fs::read_to_string(&path).unwrap();
        assert!(text.starts_with("#phaemos-spool 2 resend=3\n"), "{text}");
        // anything else after the generation is a damaged header: every record is marked
        std::fs::write(&path, text.replacen("resend=3", "resend=1 x", 1)).unwrap();
        assert_eq!(marks(&mut open(&path)), vec![true, true, true]);
    }

    #[test]
    fn a_cursor_file_that_cannot_be_used_marks_every_reading_as_a_possible_resend() {
        let path = temp_spool("resend-cursor");
        let cursor = format!("{}.cursor", path.display());
        let mut spool = open(&path);
        for id in ["a", "b", "c"] {
            spool.push(&reading(id), 1000).unwrap();
        }
        spool.pop_front();
        spool.commit().unwrap();
        drop(spool);
        let good = std::fs::read_to_string(&cursor).unwrap();
        let generation = good.split_whitespace().next().unwrap().to_string();
        // a cursor of the previous generation is what a crash in a rewrite leaves: not marked
        std::fs::write(&cursor, "0 16\n").unwrap();
        let spool = open(&path);
        assert_eq!(spool.len(), 3);
        assert!(!spool.front_may_be_a_resend(), "an old generation's cursor");
        drop(spool);
        // overwritten with NUL bytes, cut to one field or pointing inside a record: any reading in the
        // file may have been sent. A restart keeps the mark
        for damaged in [
            "\0\0\0\0\n".to_string(),
            format!("{generation}\n"),
            format!("{generation} 20\n"),
        ] {
            let text = std::fs::read_to_string(&path).unwrap();
            let fresh = format!("#phaemos-spool {generation}\n");
            let records = text.split_once('\n').unwrap().1;
            std::fs::write(&path, format!("{fresh}{records}")).unwrap();
            std::fs::write(&cursor, &damaged).unwrap();
            drop(open(&path));
            let mut spool = open(&path);
            assert_eq!(
                (spool.len(), marks(&mut spool)),
                (3, vec![true, true, true]),
                "cursor {damaged:?}"
            );
        }
    }
}
