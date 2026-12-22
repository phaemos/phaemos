//! `phaemos-edge`: reads readings as JSON lines on stdin (for example from a serial
//! bridge that writes them), spools them to disk and forwards them to the PHAEMOS API.
//!
//! usage: `PHAEMOS_DEVICE_KEY=KEY phaemos-edge --url https://api.phaemos.com [--spool PATH]`
//!
//! the key is never taken from the command line, because the process list shows it.

mod http;

use std::io::{self, BufReader};
use std::process::ExitCode;
use std::sync::mpsc;
use std::thread;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use phaemos_edge::forward::{flush, Flushed, Runs, Stop};
use phaemos_edge::input::{pump, Line};
use phaemos_edge::settings::{Parsed, HELP};
use phaemos_edge::stamp::Stamper;
use phaemos_edge::{backoff, reading, settings, spool::Spool};

/// the longest one forwarding pass runs before the loop goes back to reading input.
const PASS_BUDGET: Duration = Duration::from_secs(2);
/// how many input lines may wait in memory for the loop. A full queue makes the reader wait.
/// The pipe behind it then fills, so this is a few seconds of a busy serial link.
const QUEUE_LINES: usize = 4096;

fn now_secs() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map_or(0, |d| d.as_secs())
}

fn main() -> ExitCode {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let config = match settings::parse(&args, |name| std::env::var(name).ok()) {
        Ok(Parsed::Run(config)) => config,
        Ok(Parsed::Help) => {
            print!("{HELP}");
            return ExitCode::SUCCESS;
        }
        Ok(Parsed::Version) => {
            println!("phaemos-edge {}", env!("CARGO_PKG_VERSION"));
            return ExitCode::SUCCESS;
        }
        Err(message) => {
            eprintln!("error: {message}");
            return ExitCode::from(2);
        }
    };
    for notice in &config.notices {
        eprintln!("notice: {notice}");
    }
    if config.api_url.starts_with("http://") {
        eprintln!(
            "WARNING: plain HTTP: the key and the readings are not encrypted. Bench use only."
        );
    }
    let (mut spool, dropped) = match Spool::open(&config.spool, config.limits, now_secs()) {
        Ok(opened) => opened,
        Err(error) => {
            eprintln!("error: cannot open spool {}: {error}", config.spool);
            return ExitCode::FAILURE;
        }
    };
    if dropped > 0 {
        eprintln!("spool: dropped {dropped} readings over the size or age cap");
    }
    let damaged = spool.damaged();
    let mut stamper = match Stamper::open(format!("{}.boot", config.spool), now_secs()) {
        Ok(stamper) => stamper,
        Err(error) => {
            eprintln!("error: cannot keep the boot counter beside the spool: {error}");
            return ExitCode::FAILURE;
        }
    };
    eprintln!("gateway boot {}", stamper.boot());
    let mut sender = http::UreqSender::new(&config.api_url, config.api_key.clone());

    // a thread reads input and the loop spools it. A forwarding pass is cut short after a couple
    // of seconds and the loop then comes back to the queue, so a slow server never leaves input
    // unread (an unread pipe fills and a serial bridge behind it loses bytes)
    let (tx, rx) = mpsc::sync_channel::<Line>(QUEUE_LINES);
    let max_line = config.max_line_bytes;
    spawn_reader(tx, max_line);

    let mut waits = Waits::default();
    // counted across passes: a pass in batches judges about one batch before its time is up
    let mut runs = Runs::default();
    let mut totals = Totals::default();
    let mut writes = SpoolWrites::default();
    let mut input_done = false;
    let mut input_failed = false;
    loop {
        let first = match rx.recv_timeout(Duration::from_secs(1)) {
            Ok(line) => Some(line),
            Err(mpsc::RecvTimeoutError::Timeout) => None,
            Err(mpsc::RecvTimeoutError::Disconnected) => Some(Line::Eof),
        };
        // anything already waiting is taken before a pass starts
        for line in first
            .into_iter()
            .chain(std::iter::from_fn(|| rx.try_recv().ok()))
        {
            match line {
                Line::Eof => input_done = true,
                Line::Failed(error) => {
                    eprintln!("error: reading standard input failed: {error}. No more input is taken: the spool is forwarded and the gateway ends with exit code 1");
                    input_done = true;
                    input_failed = true;
                }
                line => {
                    let spooling = (&mut stamper, &mut spool, &mut writes, &mut waits);
                    if let Err(code) = take(line, max_line, spooling) {
                        return code;
                    }
                }
            }
        }
        if !spool.is_empty() && Instant::now() >= waits.retry_at {
            let done = flush(&mut spool, &mut sender, &mut runs, now_secs(), PASS_BUDGET);
            totals.add(&done);
            waits.after_pass(done);
        }
        if input_done && (spool.is_empty() || Instant::now() < waits.retry_at) {
            break;
        }
    }
    let left = spool.len();
    eprintln!(
        "phaemos-edge: forwarded {}, already known to the API {}, set aside as bad {}, dropped over a cap {}, not spooled (write failed) {}, set aside as damaged {damaged}, left in the spool {left}. Of those forwarded, {} went in as backlog (stored at their own time)",
        totals.sent, totals.stale, totals.rejected, totals.dropped, writes.lost, totals.backlog
    );
    ExitCode::from(exit_code(left, input_failed, &writes, waits.last.as_ref()))
}

