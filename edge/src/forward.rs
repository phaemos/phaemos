//! forwards spooled readings in order and decides what each reply means.

use std::io;
use std::time::{Duration, Instant};

use crate::outcome::{classify, Outcome};
use crate::spool::Spool;

/// the cursor is saved after this many readings, not after each one.
pub const COMMIT_EVERY: usize = 50;
/// the most readings a crash can make the gateway send again: those answered since the cursor was
/// last saved (fewer than `COMMIT_EVERY`) and a whole batch the API may have stored while its answer
/// was lost with the gateway.
pub const MAX_REPEATS_AFTER_A_CRASH: usize = COMMIT_EVERY - 1 + BATCH_MAX;
/// this many readings in a row refused as bad stop the pass: something other than one bad reading is
/// wrong (a proxy, a changed API) and the rest of the spool is kept.
const REJECTED_RUN_LIMIT: usize = 3;
/// this many 409 answers in a row stop the pass. After a crash up to `MAX_REPEATS_AFTER_A_CRASH`
/// readings that were already accepted are sent again (all but the newest answered 409), so the limit
/// is above that: a longer run means the counter itself is behind (a wiped state folder, a clock set
/// back) and the rest of the spool is kept until an admin accepts a new counter. The run is counted
/// across passes (see `Runs`).
const STALE_RUN_LIMIT: usize = MAX_REPEATS_AFTER_A_CRASH + 1;

/// what one forwarding pass hands on to the next: the run of 409 answers so far. A pass in batches
/// judges about one batch before its time is up (the sender waits after each batch to stay inside the
/// API's allowance), so a run counted within one pass would never reach `STALE_RUN_LIMIT`. Only a
/// reading delivered or refused as bad ends the run. A failure that judges nothing (no reply, a 5xx, a
/// 429) leaves it as it is.
#[derive(Debug, Default)]
pub struct Runs {
    stale: usize,
}

#[derive(Debug)]
pub struct Reply {
    pub status: u16,
    pub retry_after: Option<String>,
}

/// the answer to a batch post: the status of the whole request and, when it was accepted, one status
/// for each reading in the order sent. `items` is `None` when a 2xx body could not be read as the API's
/// answer (cut short, not JSON or with no `results` list), which says nothing about what was stored.
#[derive(Debug)]
pub struct BatchReply {
    pub status: u16,
    pub retry_after: Option<String>,
    pub items: Option<Vec<ItemResult>>,
}

/// the answer for one reading of a batch: the status a single post of it would have had, the API's stable
/// `code` for a refusal and whether a stored reading went in as backlog (never judged as live).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ItemResult {
    pub status: u16,
    pub code: Option<String>,
    pub backlog: bool,
}

impl ItemResult {
    #[must_use]
    pub fn new(status: u16) -> Self {
        Self {
            status,
            code: None,
            backlog: false,
        }
    }
}

/// the most readings sent in one batch post.
pub const BATCH_MAX: usize = 100;
/// the largest batch body sent, in bytes. The API refuses a batch body over 600,000 bytes with a 413
/// (and the proxy in front of it allows no more), so a batch of large readings is cut short here
/// instead. The gap leaves room for a proxy that counts a little differently.
pub const BATCH_MAX_BYTES: usize = 500_000;

/// the size of the batch body `{"readings":[a,b,c]}` that carries `lines`.
#[must_use]
pub fn batch_body_bytes<'a>(lines: impl IntoIterator<Item = &'a str>) -> usize {
    let (count, sum) = lines
        .into_iter()
        .fold((0usize, 0usize), |(n, sum), line| (n + 1, sum + line.len()));
    "{\"readings\":[]}".len() + sum + count.saturating_sub(1)
}

/// the oldest waiting readings that fit in one batch: at most `BATCH_MAX` of them and at most
/// `BATCH_MAX_BYTES` of body. Always at least one, because a line is far below the byte limit.
fn next_batch(spool: &Spool) -> Vec<String> {
    let mut lines: Vec<String> = Vec::new();
    let mut body = "{\"readings\":[]}".len();
    for line in spool.front_lines(BATCH_MAX) {
        let grown = body + line.len() + usize::from(!lines.is_empty());
        if !lines.is_empty() && grown > BATCH_MAX_BYTES {
            break;
        }
        body = grown;
        lines.push(line);
    }
    lines
}

/// sends readings to the API. A transport failure (no network, a time-out) is an `Err`.
pub trait Sender {
    /// sends one reading's JSON.
    ///
    /// # Errors
    ///
    /// returns a description (never holding the key) when no reply came back.
    fn send(&mut self, body: &str) -> Result<Reply, String>;

    /// sends up to `BATCH_MAX` readings in one post. `Ok(None)` means this server has no batch route
    /// (or the sender has learned that it has none), so the caller sends the readings one at a time.
    ///
    /// # Errors
    ///
    /// returns a description (never holding the key) when no reply came back.
    fn send_batch(&mut self, _bodies: &[String]) -> Result<Option<BatchReply>, String> {
        Ok(None)
    }
}

#[derive(Debug, PartialEq, Eq)]
pub enum Stop {
    /// the spool is empty.
    Empty,
    /// the time budget for this pass ran out with readings still queued. Not a failure: go back to
    /// reading input and carry on later.
    Yield,
    /// try again later, after the wait the API named if it named one.
    Retry(Option<Duration>),
    /// the key was refused: wait a long time and keep the spool.
    AuthRefused,
    /// three readings in a row were refused as bad: wait and keep the rest.
    TooManyRejected,
    /// the API answered 404: the address is wrong. Reported once by the caller and waited out for a long time.
    AddressWrong,
    /// a long run of 409 answers: the counter is behind. Wait a long time and keep the rest.
    CounterRefused,
    /// a spool file could not be written (a full disk, a folder made read-only). The reading being
    /// judged stays queued and the gateway backs off rather than asking the API again every second.
    SpoolFailed(String),
}

#[derive(Debug, PartialEq, Eq)]
pub struct Flushed {
    pub sent: usize,
    pub rejected: usize,
    /// answered 409: the API already has this reading or something newer.
    pub stale: usize,
    pub dropped: usize,
    /// readings the API stored as backlog (taken at their own time and never judged as live).
    pub backlog: usize,
    pub stop: Stop,
    /// the status that ended the pass, when a reply did (a 429 says "rate limited", a 5xx says "failed").
    pub last_status: Option<u16>,
}

struct Pass<'a> {
    spool: &'a mut Spool,
    runs: &'a mut Runs,
    now: u64,
    sent: usize,
    rejected: usize,
    stale: usize,
    backlog: usize,
    rejected_run: usize,
    since_commit: usize,
}