/// the exit code at the end of a run: a reading that could not be spooled is a failure (1) even
/// when nothing is left, as is an input that failed.
fn exit_code(
    left: usize,
    input_failed: bool,
    writes: &SpoolWrites,
    last: Option<&(Stop, Option<u16>)>,
) -> u8 {
    exit_for(left, input_failed || writes.lost > 0, last)
}

#[derive(Default)]
struct Totals {
    sent: usize,
    stale: usize,
    rejected: usize,
    dropped: usize,
    backlog: usize,
}

impl Totals {
    /// adds up one pass and logs what is worth a line.
    fn add(&mut self, done: &Flushed) {
        if done.stale > 0 {
            eprintln!(
                "{} readings were already known to the API (409)",
                done.stale
            );
        }
        if done.dropped > 0 {
            eprintln!("spool: dropped {} readings over the age cap", done.dropped);
        }
        self.sent += done.sent;
        self.stale += done.stale;
        self.rejected += done.rejected;
        self.dropped += done.dropped;
        self.backlog += done.backlog;
    }
}

/// the exit code at the end of input. Readings left behind are never a quiet 0: the code says why, with
/// the same meanings phaemosctl uses (3 the key was refused, 6 refused or conflicting, 7 rate limited,
/// 8 the server or the network failed). `failed` (the input failed or a reading could not be spooled)
/// is 1 even with nothing left, so a service manager sees that something went wrong.
fn exit_for(left: usize, failed: bool, last: Option<&(Stop, Option<u16>)>) -> u8 {
    if left == 0 {
        return u8::from(failed);
    }
    match last {
        Some((Stop::SpoolFailed(_), _)) => 1,
        _ if failed => 1,
        Some((Stop::AuthRefused, _)) => 3,
        Some((Stop::CounterRefused | Stop::TooManyRejected | Stop::AddressWrong, _)) => 6,
        Some((_, Some(429))) => 7,
        _ => 8,
    }
}

/// reads standard input on its own thread and sends each line to the loop. The last line sent is the
/// end of the input or the error that stopped it.
fn spawn_reader(tx: mpsc::SyncSender<Line>, max_line: usize) {
    thread::spawn(move || {
        let mut input = BufReader::new(io::stdin().lock());
        pump(&mut input, max_line, |line| tx.send(line).is_ok());
    });
}

/// readings that could not be written to the spool. A full disk does not stop the gateway: it keeps
/// forwarding what is spooled (which frees room) and tries again with the next reading. A reading
/// that cannot be spooled is lost, so it is counted and the gateway ends with exit code 1. The fault
/// is logged when it starts and when it clears, not once per reading.
#[derive(Default)]
struct SpoolWrites {
    lost: usize,
    failing: usize,
}