impl Pass<'_> {
    /// applies what one reading's answer means. Returns the reason to stop, if there is one.
    fn apply(
        &mut self,
        status: u16,
        retry_after: Option<&str>,
        code: Option<&str>,
    ) -> io::Result<Option<Stop>> {
        let stop = match classify(status, retry_after) {
            Outcome::Sent => {
                self.spool.pop_front();
                self.sent += 1;
                self.rejected_run = 0;
                self.runs.stale = 0;
                None
            }
            Outcome::Stale => {
                // a reading loaded behind a damaged spool header may have been sent before, so its 409
                // says nothing about the counter and is not counted in the run
                if !self.spool.front_may_be_a_resend() {
                    self.runs.stale += 1;
                }
                self.spool.pop_front();
                self.stale += 1;
                self.rejected_run = 0;
                if self.runs.stale >= STALE_RUN_LIMIT {
                    eprintln!(
                        "the API answered 409 {} times in a row: its counter for this gateway is ahead. Keeping {} spooled. Check the state folder was not wiped or the clock set back, then ask an admin to accept a new counter (phaemosctl devices accept-counter)",
                        self.runs.stale,
                        self.spool.len()
                    );
                    // the next pass, after the long wait, counts afresh
                    self.runs.stale = 0;
                    Some(Stop::CounterRefused)
                } else {
                    None
                }
            }
            Outcome::Permanent => {
                eprintln!("the API refused a reading as bad (status {status}): moved to the rejected file");
                self.spool.reject(status, code.unwrap_or("-"), self.now)?;
                self.rejected += 1;
                self.rejected_run += 1;
                self.runs.stale = 0;
                if self.rejected_run >= REJECTED_RUN_LIMIT {
                    eprintln!(
                        "{REJECTED_RUN_LIMIT} readings in a row were refused as bad: stopping this pass and keeping {} spooled. Check the API address and version",
                        self.spool.len()
                    );
                    Some(Stop::TooManyRejected)
                } else {
                    None
                }
            }
            Outcome::NotFound => Some(Stop::AddressWrong),
            Outcome::Auth => {
                eprintln!(
                    "the API refused the key (status {status}): keeping {} spooled and waiting",
                    self.spool.len()
                );
                Some(Stop::AuthRefused)
            }
            Outcome::Retry(wait) => {
                if (300..400).contains(&status) {
                    eprintln!(
                        "the API answered with a redirect (status {status}) and redirects are not followed, so the key is never sent to another address. The address is probably wrong or http:// where https:// is needed. Check --url. Keeping {} spooled",
                        self.spool.len()
                    );
                } else {
                    eprintln!(
                        "the API said try later (status {status}): keeping {} spooled",
                        self.spool.len()
                    );
                }
                Some(Stop::Retry(wait))
            }
        };
        if stop.is_none() {
            self.since_commit += 1;
            if self.since_commit >= COMMIT_EVERY {
                self.spool.commit()?;
                self.since_commit = 0;
            }
        }
        Ok(stop)
    }
}

/// sends pending readings oldest first for at most `budget`, so the caller can go back to reading
/// input. Readings go in batches when the server has a batch route and one at a time when it has not
/// (or when a whole batch is refused, so a bad reading is found and set aside on its own). A reading the
/// API says is bad is moved to the rejected file and the pass carries on, up to three in a row. Any other
/// failure stops the pass with the reading still queued. A spool file that cannot be written ends the
/// pass with `Stop::SpoolFailed`: what was forwarded stays counted and the rest stays queued. `runs`
/// is kept by the caller from one pass to the next.
#[allow(clippy::too_many_lines)]
pub fn flush<S: Sender>(
    spool: &mut Spool,
    sender: &mut S,
    runs: &mut Runs,
    now: u64,
    budget: Duration,
) -> Flushed {
    let started = Instant::now();
    let dropped = spool.expire(now);
    let mut pass = Pass {
        spool,
        runs,
        now,
        sent: 0,
        rejected: 0,
        stale: 0,
        backlog: 0,
        rejected_run: 0,
        since_commit: 0,
    };
    let mut single_only = false;
    // single posts sent in this pass. A pass that turns from a batch to single posts sends one before it
    // may end for time: a batch can use up the whole budget (a slow answer or the wait after it) and the
    // next pass starts with a batch again, so a batch that is never judged would otherwise end every pass
    // with nothing sent and no backoff
    let mut singles = 0usize;
    let mut last_status = None;
    let stop = 'pass: loop {
        if pass.spool.is_empty() {
            break Stop::Empty;
        }
        if started.elapsed() >= budget && !(single_only && singles == 0) {
            break Stop::Yield;
        }
        if !single_only {
            let bodies = next_batch(pass.spool);
            match sender.send_batch(&bodies) {
                Err(error) => {
                    eprintln!(
                        "forward failed, keeping {} spooled: {error}",
                        pass.spool.len()
                    );
                    break Stop::Retry(None);
                }
                Ok(None) => single_only = true,
                Ok(Some(reply)) => {
                    last_status = Some(reply.status);
                    if (200..300).contains(&reply.status) {
                        let Some(items) = reply.items else {
                            // a 2xx whose body is not the API's answer (a proxy or captive portal page, a
                            // body cut short) says nothing about what was stored. Resending is safe because
                            // the gateway's pair makes a repeat a duplicate (200) or stale (409) and never a
                            // second copy, so the readings go one at a time for the rest of this pass. A
                            // single post that gets the same kind of reply is not counted as delivered (see
                            // the sender), so nothing is dropped and the pass ends in the usual backoff
                            eprintln!(
                                "the batch answer (status {}) could not be read as the API's answer: sending these readings one at a time",
                                reply.status
                            );
                            single_only = true;
                            continue;
                        };
                        if items.len() != bodies.len() {
                            eprintln!(
                                "the batch answer held {} results for {} readings: keeping them spooled",
                                items.len(),
                                bodies.len()
                            );
                            break Stop::Retry(None);
                        }
                        for item in items {
                            last_status = Some(item.status);
                            if !matches!(item.status, 200 | 201 | 409 | 422) {
                                // anything else for one reading (a 5xx, an odd status) is not judged here:
                                // that reading and the ones behind it stay queued and the front reading
                                // goes alone next
                                single_only = true;
                                continue 'pass;
                            }
                            if item.status == 201 && item.backlog {
                                pass.backlog += 1;
                            }
                            match pass.apply(item.status, None, item.code.as_deref()) {
                                Ok(None) => {}
                                Ok(Some(stop)) => break 'pass stop,
                                Err(error) => break 'pass spool_failed(&error),
                            }
                        }
                        continue;
                    }
                    match classify(reply.status, reply.retry_after.as_deref()) {
                        // the whole batch was refused as bad or stale: find the cause one reading at a time
                        Outcome::Permanent | Outcome::Stale => single_only = true,
                        _ => match pass.apply(reply.status, reply.retry_after.as_deref(), None) {
                            Ok(None) => {}
                            Ok(Some(stop)) => break stop,
                            Err(error) => break spool_failed(&error),
                        },
                    }
                    continue;
                }
            }
        }
        let Some(front) = pass.spool.front() else {
            break Stop::Empty;
        };
        let body = front.line.clone();
        singles += 1;
        let reply = match sender.send(&body) {
            Ok(reply) => reply,
            Err(error) => {
                eprintln!(
                    "forward failed, keeping {} spooled: {error}",
                    pass.spool.len()
                );
                break Stop::Retry(None);
            }
        };
        last_status = Some(reply.status);
        match pass.apply(reply.status, reply.retry_after.as_deref(), None) {
            Ok(None) => {}
            Ok(Some(stop)) => break stop,
            Err(error) => break spool_failed(&error),
        }
    };
    let (sent, rejected, stale, backlog) = (pass.sent, pass.rejected, pass.stale, pass.backlog);
    // what was forwarded since the last save (one every `COMMIT_EVERY` readings) is saved here. If
    // that fails it is sent again after a restart (and answered as a duplicate or 409), never lost
    let stop = match spool.commit() {
        Ok(()) => stop,
        Err(error) if matches!(stop, Stop::Empty | Stop::Yield) => spool_failed(&error),
        Err(error) => {
            eprintln!("error: cannot save how far forwarding got (the readings are sent again after a restart): {error}");
            stop
        }
    };
    let last_status = if stop == Stop::Empty || stop == Stop::Yield {
        None
    } else {
        last_status
    };
    Flushed {
        sent,
        rejected,
        stale,
        dropped,
        backlog,
        stop,
        last_status,
    }
}

fn spool_failed(error: &io::Error) -> Stop {
    Stop::SpoolFailed(error.to_string())
}

#[cfg(test)]
mod tests {
    use super::{flush, BatchReply, ItemResult, Reply, Runs, Sender, Stop, COMMIT_EVERY};
    use crate::scratch::Scratch;
    use crate::spool::{Limits, Spool};
    use std::collections::VecDeque;
    use std::time::Duration;

    struct Fake {
        replies: VecDeque<Result<Reply, String>>,
        seen: Vec<String>,
    }

    impl Sender for Fake {
        fn send(&mut self, body: &str) -> Result<Reply, String> {
            self.seen.push(body.to_string());
            self.replies.pop_front().unwrap_or(Ok(Reply {
                status: 201,
                retry_after: None,
            }))
        }
    }

    #[allow(clippy::unnecessary_wraps)]
    fn reply(status: u16, retry_after: Option<&str>) -> Result<Reply, String> {
        Ok(Reply {
            status,
            retry_after: retry_after.map(str::to_string),
        })
    }

    fn fake(replies: Vec<Result<Reply, String>>) -> Fake {
        Fake {
            replies: replies.into(),
            seen: Vec::new(),
        }
    }

    /// a spool holding `ids` in a folder of the test's own, which goes when the second value is
    /// dropped: bind it for as long as the spool is used.
    fn spool_with(name: &str, ids: &[&str]) -> (Spool, Scratch) {
        let path = Scratch::new("fwd", name, "spool.jsonl");
        let (mut spool, _) = Spool::open(&path, Limits::default(), 100).unwrap();
        for id in ids {
            spool
                .push(&format!(r#"{{"device_id":"{id}"}}"#), 100)
                .unwrap();
        }
        (spool, path)
    }

    const BUDGET: Duration = Duration::from_secs(60);

    #[test]
    fn sends_everything_in_order() {
        let (mut spool, _dir) = spool_with("all", &["a", "b", "c"]);
        let mut sender = fake(vec![]);
        let out = flush(&mut spool, &mut sender, &mut Runs::default(), 200, BUDGET);
        assert_eq!(
            (out.sent, out.rejected, out.stale, out.dropped, out.stop),
            (3, 0, 0, 0, Stop::Empty)
        );
        assert!(spool.is_empty());
        assert_eq!(sender.seen.len(), 3);
        assert!(sender.seen[0].contains('a'));
    }

    #[test]
    fn a_reading_the_api_calls_bad_does_not_block_the_ones_behind_it() {
        let (mut spool, path) = spool_with("perm", &["bad", "good1", "good2"]);
        let mut sender = fake(vec![reply(422, None)]);
        let out = flush(&mut spool, &mut sender, &mut Runs::default(), 200, BUDGET);
        assert_eq!((out.sent, out.rejected, out.stop), (2, 1, Stop::Empty));
        let rejected = std::fs::read_to_string(format!("{}.rejected", path.display())).unwrap();
        assert!(rejected.starts_with("200\t422\t-\t100\t"));
        assert!(rejected.contains("bad"));
    }

    #[test]
    fn a_404_from_whatever_answers_empties_nothing() {
        let ids: Vec<String> = (0..200).map(|i| format!("n{i}")).collect();
        let refs: Vec<&str> = ids.iter().map(String::as_str).collect();
        let (mut spool, path) = spool_with("404", &refs);
        let mut sender = fake(vec![reply(404, None)]);
        let out = flush(&mut spool, &mut sender, &mut Runs::default(), 200, BUDGET);
        assert_eq!((out.rejected, out.stop), (0, Stop::AddressWrong));
        assert_eq!(spool.len(), 200);
        assert_eq!(sender.seen.len(), 1);
        assert!(!std::path::Path::new(&format!("{}.rejected", path.display())).exists());
    }

    #[test]
    fn three_bad_readings_in_a_row_stop_the_pass_and_keep_the_rest() {
        let ids: Vec<String> = (0..20).map(|i| format!("n{i}")).collect();
        let refs: Vec<&str> = ids.iter().map(String::as_str).collect();
        let (mut spool, _dir) = spool_with("run", &refs);
        let mut sender = fake(vec![reply(400, None), reply(400, None), reply(400, None)]);
        let out = flush(&mut spool, &mut sender, &mut Runs::default(), 200, BUDGET);
        assert_eq!(
            (out.rejected, out.sent, out.stop),
            (3, 0, Stop::TooManyRejected)
        );
        assert_eq!(spool.len(), 17);
    }

    #[test]
    fn bad_readings_that_are_not_in_a_row_do_not_stop_the_pass() {
        let (mut spool, _dir) = spool_with("apart", &["a", "b", "c", "d", "e"]);
        let mut sender = fake(vec![
            reply(400, None),
            reply(400, None),
            reply(201, None),
            reply(400, None),
            reply(400, None),
        ]);
        let out = flush(&mut spool, &mut sender, &mut Runs::default(), 200, BUDGET);
        assert_eq!((out.rejected, out.sent, out.stop), (4, 1, Stop::Empty));
    }

    #[test]
    fn a_conflict_counts_as_stale_and_never_as_rejected() {
        let (mut spool, path) = spool_with("409", &["a", "b", "c"]);
        let mut sender = fake(vec![reply(409, None), reply(409, None), reply(201, None)]);
        let out = flush(&mut spool, &mut sender, &mut Runs::default(), 200, BUDGET);
        assert_eq!(
            (out.stale, out.rejected, out.sent, out.stop),
            (2, 0, 1, Stop::Empty)
        );
        assert!(!std::path::Path::new(&format!("{}.rejected", path.display())).exists());
    }

    #[test]
    fn a_long_run_of_conflicts_keeps_the_rest_of_the_spool() {
        let ids: Vec<String> = (0..300).map(|i| format!("n{i}")).collect();
        let refs: Vec<&str> = ids.iter().map(String::as_str).collect();
        let (mut spool, _dir) = spool_with("409run", &refs);
        let replies = (0..300).map(|_| reply(409, None)).collect();
        let mut sender = fake(replies);
        let out = flush(&mut spool, &mut sender, &mut Runs::default(), 200, BUDGET);
        assert_eq!(out.stop, Stop::CounterRefused);
        assert_eq!(out.stale, 150);
        assert_eq!(spool.len(), 150);
    }

    #[test]
    fn after_a_run_of_conflicts_stops_a_pass_the_next_pass_carries_on_after_it() {
        use super::STALE_RUN_LIMIT;
        // 200 answered 409, then the rest stored. The readings answered 409 have left the spool, so the
        // next pass (after the caller's long wait) neither sends them again nor stops on them: the run
        // that stopped a pass is not carried into the next
        let ids: Vec<String> = (0..260).map(|i| format!("n{i}")).collect();
        let refs: Vec<&str> = ids.iter().map(String::as_str).collect();
        let (mut spool, _dir) = spool_with("409next", &refs);
        let mut sender = fake((0..200).map(|_| reply(409, None)).collect());
        let mut runs = Runs::default();
        let out = flush(&mut spool, &mut sender, &mut runs, 200, BUDGET);
        assert_eq!(
            (out.stale, out.stop),
            (STALE_RUN_LIMIT, Stop::CounterRefused)
        );
        assert_eq!(spool.len(), 260 - STALE_RUN_LIMIT);
        let out = flush(&mut spool, &mut sender, &mut runs, 200, BUDGET);
        assert_eq!(
            (out.stale, out.sent, out.stop),
            (200 - STALE_RUN_LIMIT, 60, Stop::Empty)
        );
        assert!(sender.seen[STALE_RUN_LIMIT].contains(&format!("\"n{STALE_RUN_LIMIT}\"")));
    }

    #[test]
    fn the_most_repeats_a_crash_can_cause_never_stop_the_pass() {
        // after a crash: 49 readings answered but not yet saved, then a whole batch of 100 the API stored
        // while its answer was lost. All but the newest come back 409 and the newest as a duplicate
        use super::MAX_REPEATS_AFTER_A_CRASH;
        assert_eq!(MAX_REPEATS_AFTER_A_CRASH, 149);
        let ids: Vec<String> = (0..160).map(|i| format!("n{i}")).collect();
        let refs: Vec<&str> = ids.iter().map(String::as_str).collect();
        let (mut spool, _dir) = spool_with("crashrepeats", &refs);
        let mut replies: Vec<_> = (0..MAX_REPEATS_AFTER_A_CRASH - 1)
            .map(|_| reply(409, None))
            .collect();
        replies.push(reply(200, None));
        let mut sender = fake(replies);
        let out = flush(&mut spool, &mut sender, &mut Runs::default(), 200, BUDGET);
        assert_eq!(
            (out.stale, out.sent, out.stop),
            (148, 12, Stop::Empty),
            "a legitimate resend was taken for a counter that is behind"
        );
    }

    /// answers every reading as stored and, when post number `at` goes out, copies the spool and its
    /// cursor as they are on disk: what a crash at that moment would leave behind.
    struct CrashAt {
        path: std::path::PathBuf,
        batches: bool,
        at: usize,
        posts: usize,
        answered: usize,
        left: Option<(Vec<u8>, Option<Vec<u8>>, usize)>,
    }

    impl CrashAt {
        fn post(&mut self, readings: usize) {
            self.posts += 1;
            if self.posts == self.at {
                let cursor = std::fs::read(format!("{}.cursor", self.path.display())).ok();
                let spool = std::fs::read(&self.path).unwrap();
                self.left = Some((spool, cursor, self.answered));
            }
            self.answered += readings;
        }
    }

    impl Sender for CrashAt {
        fn send(&mut self, _body: &str) -> Result<Reply, String> {
            self.post(1);
            reply(201, None)
        }

        fn send_batch(&mut self, bodies: &[String]) -> Result<Option<BatchReply>, String> {
            if !self.batches {
                return Ok(None);
            }
            self.post(bodies.len());
            Ok(Some(BatchReply {
                status: 200,
                retry_after: None,
                items: Some(vec![ItemResult::new(201); bodies.len()]),
            }))
        }
    }

    /// a crash while post `at` is in flight: how many readings that were already answered the restart
    /// sends again.
    fn answered_but_sent_again(name: &str, batches: bool, at: usize) -> usize {
        let ids: Vec<String> = (0..250).map(|i| format!("n{i}")).collect();
        let refs: Vec<&str> = ids.iter().map(String::as_str).collect();
        let (mut spool, path) = spool_with(name, &refs);
        let mut sender = CrashAt {
            path: path.to_path_buf(),
            batches,
            at,
            posts: 0,
            answered: 0,
            left: None,
        };
        let out = flush(&mut spool, &mut sender, &mut Runs::default(), 200, BUDGET);
        assert_eq!((out.sent, out.stop), (250, Stop::Empty));
        let (bytes, cursor, answered) = sender.left.expect("the pass reached the crash");
        // the disk as the crash left it, opened as a restart opens it
        let crashed = path.with_file_name("crashed.jsonl");
        std::fs::write(&crashed, bytes).unwrap();
        if let Some(cursor) = cursor {
            std::fs::write(format!("{}.cursor", crashed.display()), cursor).unwrap();
        }
        let (back, _) = Spool::open(&crashed, Limits::default(), 200).unwrap();
        back.len() - (250 - answered)
    }

    #[test]
    fn a_crash_part_way_through_a_pass_sends_fewer_than_commit_every_answered_readings_again() {
        // one at a time, the worst moment: 149 answered and the cursor last saved at 100
        assert_eq!(
            answered_but_sent_again("crash-single", false, 3 * COMMIT_EVERY),
            COMMIT_EVERY - 1
        );
        // in batches the cursor is saved as the answers come in, so with the third batch in flight the
        // first two are not sent again
        assert_eq!(answered_but_sent_again("crash-batch", true, 3), 0);
    }

    #[test]
    fn rate_limit_keeps_the_spool_and_reports_the_wait() {
        let (mut spool, _dir) = spool_with("429", &["a", "b"]);
        let mut sender = fake(vec![reply(429, Some("45"))]);
        let out = flush(&mut spool, &mut sender, &mut Runs::default(), 200, BUDGET);
        assert_eq!(out.stop, Stop::Retry(Some(Duration::from_secs(45))));
        assert_eq!(spool.len(), 2);
        assert_eq!(sender.seen.len(), 1);
    }

    #[test]
    fn wrong_key_keeps_everything_and_rejects_nothing() {
        let (mut spool, path) = spool_with("401", &["a", "b"]);
        let mut sender = fake(vec![reply(401, None)]);
        let out = flush(&mut spool, &mut sender, &mut Runs::default(), 200, BUDGET);
        assert_eq!((out.rejected, out.stop), (0, Stop::AuthRefused));
        assert_eq!(spool.len(), 2);
        assert!(!std::path::Path::new(&format!("{}.rejected", path.display())).exists());
    }

    #[test]
    fn a_redirect_blocks_nothing_for_ever_and_keeps_the_spool() {
        let (mut spool, _dir) = spool_with("307", &["a", "b"]);
        let mut sender = fake(vec![reply(307, None)]);
        let out = flush(&mut spool, &mut sender, &mut Runs::default(), 200, BUDGET);
        assert_eq!(out.stop, Stop::Retry(None));
        assert_eq!(spool.len(), 2);
    }

    #[test]
    fn server_error_and_network_failure_retry() {
        let (mut spool, _dir) = spool_with("5xx", &["a", "b"]);
        let mut sender = fake(vec![reply(201, None), reply(503, None)]);
        let out = flush(&mut spool, &mut sender, &mut Runs::default(), 200, BUDGET);
        assert_eq!((out.sent, out.stop), (1, Stop::Retry(None)));
        assert_eq!(spool.len(), 1);
        let mut sender = fake(vec![Err("time-out".to_string())]);
        let out = flush(&mut spool, &mut sender, &mut Runs::default(), 200, BUDGET);
        assert_eq!(out.stop, Stop::Retry(None));
        assert_eq!(spool.len(), 1);
    }

    #[test]
    fn a_pass_yields_when_its_budget_runs_out() {
        let ids: Vec<String> = (0..10).map(|i| format!("n{i}")).collect();
        let refs: Vec<&str> = ids.iter().map(String::as_str).collect();
        let (mut spool, _dir) = spool_with("budget", &refs);
        let mut sender = fake(vec![]);
        // a zero budget allows no send at all: the caller gets control straight back
        let out = flush(
            &mut spool,
            &mut sender,
            &mut Runs::default(),
            200,
            Duration::ZERO,
        );
        assert_eq!((out.sent, out.stop), (0, Stop::Yield));
        assert_eq!(spool.len(), 10);
    }

    #[test]
    fn a_slow_server_cannot_hold_a_pass_past_its_budget() {
        struct Slow(usize);
        impl Sender for Slow {
            fn send(&mut self, _: &str) -> Result<Reply, String> {
                self.0 += 1;
                std::thread::sleep(Duration::from_millis(60));
                Ok(Reply {
                    status: 201,
                    retry_after: None,
                })
            }
        }
        let ids: Vec<String> = (0..50).map(|i| format!("n{i}")).collect();
        let refs: Vec<&str> = ids.iter().map(String::as_str).collect();
        let (mut spool, _dir) = spool_with("slow", &refs);
        let mut sender = Slow(0);
        let began = std::time::Instant::now();
        let out = flush(
            &mut spool,
            &mut sender,
            &mut Runs::default(),
            200,
            Duration::from_millis(200),
        );
        assert_eq!(out.stop, Stop::Yield);
        assert!(sender.0 < 40, "{} sends in a 200 ms budget", sender.0);
        assert!(began.elapsed() < Duration::from_secs(3));
        assert_eq!(spool.len(), 50 - sender.0);
    }

    #[test]
    fn progress_survives_a_restart() {
        let (mut spool, path) = spool_with("restart", &["a", "b", "c"]);
        let mut sender = fake(vec![reply(201, None), reply(500, None)]);
        flush(&mut spool, &mut sender, &mut Runs::default(), 200, BUDGET);
        drop(spool);
        let (spool, _) = Spool::open(&path, Limits::default(), 200).unwrap();
        assert_eq!(spool.len(), 2);
    }

    #[test]
    fn old_readings_are_dropped_and_counted() {
        let (spool, path) = spool_with("age", &["a", "b"]);
        drop(spool);
        let limits = Limits {
            max_bytes: 1 << 20,
            max_age_secs: 10,
        };
        let (mut spool, _) = Spool::open(&path, limits, 100).unwrap();
        let mut sender = fake(vec![]);
        let out = flush(&mut spool, &mut sender, &mut Runs::default(), 500, BUDGET);
        assert_eq!((out.dropped, out.sent, out.stop), (2, 0, Stop::Empty));
    }

    // ---- the batch route (not yet on the server: these follow the assumed shape) ----

    struct Batching {
        batches: VecDeque<Result<Option<BatchReply>, String>>,
        singles: VecDeque<Result<Reply, String>>,
        batch_sizes: Vec<usize>,
        single_calls: usize,
    }

    impl Sender for Batching {
        fn send(&mut self, _body: &str) -> Result<Reply, String> {
            self.single_calls += 1;
            self.singles.pop_front().unwrap_or(Ok(Reply {
                status: 201,
                retry_after: None,
            }))
        }

        fn send_batch(&mut self, bodies: &[String]) -> Result<Option<BatchReply>, String> {
            self.batch_sizes.push(bodies.len());
            self.batches.pop_front().unwrap_or(Ok(None))
        }
    }

    fn batching(
        batches: Vec<Result<Option<BatchReply>, String>>,
        singles: Vec<Result<Reply, String>>,
    ) -> Batching {
        Batching {
            batches: batches.into(),
            singles: singles.into(),
            batch_sizes: Vec::new(),
            single_calls: 0,
        }
    }

    #[allow(clippy::unnecessary_wraps)]
    fn all_ok(n: usize) -> Result<Option<BatchReply>, String> {
        Ok(Some(BatchReply {
            status: 200,
            retry_after: None,
            items: Some(vec![ItemResult::new(201); n]),
        }))
    }

    fn ids(n: usize) -> Vec<String> {
        (0..n).map(|i| format!("n{i}")).collect()
    }

    #[test]
    fn a_backlog_drains_in_batches_of_at_most_a_hundred() {
        let names = ids(250);
        let refs: Vec<&str> = names.iter().map(String::as_str).collect();
        let (mut spool, _dir) = spool_with("batch250", &refs);
        let mut sender = batching(vec![all_ok(100), all_ok(100), all_ok(50)], vec![]);
        let out = flush(&mut spool, &mut sender, &mut Runs::default(), 200, BUDGET);
        assert_eq!((out.sent, out.stop), (250, Stop::Empty));
        assert_eq!(sender.batch_sizes, vec![100, 100, 50]);
        assert_eq!(sender.single_calls, 0);
    }

    #[test]
    fn a_server_with_no_batch_route_falls_back_to_single_posts() {
        let (mut spool, _dir) = spool_with("nobatch", &["a", "b", "c"]);
        let mut sender = batching(vec![Ok(None)], vec![]);
        let out = flush(&mut spool, &mut sender, &mut Runs::default(), 200, BUDGET);
        assert_eq!((out.sent, out.stop), (3, Stop::Empty));
        assert_eq!(sender.single_calls, 3);
        assert_eq!(
            sender.batch_sizes.len(),
            1,
            "the batch route is tried once and then left alone"
        );
    }

    #[test]
    fn each_reading_in_a_batch_is_judged_on_its_own_status() {
        let (mut spool, path) = spool_with("mixed", &["ok", "bad", "dup", "later", "after"]);
        let mut results: Vec<ItemResult> = [201, 422, 409, 503, 201]
            .into_iter()
            .map(ItemResult::new)
            .collect();
        results[0].backlog = true;
        results[1].code = Some("observed_at_too_old".to_string());
        let reply = BatchReply {
            status: 200,
            retry_after: None,
            items: Some(results),
        };
        // the reading with the odd status (503) is then sent alone and the server is still busy
        let mut sender = batching(
            vec![Ok(Some(reply))],
            vec![Ok(Reply {
                status: 503,
                retry_after: None,
            })],
        );
        let out = flush(&mut spool, &mut sender, &mut Runs::default(), 200, BUDGET);
        assert_eq!(
            (out.sent, out.rejected, out.stale, out.backlog, out.stop),
            (1, 1, 1, 1, Stop::Retry(None))
        );
        assert_eq!(out.last_status, Some(503));
        assert_eq!(sender.single_calls, 1);
        assert_eq!(spool.len(), 2);
        assert!(spool.lines()[0].contains("later") && spool.lines()[1].contains("after"));
        // a 422 goes to the rejected file with the API's code
        let rejected = std::fs::read_to_string(format!("{}.rejected", path.display())).unwrap();
        assert!(rejected.contains("\t422\tobserved_at_too_old\t") && rejected.contains("bad"));
    }

    #[test]
    fn a_batch_refused_as_a_whole_is_retried_one_reading_at_a_time() {
        let (mut spool, _dir) = spool_with("wholebad", &["a", "bad", "c"]);
        let refused = Ok(Some(BatchReply {
            status: 422,
            retry_after: None,
            items: None,
        }));
        let mut sender = batching(
            vec![refused],
            vec![
                Ok(Reply {
                    status: 201,
                    retry_after: None,
                }),
                Ok(Reply {
                    status: 422,
                    retry_after: None,
                }),
            ],
        );
        let out = flush(&mut spool, &mut sender, &mut Runs::default(), 200, BUDGET);
        assert_eq!((out.sent, out.rejected, out.stop), (2, 1, Stop::Empty));
        assert_eq!(sender.single_calls, 3);
    }

    #[test]
    fn batch_level_429_and_key_refusals_stop_the_pass_and_keep_everything() {
        let (mut spool, _dir) = spool_with("batch429", &["a", "b"]);
        let limited = Ok(Some(BatchReply {
            status: 429,
            retry_after: Some("30".to_string()),
            items: None,
        }));
        let mut sender = batching(vec![limited], vec![]);
        let out = flush(&mut spool, &mut sender, &mut Runs::default(), 200, BUDGET);
        assert_eq!(out.stop, Stop::Retry(Some(Duration::from_secs(30))));
        assert_eq!((out.last_status, spool.len()), (Some(429), 2));
        let denied = Ok(Some(BatchReply {
            status: 401,
            retry_after: None,
            items: None,
        }));
        let mut sender = batching(vec![denied], vec![]);
        assert_eq!(
            flush(&mut spool, &mut sender, &mut Runs::default(), 200, BUDGET).stop,
            Stop::AuthRefused
        );
        assert_eq!(spool.len(), 2);
    }

    #[test]
    fn a_batch_answer_with_the_wrong_number_of_results_keeps_the_readings() {
        let (mut spool, _dir) = spool_with("short", &["a", "b", "c"]);
        let mut sender = batching(vec![all_ok(2)], vec![]);
        let out = flush(&mut spool, &mut sender, &mut Runs::default(), 200, BUDGET);
        assert_eq!((out.stop, spool.len()), (Stop::Retry(None), 3));
    }

    #[test]
    fn a_transport_failure_on_a_batch_keeps_the_readings() {
        let (mut spool, _dir) = spool_with("batchnet", &["a", "b"]);
        let mut sender = batching(vec![Err("time-out".to_string())], vec![]);
        let out = flush(&mut spool, &mut sender, &mut Runs::default(), 200, BUDGET);
        assert_eq!((out.stop, spool.len()), (Stop::Retry(None), 2));
    }

    #[test]
    fn all_stale_results_in_a_batch_are_counted_as_stale_and_not_rejected() {
        let (mut spool, path) = spool_with("batchstale", &["a", "b", "c"]);
        let reply = BatchReply {
            status: 200,
            retry_after: None,
            items: Some([200, 409, 409].into_iter().map(ItemResult::new).collect()),
        };
        let mut sender = batching(vec![Ok(Some(reply))], vec![]);
        let out = flush(&mut spool, &mut sender, &mut Runs::default(), 200, BUDGET);
        assert_eq!(
            (out.sent, out.stale, out.rejected, out.stop),
            (1, 2, 0, Stop::Empty)
        );
        assert!(!std::path::Path::new(&format!("{}.rejected", path.display())).exists());
    }

    #[allow(clippy::unnecessary_wraps)]
    fn unreadable_ok() -> Result<Option<BatchReply>, String> {
        Ok(Some(BatchReply {
            status: 200,
            retry_after: None,
            items: None,
        }))
    }

    #[test]
    fn a_batch_2xx_that_cannot_be_read_falls_back_to_single_posts_for_the_pass() {
        let (mut spool, _dir) = spool_with("unreadable", &["a", "b", "c"]);
        let mut sender = batching(vec![unreadable_ok()], vec![]);
        let out = flush(&mut spool, &mut sender, &mut Runs::default(), 200, BUDGET);
        assert_eq!((out.sent, out.stop), (3, Stop::Empty));
        assert_eq!(sender.batch_sizes, vec![3]);
        assert_eq!(sender.single_calls, 3);
    }

    #[test]
    fn when_single_posts_get_the_same_bad_reply_nothing_is_dropped_and_the_pass_backs_off() {
        // the sender turns a 2xx that is not the API's answer into an error, so the pass ends in the
        // usual backoff with every reading still queued. The next pass tries the batch route again
        let (mut spool, path) = spool_with("unreadable2", &["a", "b", "c"]);
        let mut sender = batching(
            vec![unreadable_ok(), unreadable_ok()],
            vec![
                Err("not the API's answer".to_string()),
                Err("not the API's answer".to_string()),
            ],
        );
        for _ in 0..2 {
            let out = flush(&mut spool, &mut sender, &mut Runs::default(), 200, BUDGET);
            assert_eq!(
                (out.sent, out.rejected, out.stop),
                (0, 0, Stop::Retry(None))
            );
            assert_eq!(spool.len(), 3);
        }
        assert_eq!((sender.batch_sizes.len(), sender.single_calls), (2, 2));
        assert!(!std::path::Path::new(&format!("{}.rejected", path.display())).exists());
    }

    #[test]
    fn a_rejected_file_that_cannot_be_written_stops_the_pass_and_keeps_the_reading() {
        let (mut spool, path) = spool_with("rejectfail", &["ok", "bad", "after"]);
        std::fs::create_dir(format!("{}.rejected", path.display())).unwrap();
        let mut sender = fake(vec![reply(201, None), reply(422, None)]);
        let out = flush(&mut spool, &mut sender, &mut Runs::default(), 200, BUDGET);
        assert!(matches!(out.stop, Stop::SpoolFailed(_)), "{:?}", out.stop);
        assert_eq!((out.sent, out.rejected), (1, 0));
        assert_eq!(spool.len(), 2);
        assert!(spool.lines()[0].contains("bad"));
        // the reading forwarded before the failure is saved as forwarded
        drop(spool);
        let (spool, _) = Spool::open(&path, Limits::default(), 200).unwrap();
        assert_eq!(spool.len(), 2);
    }

    #[test]
    fn a_cursor_that_cannot_be_saved_ends_the_pass_as_a_spool_failure() {
        let (mut spool, path) = spool_with("commitfail", &["a", "b", "c"]);
        let blocker = format!("{}.cursor.tmp", path.display());
        std::fs::create_dir(&blocker).unwrap();
        let mut sender = fake(vec![reply(201, None), reply(503, None)]);
        // a retry keeps its own reason (the failure is logged)
        let out = flush(&mut spool, &mut sender, &mut Runs::default(), 200, BUDGET);
        assert_eq!((out.sent, out.stop), (1, Stop::Retry(None)));
        // nothing is lost: after a restart the unsaved reading is sent again
        let (again, _) = Spool::open(&path, Limits::default(), 200).unwrap();
        assert_eq!(again.len(), 3);
        drop(again);
        std::fs::create_dir(&blocker).unwrap_or(());
        // a pass that drains the spool reports the failure
        let mut sender = fake(vec![]);
        let out = flush(&mut spool, &mut sender, &mut Runs::default(), 200, BUDGET);
        assert!(matches!(out.stop, Stop::SpoolFailed(_)), "{:?}", out.stop);
        assert_eq!((out.sent, spool.len()), (2, 0));
    }

    #[test]
    fn a_rejected_file_that_cannot_be_written_stops_a_batch_and_keeps_the_reading() {
        let (mut spool, path) = spool_with("rejectfailbatch", &["ok", "bad", "after"]);
        std::fs::create_dir(format!("{}.rejected", path.display())).unwrap();
        let reply = BatchReply {
            status: 200,
            retry_after: None,
            items: Some([201, 422, 201].into_iter().map(ItemResult::new).collect()),
        };
        let mut sender = batching(vec![Ok(Some(reply))], vec![]);
        let out = flush(&mut spool, &mut sender, &mut Runs::default(), 200, BUDGET);
        assert!(matches!(out.stop, Stop::SpoolFailed(_)), "{:?}", out.stop);
        assert_eq!((out.sent, out.rejected, spool.len()), (1, 0, 2));
        assert!(spool.lines()[0].contains("bad"));
    }

    #[test]
    fn a_batch_of_large_readings_stays_under_the_apis_body_limit() {
        struct Sizes(Vec<usize>, Vec<usize>);
        impl Sender for Sizes {
            fn send(&mut self, _: &str) -> Result<Reply, String> {
                Err("not expected".to_string())
            }
            fn send_batch(&mut self, bodies: &[String]) -> Result<Option<BatchReply>, String> {
                self.0.push(bodies.len());
                self.1
                    .push(batch_body_bytes(bodies.iter().map(String::as_str)));
                Ok(Some(BatchReply {
                    status: 200,
                    retry_after: None,
                    items: Some(vec![ItemResult::new(201); bodies.len()]),
                }))
            }
        }
        use super::{batch_body_bytes, BATCH_MAX_BYTES};
        // 30 kB readings: 100 of them would be 3 MB and answered 413 on every pass
        let big: Vec<String> = (0..40)
            .map(|i| format!(r#"{{"device_id":"n{i}","pad":"{}"}}"#, "x".repeat(30_000)))
            .collect();
        let refs: Vec<&str> = big.iter().map(String::as_str).collect();
        let path = Scratch::new("fwd", "bytes", "spool.jsonl");
        let (mut spool, _) = Spool::open(&path, Limits::default(), 100).unwrap();
        for line in &refs {
            spool.push(line, 100).unwrap();
        }
        let mut sender = Sizes(Vec::new(), Vec::new());
        let out = flush(&mut spool, &mut sender, &mut Runs::default(), 200, BUDGET);
        assert_eq!((out.sent, out.stop), (40, Stop::Empty));
        assert!(
            sender.1.iter().all(|&b| b <= BATCH_MAX_BYTES),
            "{:?}",
            sender.1
        );
        // the budget is used, not wasted on tiny batches
        assert_eq!(sender.0, vec![16, 16, 8]);
    }

    #[test]
    fn the_batch_body_size_matches_what_is_sent() {
        use super::batch_body_bytes;
        let lines = [r#"{"device_id":"a"}"#, r#"{"device_id":"bb"}"#];
        let body = format!("{{\"readings\":[{}]}}", lines.join(","));
        assert_eq!(batch_body_bytes(lines), body.len());
        assert_eq!(
            batch_body_bytes(std::iter::empty()),
            "{\"readings\":[]}".len()
        );
    }

    #[test]
    fn the_readings_behind_a_damaged_header_are_still_forwarded() {
        let (spool, path) = spool_with("badheader", &["a", "b", "c"]);
        drop(spool);
        let text = std::fs::read_to_string(&path).unwrap();
        std::fs::write(&path, text.replacen("#phaemos-spool", "#phaemos-spoon", 1)).unwrap();
        let (mut spool, _) = Spool::open(&path, Limits::default(), 200).unwrap();
        let mut sender = fake(vec![]);
        let out = flush(&mut spool, &mut sender, &mut Runs::default(), 200, BUDGET);
        assert_eq!((out.sent, out.stop), (3, Stop::Empty));
        assert!(sender.seen[0].contains("\"a\"") && sender.seen[2].contains("\"c\""));
    }

    /// a reading of exactly `len` bytes.
    fn reading_of(id: usize, len: usize) -> String {
        let bare = format!(r#"{{"device_id":"n{id:03}","pad":""}}"#);
        let line = format!(
            r#"{{"device_id":"n{id:03}","pad":"{}"}}"#,
            "x".repeat(len - bare.len())
        );
        assert_eq!(line.len(), len);
        line
    }

    #[test]
    fn a_batch_that_lands_exactly_on_the_byte_budget_is_sent_whole_and_no_more() {
        use super::{batch_body_bytes, next_batch, BATCH_MAX_BYTES};
        // 60 readings whose body (wrapper, readings and 59 commas) is exactly the budget, then a
        // small one. A count that left out the commas would take the small one too
        let mut lines: Vec<String> = (0..59).map(|i| reading_of(i, 8_300)).collect();
        let last = BATCH_MAX_BYTES - batch_body_bytes(lines.iter().map(String::as_str)) - 1;
        lines.push(reading_of(59, last));
        assert_eq!(
            batch_body_bytes(lines.iter().map(String::as_str)),
            BATCH_MAX_BYTES
        );
        lines.push(reading_of(60, 40));
        let (mut spool, _dir) = spool_with("exactbudget", &[]);
        for line in &lines {
            spool.push(line, 100).unwrap();
        }
        let batch = next_batch(&spool);
        assert_eq!(batch.len(), 60);
        assert_eq!(
            batch_body_bytes(batch.iter().map(String::as_str)),
            BATCH_MAX_BYTES
        );
    }

    #[test]
    fn a_reading_that_would_take_a_batch_one_byte_over_the_budget_waits_for_the_next() {
        use super::{batch_body_bytes, next_batch, BATCH_MAX_BYTES};
        // the mirror of the test above: the 60th reading is one byte longer, so the body with it would
        // be one byte over. A count that is short by any amount (the wrapper or a comma left out)
        // would take it
        let mut lines: Vec<String> = (0..59).map(|i| reading_of(i, 8_300)).collect();
        // the reading that fills the budget exactly is this less one byte (its comma)
        let last = BATCH_MAX_BYTES - batch_body_bytes(lines.iter().map(String::as_str));
        lines.push(reading_of(59, last));
        assert_eq!(
            batch_body_bytes(lines.iter().map(String::as_str)),
            BATCH_MAX_BYTES + 1
        );
        let (mut spool, _dir) = spool_with("overbudget", &[]);
        for line in &lines {
            spool.push(line, 100).unwrap();
        }
        let batch = next_batch(&spool);
        assert_eq!(batch.len(), 59);
        assert!(batch_body_bytes(batch.iter().map(String::as_str)) <= BATCH_MAX_BYTES);
    }

    fn many(n: usize) -> Vec<String> {
        (0..n).map(|i| format!("n{i}")).collect()
    }

    #[test]
    fn a_delivered_or_rejected_reading_ends_a_run_of_409_answers() {
        // 100 answered 409, one stored, 100 more 409, one refused as bad and 100 more 409: no run is
        // long enough to stop the pass
        let names = many(302);
        let refs: Vec<&str> = names.iter().map(String::as_str).collect();
        let (mut spool, _dir) = spool_with("409broken", &refs);
        let conflicts = || (0..100).map(|_| reply(409, None));
        let mut replies: Vec<_> = conflicts().collect();
        replies.push(reply(201, None));
        replies.extend(conflicts());
        replies.push(reply(422, None));
        replies.extend(conflicts());
        let mut sender = fake(replies);
        let out = flush(&mut spool, &mut sender, &mut Runs::default(), 200, BUDGET);
        assert_eq!(
            (out.stale, out.sent, out.rejected, out.stop),
            (300, 1, 1, Stop::Empty)
        );
    }

    /// answers every reading of a batch with `status` and then takes longer than the pass budgets used
    /// below, as the real sender's wait after a batch does: each pass has time for one batch.
    struct Paced {
        status: u16,
        batches: usize,
    }

    impl Sender for Paced {
        fn send(&mut self, _body: &str) -> Result<Reply, String> {
            reply(self.status, None)
        }

        fn send_batch(&mut self, bodies: &[String]) -> Result<Option<BatchReply>, String> {
            self.batches += 1;
            std::thread::sleep(Duration::from_millis(30));
            Ok(Some(BatchReply {
                status: 200,
                retry_after: None,
                items: Some(vec![ItemResult::new(self.status); bodies.len()]),
            }))
        }
    }

    const SHORT: Duration = Duration::from_millis(20);

    #[test]
    fn a_run_of_409_answers_is_counted_across_passes_that_each_judge_one_batch() {
        // a counter that is behind: every reading is answered 409. One batch of 100 a pass, so only a
        // run carried from pass to pass reaches the limit and keeps the rest of the spool
        let names = many(250);
        let refs: Vec<&str> = names.iter().map(String::as_str).collect();
        let (mut spool, _dir) = spool_with("409passes", &refs);
        let mut sender = Paced {
            status: 409,
            batches: 0,
        };
        let mut runs = Runs::default();
        let first = flush(&mut spool, &mut sender, &mut runs, 200, SHORT);
        assert_eq!((first.stale, first.stop), (100, Stop::Yield));
        let second = flush(&mut spool, &mut sender, &mut runs, 200, SHORT);
        assert_eq!(
            (second.stale, second.stop),
            (50, Stop::CounterRefused),
            "the run was not carried from the first pass"
        );
        assert_eq!((spool.len(), sender.batches), (100, 2));
    }

    #[test]
    fn a_429_between_answers_of_409_leaves_the_run_as_it_was() {
        // one at a time the API takes 60 posts a minute and then answers 429. A 429 says nothing about
        // the counter, so the run goes on after the wait and still reaches the limit
        let names = many(200);
        let refs: Vec<&str> = names.iter().map(String::as_str).collect();
        let (mut spool, _dir) = spool_with("409limited", &refs);
        let minute = || {
            let mut replies: Vec<_> = (0..60).map(|_| reply(409, None)).collect();
            replies.push(reply(429, Some("60")));
            fake(replies)
        };
        let mut runs = Runs::default();
        for _ in 0..2 {
            let out = flush(&mut spool, &mut minute(), &mut runs, 200, BUDGET);
            assert_eq!(out.stale, 60);
            assert!(matches!(out.stop, Stop::Retry(_)), "{:?}", out.stop);
        }
        let out = flush(&mut spool, &mut minute(), &mut runs, 200, BUDGET);
        assert_eq!(
            (out.stale, out.stop),
            (30, Stop::CounterRefused),
            "a 429 ended the run of 409 answers"
        );
        assert_eq!(spool.len(), 50);
    }

    #[test]
    fn a_resend_after_a_damaged_header_is_never_taken_for_a_counter_that_is_behind() {
        // 200 readings behind a damaged header may all have been sent before: their 409 answers do not
        // count. The 160 taken in after the start are new, so a run of 409 among them still stops
        let names = many(200);
        let refs: Vec<&str> = names.iter().map(String::as_str).collect();
        let (spool, path) = spool_with("resend409", &refs);
        drop(spool);
        let text = std::fs::read_to_string(&path).unwrap();
        std::fs::write(&path, text.replacen("#phaemos-spool", "#phaemos-spoon", 1)).unwrap();
        let (mut spool, _) = Spool::open(&path, Limits::default(), 200).unwrap();
        for i in 0..160 {
            spool
                .push(&format!(r#"{{"device_id":"new{i}"}}"#), 200)
                .unwrap();
        }
        let mut sender = fake((0..360).map(|_| reply(409, None)).collect());
        let out = flush(&mut spool, &mut sender, &mut Runs::default(), 200, BUDGET);
        assert_eq!(
            (out.stale, out.stop),
            (200 + 150, Stop::CounterRefused),
            "a resend was taken for a counter that is behind"
        );
        assert_eq!(spool.len(), 10);
    }

    #[test]
    fn a_pass_that_turns_to_single_posts_sends_one_even_when_the_batch_used_up_its_time() {
        // the wait after a batch of 100 is longer than a pass. When the batch is not judged, its front
        // reading still goes alone in the same pass, so a batch the server never answers in a usable
        // way cannot end every pass with nothing sent and no backoff
        struct NotJudged {
            items: Option<Vec<ItemResult>>,
            single: Result<u16, String>,
            singles: usize,
        }
        impl Sender for NotJudged {
            fn send(&mut self, _body: &str) -> Result<Reply, String> {
                self.singles += 1;
                let status = self.single.clone()?;
                reply(status, None)
            }
            fn send_batch(&mut self, _bodies: &[String]) -> Result<Option<BatchReply>, String> {
                std::thread::sleep(Duration::from_millis(30));
                Ok(Some(BatchReply {
                    status: 200,
                    retry_after: None,
                    items: self.items.clone(),
                }))
            }
        }
        let names = many(100);
        let refs: Vec<&str> = names.iter().map(String::as_str).collect();
        // a 5xx for the front reading inside a batch answer: it is sent alone and stored
        let mut odd = vec![ItemResult::new(201); 100];
        odd[0] = ItemResult::new(500);
        let (mut spool, _dir) = spool_with("owe-odd", &refs);
        let mut sender = NotJudged {
            items: Some(odd),
            single: Ok(201),
            singles: 0,
        };
        let out = flush(&mut spool, &mut sender, &mut Runs::default(), 200, SHORT);
        assert_eq!(
            (out.sent, out.stop, sender.singles, spool.len()),
            (1, Stop::Yield, 1, 99)
        );
        // a page in place of the batch answer and the same page for the single post: the pass ends in a
        // retry (so the caller backs off) and keeps every reading
        let (mut spool, _dir) = spool_with("owe-page", &refs);
        let mut sender = NotJudged {
            items: None,
            single: Err("not the API's answer".to_string()),
            singles: 0,
        };
        let out = flush(&mut spool, &mut sender, &mut Runs::default(), 200, SHORT);
        assert_eq!(
            (out.sent, out.stop, sender.singles, spool.len()),
            (0, Stop::Retry(None), 1, 100)
        );
    }
}