impl SpoolWrites {
    fn failed(&mut self, error: &io::Error) {
        self.lost += 1;
        if self.failing == 0 {
            eprintln!("error: cannot write the spool ({error}): readings are lost until it can be written again. Forwarding carries on");
        }
        self.failing += 1;
    }

    fn worked(&mut self) {
        if self.failing > 0 {
            eprintln!(
                "spool: writable again, {} readings could not be spooled",
                self.failing
            );
            self.failing = 0;
        }
    }
}

/// when the next forwarding pass may start, with how many passes in a row have failed.
struct Waits {
    failures: u32,
    auth_failures: u32,
    /// stops for a counter that is behind since a reading was last delivered. They are counted apart
    /// from `auth_failures`, which a pass that yields or is rate limited clears: after such a stop the
    /// run of 409 answers starts again and a pass judges about one batch, so a pass that yields
    /// always comes between two stops and the wait would never grow. Only a reading the API takes
    /// shows its counter is not ahead.
    counter_stops: u32,
    retry_at: Instant,
    /// how the last pass ended and the status that ended it.
    last: Option<(Stop, Option<u16>)>,
    /// the wrong-address fault is reported once, not on every pass.
    reported_address: bool,
}

impl Default for Waits {
    fn default() -> Self {
        Self {
            failures: 0,
            auth_failures: 0,
            counter_stops: 0,
            retry_at: Instant::now(),
            last: None,
            reported_address: false,
        }
    }
}

impl Waits {
    /// takes in how a forwarding pass ended: the wait before the next pass and what the exit code
    /// is worked out from.
    fn after_pass(&mut self, done: Flushed) {
        if done.sent > 0 {
            // the API took a reading (stored or a duplicate), so its counter for this gateway is not
            // ahead: the next stop for the counter starts again at the shortest long wait
            self.counter_stops = 0;
        }
        self.after(&done.stop);
        self.last = Some((done.stop, done.last_status));
    }

    fn after(&mut self, stop: &Stop) {
        match stop {
            Stop::Empty | Stop::Yield => {
                self.failures = 0;
                self.auth_failures = 0;
            }
            Stop::Retry(wait) => {
                self.failures = self.failures.saturating_add(1);
                self.auth_failures = 0;
                // never retry sooner than the API asked
                let delay = wait.map_or(backoff::delay(self.failures), |w| {
                    w.max(backoff::delay(self.failures))
                });
                self.retry_at = Instant::now() + delay;
            }
            Stop::TooManyRejected => {
                self.failures = self.failures.saturating_add(1);
                self.retry_at = Instant::now() + backoff::delay(self.failures);
            }
            Stop::SpoolFailed(error) => {
                self.failures = self.failures.saturating_add(1);
                // never sooner than a wait already in force (a refused key, a Retry-After, a counter
                // that is behind): a rewrite that fails as a reading is taken in reports here between
                // passes
                let now = Instant::now();
                self.retry_at = self.retry_at.max(now + backoff::delay(self.failures));
                eprintln!(
                    "error: cannot write the spool files ({error}): the readings are kept and forwarding waits {} s",
                    self.retry_at.saturating_duration_since(now).as_secs()
                );
            }
            Stop::AddressWrong => {
                if !self.reported_address {
                    self.reported_address = true;
                    eprintln!("the API answered 404 for the telemetry route: --url is wrong. It must be the base address only, with no path and no trailing slash. The readings are kept and the gateway will try again after a long wait");
                }
                self.auth_failures = self.auth_failures.saturating_add(1);
                self.retry_at = Instant::now() + backoff::auth_delay(self.auth_failures);
            }
            Stop::AuthRefused => {
                self.auth_failures = self.auth_failures.saturating_add(1);
                self.retry_at = Instant::now() + backoff::auth_delay(self.auth_failures);
            }
            Stop::CounterRefused => {
                // the same long waits as a refused key (5 minutes doubling to an hour), from a count
                // of its own that only a delivered reading clears (see `after_pass`)
                self.counter_stops = self.counter_stops.saturating_add(1);
                self.retry_at = Instant::now() + backoff::auth_delay(self.counter_stops);
            }
        }
    }
}

/// what spooling a line needs: the stamper, the spool, the count of failed writes and the waits
/// (a spool fault backs forwarding off).
type Spooling<'a> = (
    &'a mut Stamper,
    &'a mut Spool,
    &'a mut SpoolWrites,
    &'a mut Waits,
);

fn take(line: Line, max_line: usize, spooling: Spooling) -> Result<(), ExitCode> {
    match line {
        Line::Text(text) if !text.trim().is_empty() => accept(&text, spooling),
        Line::TooLong(length) => {
            eprintln!("skipped a line of {length} bytes: over the {max_line} byte cap");
            Ok(())
        }
        _ => Ok(()),
    }
}

/// checks a line, stamps it with the gateway's pair and spools it. Returns the exit code when the
/// boot counter cannot move on. A spool write that fails is counted and the gateway carries on. A
/// rewrite that fails after the reading was spooled is not a lost reading: it is reported as a spool
/// fault and forwarding backs off.
fn accept(text: &str, spooling: Spooling) -> Result<(), ExitCode> {
    let (stamper, spool, writes, waits) = spooling;
    if let Err(problem) = reading::parse_line(text) {
        eprintln!("skipped a line: {problem}");
        return Ok(());
    }
    let ready = match stamper.stamp(text.trim(), now_secs()) {
        Ok(line) => line,
        Err(problem) => {
            eprintln!("error: cannot stamp reading: {problem}");
            return Err(ExitCode::FAILURE);
        }
    };
    match spool.push(&ready, now_secs()) {
        Ok(dropped) => {
            writes.worked();
            if dropped > 0 {
                eprintln!("spool: dropped {dropped} oldest readings over the size or age cap");
            }
        }
        Err(error) => writes.failed(&error),
    }
    if let Some(fault) = spool.take_fault() {
        waits.after(&Stop::SpoolFailed(fault));
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::{accept, exit_code, exit_for, SpoolWrites, Waits};
    use phaemos_edge::forward::{flush, BatchReply, ItemResult, Reply, Runs, Sender, Stop};
    use phaemos_edge::spool::{Limits, Spool};
    use phaemos_edge::stamp::Stamper;
    use std::collections::VecDeque;
    use std::time::{Duration, Instant};

    #[test]
    fn nothing_left_is_a_quiet_zero_and_anything_left_says_why() {
        assert_eq!(exit_for(0, false, None), 0);
        assert_eq!(exit_for(0, false, Some(&(Stop::AuthRefused, Some(401)))), 0);
        assert_eq!(exit_for(3, false, Some(&(Stop::AuthRefused, Some(401)))), 3);
        assert_eq!(
            exit_for(3, false, Some(&(Stop::CounterRefused, Some(409)))),
            6
        );
        assert_eq!(
            exit_for(3, false, Some(&(Stop::AddressWrong, Some(404)))),
            6
        );
        assert_eq!(
            exit_for(3, false, Some(&(Stop::TooManyRejected, Some(422)))),
            6
        );
        assert_eq!(exit_for(3, false, Some(&(Stop::Retry(None), Some(429)))), 7);
        assert_eq!(exit_for(3, false, Some(&(Stop::Retry(None), Some(503)))), 8);
        assert_eq!(exit_for(3, false, Some(&(Stop::Retry(None), None))), 8);
        assert_eq!(exit_for(3, false, None), 8);
    }

    #[test]
    fn a_failed_input_or_spool_write_is_never_a_quiet_zero() {
        assert_eq!(exit_for(0, true, None), 1);
        assert_eq!(exit_for(3, true, Some(&(Stop::Retry(None), Some(503)))), 1);
        let spool = Stop::SpoolFailed("disk full".to_string());
        assert_eq!(exit_for(3, false, Some(&(spool, None))), 1);
    }

    #[test]
    fn a_spool_file_that_could_not_be_written_gives_1_only_with_readings_left() {
        // what --help and the README say. With nothing left the run ends with 0: the readings were
        // answered and what was not saved as forwarded is sent again at the next start
        let fault = || Stop::SpoolFailed("disk full".to_string());
        assert_eq!(exit_for(0, false, Some(&(fault(), None))), 0);
        assert_eq!(exit_for(2, false, Some(&(fault(), None))), 1);
        // a failed input or a lost reading gives 1 whatever is left
        assert_eq!(exit_for(0, true, Some(&(fault(), None))), 1);
        assert_eq!(exit_for(0, true, Some(&(Stop::Empty, None))), 1);
    }

    #[test]
    fn a_spool_write_failure_backs_off_instead_of_trying_every_second() {
        use super::Waits;
        use std::time::{Duration, Instant};
        let mut waits = Waits::default();
        let stop = Stop::SpoolFailed("disk full".to_string());
        waits.after(&stop);
        let first = waits.retry_at;
        waits.after(&stop);
        waits.after(&stop);
        assert!(
            waits.retry_at > first + Duration::from_secs(2),
            "the wait grows"
        );
        assert!(waits.retry_at <= Instant::now() + Duration::from_secs(61));
    }

    /// a test's own folder, removed when the test ends (on a panic too).
    struct Folder(std::path::PathBuf);

    impl Drop for Folder {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.0);
        }
    }

    /// a spool and a stamper in a fresh folder of their own, which goes when the first value is
    /// dropped.
    fn spooling_in(name: &str) -> (Folder, std::path::PathBuf, Spool, Stamper) {
        let dir =
            std::env::temp_dir().join(format!("phaemos-edge-main-{name}-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        let path = dir.join("spool.jsonl");
        let (spool, _) = Spool::open(&path, Limits::default(), 1000).unwrap();
        let stamper = Stamper::open(dir.join("spool.jsonl.boot"), 1000).unwrap();
        (Folder(dir), path, spool, stamper)
    }

    /// over 1 MiB forwarded and a folder at the rewrite's temporary name, so the next push writes its
    /// reading and then fails to rewrite the file, for root too. Returns the folder in the way.
    fn rewrite_will_fail(path: &std::path::Path, spool: &mut Spool) -> String {
        let big = format!(r#"{{"device_id":"{}"}}"#, "x".repeat(50_000));
        for _ in 0..25 {
            spool.push(&big, 1000).unwrap();
        }
        for _ in 0..25 {
            spool.pop_front();
        }
        let blocker = format!("{}.tmp", path.display());
        std::fs::create_dir(&blocker).unwrap();
        blocker
    }

    #[test]
    fn a_reading_that_cannot_be_spooled_is_counted_and_the_gateway_carries_on() {
        let (_dir, path, mut spool, mut stamper) = spooling_in("pushfail");
        // a folder where the spool file should be: every append fails, for root too
        std::fs::remove_file(&path).unwrap();
        std::fs::create_dir(&path).unwrap();
        let (mut writes, mut waits) = (SpoolWrites::default(), Waits::default());
        let reading = r#"{"device_id":"node-1"}"#;
        for _ in 0..2 {
            let spooling = (&mut stamper, &mut spool, &mut writes, &mut waits);
            assert!(
                accept(reading, spooling).is_ok(),
                "the gateway must not end"
            );
        }
        assert_eq!((writes.lost, spool.len()), (2, 0));
        // and the run ends with exit code 1 even with nothing left in the spool
        assert_eq!(exit_code(0, false, &writes, None), 1);
    }

    #[test]
    fn a_rewrite_that_fails_after_the_reading_is_spooled_is_not_a_lost_reading() {
        let (_dir, path, mut spool, mut stamper) = spooling_in("rewritefail");
        let blocker = rewrite_will_fail(&path, &mut spool);
        let (mut writes, mut waits) = (SpoolWrites::default(), Waits::default());
        let spooling = (&mut stamper, &mut spool, &mut writes, &mut waits);
        assert!(accept(r#"{"device_id":"kept"}"#, spooling).is_ok());
        assert_eq!(writes.lost, 0, "the reading is on disk: it was not lost");
        assert_eq!(exit_code(0, false, &writes, None), 0);
        assert_eq!(spool.len(), 1);
        assert_eq!(waits.failures, 1, "the fault backs forwarding off");
        assert!(waits.retry_at > std::time::Instant::now());
        drop(spool);
        std::fs::remove_dir(&blocker).unwrap();
        // the forwarded readings were never saved as forwarded, so they come back too (sent again,
        // never lost) and the reading taken in is behind them
        let (again, _) = Spool::open(&path, Limits::default(), 1000).unwrap();
        assert_eq!(again.len(), 26);
        assert!(again.lines()[25].contains("kept"));
    }

    #[test]
    fn a_spool_fault_never_cuts_short_a_longer_wait_already_in_force() {
        use std::time::Duration;
        let fault = || Stop::SpoolFailed("disk full".to_string());
        // a refused key: five minutes
        let mut waits = Waits::default();
        waits.after(&Stop::AuthRefused);
        let key_wait = waits.retry_at;
        waits.after(&fault());
        assert_eq!(
            waits.retry_at, key_wait,
            "a spool fault cut the key refusal's wait short"
        );
        // the API's Retry-After
        let mut waits = Waits::default();
        waits.after(&Stop::Retry(Some(Duration::from_secs(45))));
        let asked = waits.retry_at;
        waits.after(&fault());
        assert!(
            waits.retry_at >= asked,
            "a spool fault cut the API's Retry-After short"
        );
    }

    #[test]
    fn a_rewrite_that_fails_as_a_reading_is_taken_in_keeps_a_key_refusals_wait() {
        let (_dir, path, mut spool, mut stamper) = spooling_in("rewritewait");
        let _blocker = rewrite_will_fail(&path, &mut spool);
        let (mut writes, mut waits) = (SpoolWrites::default(), Waits::default());
        waits.after(&Stop::AuthRefused);
        let key_wait = waits.retry_at;
        let spooling = (&mut stamper, &mut spool, &mut writes, &mut waits);
        assert!(accept(r#"{"device_id":"kept"}"#, spooling).is_ok());
        assert_eq!(waits.failures, 1, "the fault was reported");
        assert_eq!(
            waits.retry_at, key_wait,
            "the rewrite fault cut the key refusal's wait short"
        );
    }

    #[test]
    fn a_reading_lost_to_a_failed_write_is_never_a_quiet_zero() {
        let mut writes = SpoolWrites::default();
        assert_eq!(exit_code(0, false, &writes, None), 0);
        writes.failed(&std::io::Error::other("no space"));
        assert_eq!(exit_code(0, false, &writes, None), 1);
        assert_eq!(exit_code(0, true, &SpoolWrites::default(), None), 1);
    }

    #[test]
    fn spool_write_failures_are_counted_and_logged_once_per_run() {
        let mut writes = super::SpoolWrites::default();
        let error = std::io::Error::other("no space");
        writes.failed(&error);
        writes.failed(&error);
        assert_eq!((writes.lost, writes.failing), (2, 2));
        writes.worked();
        writes.failed(&error);
        assert_eq!((writes.lost, writes.failing), (3, 1));
    }

    /// what the API in the counter test answers to the next batch.
    #[derive(Clone, Copy)]
    enum Batch {
        /// every reading 409: the API's counter for this gateway is ahead.
        Stale,
        /// the whole batch refused with a 429.
        Limited,
        /// the first reading refused as bad and the rest 409.
        FirstBad,
        /// the first reading stored and the rest 409.
        FirstStored,
    }

    /// an API whose counter for this gateway is ahead: every batch is answered as `Batch::Stale`
    /// once the script is used up. Each answer takes longer than the pass below has, as the real
    /// sender's wait after a batch does, so a pass judges one batch.
    struct Behind {
        script: VecDeque<Batch>,
    }

    impl Sender for Behind {
        fn send(&mut self, _body: &str) -> Result<Reply, String> {
            Err("this API is only sent batches".to_string())
        }

        fn send_batch(&mut self, bodies: &[String]) -> Result<Option<BatchReply>, String> {
            std::thread::sleep(Duration::from_millis(30));
            let mut items = vec![ItemResult::new(409); bodies.len()];
            match self.script.pop_front().unwrap_or(Batch::Stale) {
                Batch::Stale => {}
                Batch::Limited => {
                    return Ok(Some(BatchReply {
                        status: 429,
                        retry_after: Some("1".to_string()),
                        items: None,
                    }))
                }
                Batch::FirstBad => items[0] = ItemResult::new(422),
                Batch::FirstStored => items[0] = ItemResult::new(201),
            }
            Ok(Some(BatchReply {
                status: 200,
                retry_after: None,
                items: Some(items),
            }))
        }
    }

    /// what a forwarding pass of the main loop works on.
    struct Forwarding {
        spool: Spool,
        sender: Behind,
        runs: Runs,
        waits: Waits,
    }

    impl Forwarding {
        /// runs passes as `main` does (without sitting the waits out) until one stops for the
        /// counter, then checks that the next pass has to wait `secs`.
        fn stops_for_the_counter_and_waits(&mut self, secs: u64) {
            for _ in 0..50 {
                assert!(!self.spool.is_empty(), "the spool ran out");
                let budget = Duration::from_millis(20);
                let done = flush(
                    &mut self.spool,
                    &mut self.sender,
                    &mut self.runs,
                    1000,
                    budget,
                );
                let stopped = done.stop == Stop::CounterRefused;
                let before = Instant::now();
                self.waits.after_pass(done);
                if stopped {
                    let wait = Duration::from_secs(secs);
                    assert!(
                        self.waits.retry_at >= before + wait
                            && self.waits.retry_at <= Instant::now() + wait,
                        "this stop set a wait of {:?} where {secs} s was expected",
                        self.waits.retry_at.saturating_duration_since(before)
                    );
                    return;
                }
            }
            panic!("no pass stopped for the counter");
        }
    }

    #[test]
    fn the_wait_after_a_counter_stop_doubles_until_a_reading_is_delivered() {
        let (_dir, _path, mut spool, _stamper) = spooling_in("counterwaits");
        for n in 0..760 {
            spool
                .push(&format!(r#"{{"device_id":"n{n}"}}"#), 1000)
                .unwrap();
        }
        let script = [
            // the first and the second stop: two batches each, the first of them ends its pass as a
            // yield with 100 answers of 409 and the second reaches 150
            Batch::Stale,
            Batch::Stale,
            Batch::Stale,
            Batch::Stale,
            // before the third stop
            Batch::Limited,
            Batch::Stale,
            Batch::Stale,
            // before the fourth
            Batch::FirstBad,
            Batch::Stale,
            // before the fifth
            Batch::FirstStored,
        ];
        let mut gateway = Forwarding {
            spool,
            sender: Behind {
                script: script.into(),
            },
            runs: Runs::default(),
            waits: Waits::default(),
        };
        // the input stays open and every reading is answered 409. A pass that yields comes between
        // two stops and must not start the wait again at 5 minutes
        gateway.stops_for_the_counter_and_waits(300);
        gateway.stops_for_the_counter_and_waits(600);
        // nor must a 429, which says nothing about the counter
        gateway.stops_for_the_counter_and_waits(1200);
        // nor a reading refused as bad: the API may refuse one before it looks at the counter
        gateway.stops_for_the_counter_and_waits(2400);
        // a reading the API stores shows its counter is not ahead, so the next stop waits 5 minutes
        gateway.stops_for_the_counter_and_waits(300);
        assert_eq!(gateway.spool.len(), 760 - 752);
        assert!(gateway.sender.script.is_empty());
    }

    #[test]
    fn a_wrong_address_is_reported_once_and_waited_out_for_a_long_time() {
        use super::Waits;
        use std::time::{Duration, Instant};
        let mut waits = Waits::default();
        waits.after(&Stop::AddressWrong);
        assert!(waits.reported_address);
        assert!(
            waits.retry_at > Instant::now() + Duration::from_secs(290),
            "a 404 must not be retried every few seconds"
        );
        let first = waits.retry_at;
        waits.after(&Stop::AddressWrong);
        assert!(waits.retry_at > first, "the wait grows");
        waits.after(&Stop::Empty);
        assert_eq!(waits.auth_failures, 0);
    }
}
