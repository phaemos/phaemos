//! end-to-end tests of the built gateway: the real binary is started with readings on its standard
//! input and talks to a small API written here on 127.0.0.1. The server judges each reading by its
//! `(boot, seq)` pair as the API does (newer is stored, the same pair is a duplicate, older is 409) and
//! can be told to fail in each way a network or a proxy does.
//!
//! these run over plain HTTP with `--allow-insecure-http`, the bench-testing allowance that already
//! exists. The TLS tests at the end check that `https://` is never answered in plain text and that a
//! certificate from an issuer outside the built-in root list is refused for that reason (the log names
//! `UnknownIssuer`) before the key is sent. A certificate the gateway would accept cannot be made here
//! without a switch that adds trust, so a successful TLS exchange is not covered.

use std::collections::VecDeque;
use std::io::{Read, Write};
use std::net::{Shutdown, TcpListener, TcpStream};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, ExitStatus, Stdio};
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::{Duration, Instant};

use serde_json::{json, Value};

const KEY: &str = "fake-device-key-for-tests";
const GATEWAY: &str = env!("CARGO_BIN_EXE_phaemos-edge");

/// one way the server misbehaves, used for the next request it applies to.
#[derive(Clone, Copy, Debug)]
enum Fault {
    /// answer as usual after this long.
    Slow(Duration),
    /// store as usual, then send a reply whose body stops short and close.
    CutBody,
    /// close the connection without reading or answering (unread data makes it a reset).
    Reset,
    /// answer with this status and store nothing.
    Status(u16),
    /// as `Status`, but only for a batch post. A single post is answered as usual.
    BatchStatus(u16),
    /// answer 200 with a page from something that is not the API and store nothing.
    Html,
    /// store the first n readings of the post, then close without answering.
    StoreThenReset(usize),
    /// as `Slow`, but only for a batch post.
    BatchSlow(Duration),
    /// as `StoreThenReset`, but only for a batch post: the server fails part way through a batch.
    BatchStoreThenReset(usize),
    /// as `Html`, but only for a batch post: a proxy that breaks the batch route alone.
    BatchHtml,
}

impl Fault {
    fn batch_only(self) -> bool {
        matches!(
            self,
            Fault::BatchStatus(_)
                | Fault::BatchSlow(_)
                | Fault::BatchStoreThenReset(_)
                | Fault::BatchHtml
        )
    }
}

#[derive(Default)]
struct Api {
    faults: VecDeque<Fault>,
    /// the readings stored, in the order they were stored.
    stored: Vec<Value>,
    last: Option<(u64, u64)>,
    requests: usize,
    /// requests that came without the key.
    keyless: usize,
    /// batch posts refused for a body over the API's 600,000 bytes.
    too_large: usize,
    /// readings sent again after the API had stored them (answered 200 duplicate or 409).
    repeats: usize,
    /// each batch met by `BatchStoreThenReset`: (readings in the batch, readings stored before the failure).
    partial: Vec<(usize, usize)>,
    /// when each request was read in full and whether it was a batch post.
    arrivals: Vec<(Instant, bool)>,
}

impl Api {
    /// judges one reading as the API does and returns its status.
    fn judge(&mut self, reading: &Value) -> u16 {
        let pair = (
            reading["boot"].as_u64().unwrap_or(0),
            reading["seq"].as_u64().unwrap_or(0),
        );
        match self.last {
            Some(last) if pair == last => {
                self.repeats += 1;
                200
            }
            Some(last) if pair < last => {
                self.repeats += 1;
                409
            }
            _ => {
                self.last = Some(pair);
                self.stored.push(reading.clone());
                201
            }
        }
    }

    fn answer_single(&mut self, reading: &Value) -> (u16, String) {
        match self.judge(reading) {
            // the API answers with the stored row, whose id and device_id are UUIDs
            201 => (
                201,
                json!({"id": format!("row-{}", self.stored.len()), "device_id": "device-uuid"})
                    .to_string(),
            ),
            200 => (
                200,
                json!({"status": "duplicate", "stored": false}).to_string(),
            ),
            status => (status, json!({"code": "replay_stale"}).to_string()),
        }
    }

    fn answer_batch(&mut self, readings: &[Value]) -> (u16, String) {
        let results: Vec<Value> = readings
            .iter()
            .enumerate()
            .map(|(index, r)| json!({"index": index, "status": self.judge(r)}))
            .collect();
        (
            200,
            json!({"results": results, "stored": 0, "duplicate": 0, "refused": 0}).to_string(),
        )
    }
}

struct Request {
    bytes: usize,
    batch: bool,
    readings: Vec<Value>,
    keyed: bool,
}

/// reads one HTTP/1.1 request: the head, then a body of Content-Length bytes.
fn read_request(stream: &mut TcpStream) -> Option<Request> {
    let mut data = Vec::new();
    let mut chunk = [0u8; 8192];
    loop {
        if let Some(split) = data.windows(4).position(|w| w == b"\r\n\r\n") {
            let head = String::from_utf8_lossy(&data[..split]).to_ascii_lowercase();
            let length: usize = head
                .lines()
                .find_map(|l| l.strip_prefix("content-length:"))
                .and_then(|v| v.trim().parse().ok())
                .unwrap_or(0);
            if data.len() >= split + 4 + length {
                let body: Value =
                    serde_json::from_slice(&data[split + 4..split + 4 + length]).ok()?;
                let batch = head.starts_with("post /api/v1/telemetry/batch ");
                let readings = if batch {
                    body["readings"].as_array()?.clone()
                } else {
                    vec![body]
                };
                let keyed = head.contains(&format!("x-api-key: {KEY}"));
                return Some(Request {
                    bytes: length,
                    batch,
                    readings,
                    keyed,
                });
            }
        }
        let n = stream.read(&mut chunk).ok()?;
        if n == 0 {
            return None;
        }
        data.extend_from_slice(&chunk[..n]);
    }
}

fn reply(stream: &mut TcpStream, status: u16, content_type: &str, body: &str) {
    let text = format!(
        "HTTP/1.1 {status} X\r\nContent-Type: {content_type}\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
        body.len()
    );
    let _ = stream.write_all(text.as_bytes());
}

fn serve_one(api: &Arc<Mutex<Api>>, mut stream: TcpStream) {
    let _ = stream.set_read_timeout(Some(Duration::from_secs(20)));
    let first = api.lock().unwrap().faults.front().copied();
    if let Some(Fault::Reset) = first {
        api.lock().unwrap().faults.pop_front();
        // closed with the request unread: the client sees a reset or a closed connection
        drop(stream);
        return;
    }
    let Some(request) = read_request(&mut stream) else {
        return;
    };
    let fault = {
        let mut api = api.lock().unwrap();
        api.requests += 1;
        api.arrivals.push((Instant::now(), request.batch));
        if !request.keyed {
            api.keyless += 1;
        }
        match api.faults.front().copied() {
            Some(fault) if fault.batch_only() && !request.batch => None,
            _ => api.faults.pop_front(),
        }
    };
    if let Some(Fault::Slow(wait) | Fault::BatchSlow(wait)) = fault {
        thread::sleep(wait);
    }
    let mut api = api.lock().unwrap();
    // the API's own limit on a batch body
    if request.batch && request.bytes > 600_000 {
        api.too_large += 1;
        reply(
            &mut stream,
            413,
            "application/json",
            r#"{"code":"body_too_large"}"#,
        );
        return;
    }
    match fault {
        Some(Fault::Status(status) | Fault::BatchStatus(status)) => {
            reply(&mut stream, status, "application/json", r#"{"code":"x"}"#);
        }
        Some(Fault::Html | Fault::BatchHtml) => {
            reply(&mut stream, 200, "text/html", "<html>sign in</html>");
        }
        Some(Fault::StoreThenReset(n) | Fault::BatchStoreThenReset(n)) => {
            for reading in request.readings.iter().take(n) {
                api.judge(reading);
            }
            if request.batch && matches!(fault, Some(Fault::BatchStoreThenReset(_))) {
                api.partial.push((request.readings.len(), n));
            }
            let _ = stream.shutdown(Shutdown::Both);
        }
        _ => {
            let (status, body) = if request.batch {
                api.answer_batch(&request.readings)
            } else {
                api.answer_single(&request.readings[0])
            };
            if let Some(Fault::CutBody) = fault {
                let text = format!(
                    "HTTP/1.1 {status} X\r\nContent-Type: application/json\r\nContent-Length: {}\r\n\r\n{}",
                    body.len(),
                    &body[..body.len() / 2]
                );
                let _ = stream.write_all(text.as_bytes());
                let _ = stream.shutdown(Shutdown::Both);
            } else {
                reply(&mut stream, status, "application/json", &body);
            }
        }
    }
}

/// starts the API on a free port. Each connection is served on its own thread.
fn start_api(faults: &[Fault]) -> (String, Arc<Mutex<Api>>) {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let url = format!("http://{}", listener.local_addr().unwrap());
    let api = Arc::new(Mutex::new(Api {
        faults: faults.iter().copied().collect(),
        ..Api::default()
    }));
    let shared = Arc::clone(&api);
    thread::spawn(move || {
        for stream in listener.incoming().flatten() {
            let api = Arc::clone(&shared);
            thread::spawn(move || serve_one(&api, stream));
        }
    });
    (url, api)
}

/// a test's own folder, removed when the test ends (on a panic too, as the stack unwinds).
struct Scratch(PathBuf);

impl Scratch {
    fn new(name: &str) -> Self {
        let dir =
            std::env::temp_dir().join(format!("phaemos-edge-e2e-{name}-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        Self(dir)
    }

    fn spool(&self) -> PathBuf {
        self.0.join("spool.jsonl")
    }
}

impl Drop for Scratch {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.0);
    }
}

fn readings(from: usize, to: usize) -> String {
    let mut text = String::new();
    for n in from..to {
        text.push_str(&json!({"device_id": "node-1", "n": n}).to_string());
        text.push('\n');
    }
    text
}

fn start(url: &str, spool: &Path) -> Child {
    Command::new(GATEWAY)
        .args(["--url", url, "--allow-insecure-http", "--spool"])
        .arg(spool)
        .env_clear()
        .env("PHAEMOS_DEVICE_KEY", KEY)
        .env("HOME", spool.parent().unwrap())
        .stdin(Stdio::piped())
        .stdout(Stdio::null())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap()
}

/// waits for the gateway to end, killing it if it takes longer than `limit`. Returns how it ended and
/// what it wrote on standard error.
fn finish(mut child: Child, limit: Duration) -> (ExitStatus, String) {
    let mut stderr = child.stderr.take().unwrap();
    let log = thread::spawn(move || {
        let mut text = String::new();
        let _ = stderr.read_to_string(&mut text);
        text
    });
    let began = Instant::now();
    let status = loop {
        if let Some(status) = child.try_wait().unwrap() {
            break status;
        }
        if began.elapsed() > limit {
            let _ = child.kill();
            let _ = child.wait();
            panic!(
                "the gateway did not end within {limit:?}: {}",
                log.join().unwrap()
            );
        }
        thread::sleep(Duration::from_millis(50));
    };
    (status, log.join().unwrap())
}

/// runs the gateway with `input` on standard input until it ends.
fn run(url: &str, spool: &Path, input: &str) -> (ExitStatus, String) {
    run_within(url, spool, input, Duration::from_secs(90))
}

/// as `run`, but the gateway must end within `limit`.
fn run_within(url: &str, spool: &Path, input: &str, limit: Duration) -> (ExitStatus, String) {
    let mut child = start(url, spool);
    let mut stdin = child.stdin.take().unwrap();
    stdin.write_all(input.as_bytes()).unwrap();
    drop(stdin);
    finish(child, limit)
}

/// an address where nothing listens, so every post fails at once.
fn nowhere() -> String {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    format!("http://{}", listener.local_addr().unwrap())
}

/// spools `input` with nothing answering, so the next start finds every reading waiting and sends
/// full batches.
fn spool_first(spool: &Path, input: &str) {
    let (status, log) = run(&nowhere(), spool, input);
    assert_eq!(status.code(), Some(8), "{log}");
}

/// the readings the API stored, by their `n`.
fn stored(api: &Arc<Mutex<Api>>) -> Vec<u64> {
    api.lock()
        .unwrap()
        .stored
        .iter()
        .map(|r| r["n"].as_u64().unwrap())
        .collect()
}

fn wait_for(what: &str, mut done: impl FnMut() -> bool) {
    let began = Instant::now();
    while !done() {
        assert!(
            began.elapsed() < Duration::from_secs(60),
            "timed out waiting for {what}"
        );
        thread::sleep(Duration::from_millis(50));
    }
}

/// restarts the gateway with no new input until it leaves nothing in the spool.
fn drain(url: &str, spool: &Path) -> Vec<String> {
    let mut logs = Vec::new();
    for _ in 0..20 {
        let (status, log) = run(url, spool, "");
        logs.push(log);
        if status.success() {
            return logs;
        }
        assert_eq!(status.code(), Some(8), "{logs:#?}");
    }
    panic!("the spool never drained: {logs:#?}");
}

#[test]
fn every_reading_arrives_once_and_in_order_through_each_kind_of_failure_and_restarts() {
    let faults = [
        // the very first post, a batch the server has stored nothing of
        Fault::Reset,
        Fault::Slow(Duration::from_millis(1500)),
        Fault::BatchStoreThenReset(2),
        Fault::Reset,
        Fault::CutBody,
        Fault::Html,
        Fault::BatchStatus(413),
        // straight after a fault that sends the rest of the pass one reading at a time: it must wait
        // for the next real batch
        Fault::BatchStoreThenReset(1),
        Fault::StoreThenReset(3),
        Fault::Status(503),
        Fault::CutBody,
        Fault::StoreThenReset(1),
        Fault::Html,
    ];
    let (url, api) = start_api(&faults);
    let scratch = Scratch::new("faults");
    let spool = scratch.spool();
    // a few readings at a time: a run that meets a failure ends with readings left (exit 8) and the
    // next one starts with them still spooled and more behind them
    let mut logs = Vec::new();
    for chunk in 0..12 {
        let (status, log) = run(&url, &spool, &readings(chunk * 4, chunk * 4 + 4));
        assert!(matches!(status.code(), Some(0 | 8)), "{log}");
        logs.push(log);
    }
    logs.extend(drain(&url, &spool));
    assert_eq!(stored(&api), (0..48).collect::<Vec<u64>>(), "{logs:#?}");
    let api = api.lock().unwrap();
    assert!(
        api.faults.is_empty(),
        "every fault was met: {:?}",
        api.faults
    );
    assert_eq!(api.keyless, 0);
    // the server failed part way through real batches, not posts of one reading
    assert_eq!(api.partial.len(), 2, "{:?}", api.partial);
    for &(sent, kept) in &api.partial {
        assert!(sent > kept && kept > 0, "{:?}", api.partial);
    }
    // nothing was set aside as bad or damaged along the way
    assert!(!Path::new(&format!("{}.rejected", spool.display())).exists());
    assert!(!Path::new(&format!("{}.damaged", spool.display())).exists());
}

#[test]
fn server_errors_are_waited_out_and_the_gateway_recovers_without_a_restart() {
    let (url, api) = start_api(&[Fault::Status(503), Fault::Status(502)]);
    let scratch = Scratch::new("recover");
    let spool = scratch.spool();
    let mut child = start(&url, &spool);
    let mut stdin = child.stdin.take().unwrap();
    stdin.write_all(readings(0, 10).as_bytes()).unwrap();
    stdin.flush().unwrap();
    // input stays open, as it does from a serial bridge: the gateway backs off and tries again
    wait_for("all ten readings", || stored(&api).len() == 10);
    stdin.write_all(readings(10, 12).as_bytes()).unwrap();
    drop(stdin);
    let (status, log) = finish(child, Duration::from_secs(60));
    assert!(status.success(), "{log}");
    assert_eq!(stored(&api), (0..12).collect::<Vec<u64>>());
    assert!(
        log.contains("try later (status 503)") || log.contains("forward failed"),
        "{log}"
    );
    assert!(log.contains("forwarded 12"), "{log}");
    // nothing the API stored was lost with its answer, so nothing is sent twice
    assert_eq!(api.lock().unwrap().repeats, 0);
}

#[test]
fn a_clean_restart_sends_nothing_twice() {
    let (url, api) = start_api(&[]);
    let scratch = Scratch::new("restart");
    let spool = scratch.spool();
    for (from, to) in [(0, 10), (10, 20), (20, 20), (20, 75)] {
        let (status, log) = run(&url, &spool, &readings(from, to));
        assert!(status.success(), "{log}");
    }
    assert_eq!(stored(&api), (0..75).collect::<Vec<u64>>());
    assert_eq!(
        api.lock().unwrap().repeats,
        0,
        "a delivered reading was sent again"
    );
}

#[test]
fn a_gateway_killed_in_the_middle_of_a_batch_loses_nothing_and_repeats_no_more_than_the_design_allows(
) {
    use phaemos_edge::forward::MAX_REPEATS_AFTER_A_CRASH;
    // the first batch is answered at once, the second slowly, so the gateway is killed with it in
    // flight. The server stores it after the kill: its answer is lost with the gateway
    let faults = [
        Fault::BatchSlow(Duration::ZERO),
        Fault::BatchSlow(Duration::from_millis(2000)),
    ];
    let (url, api) = start_api(&faults);
    let scratch = Scratch::new("killed");
    let spool = scratch.spool();
    let mut child = start(&url, &spool);
    let mut stdin = child.stdin.take().unwrap();
    stdin.write_all(readings(0, 250).as_bytes()).unwrap();
    // every reading is spooled (synced to disk) before the kill
    wait_for("the readings to be spooled", || {
        std::fs::read_to_string(&spool).map_or(0, |t| t.matches("\"n\":").count()) >= 250
    });
    wait_for("the second batch", || api.lock().unwrap().requests >= 2);
    child.kill().unwrap();
    let _ = child.wait();
    drop(stdin);
    let at_kill = stored(&api).len();
    assert_eq!(
        at_kill, 100,
        "the kill should come with the second batch in flight"
    );
    wait_for("the batch in flight to be stored", || {
        stored(&api).len() >= 200
    });
    let logs = drain(&url, &spool);
    assert_eq!(stored(&api), (0..250).collect::<Vec<u64>>(), "{logs:#?}");
    let repeats = api.lock().unwrap().repeats;
    assert!(
        repeats >= 1,
        "the batch whose answer was lost is sent again"
    );
    assert!(
        repeats <= MAX_REPEATS_AFTER_A_CRASH,
        "{repeats} readings sent again, more than {MAX_REPEATS_AFTER_A_CRASH}"
    );
    assert!(
        !logs
            .iter()
            .any(|l| l.contains("409 ") && l.contains("counter")),
        "{logs:#?}"
    );
}

#[test]
fn a_crash_that_leaves_more_than_100_readings_to_send_again_is_not_taken_for_a_counter_that_is_behind(
) {
    use phaemos_edge::forward::MAX_REPEATS_AFTER_A_CRASH;
    let scratch = Scratch::new("long-resend");
    let spool = scratch.spool();
    // spooled first while nothing answers, so the next start finds them all waiting. Ten big readings
    // fill one batch on their own and the eleventh starts the next batch of 100
    let pad = "x".repeat(48_000);
    let mut input = String::new();
    for n in 0..150 {
        let reading = if n <= 10 {
            json!({"device_id": "node-1", "n": n, "pad": pad})
        } else {
            json!({"device_id": "node-1", "n": n})
        };
        input.push_str(&reading.to_string());
        input.push('\n');
    }
    let (status, log) = run(&nowhere(), &spool, &input);
    assert_eq!(status.code(), Some(8), "{log}");
    assert!(log.contains("left in the spool 150"), "{log}");
    // the batch of ten is answered at once and the pass goes straight on to the batch of 100, which is
    // answered too late: the gateway is killed with it in flight and before the ten are saved as
    // forwarded. The server stores the batch after the kill
    let faults = [
        Fault::BatchSlow(Duration::ZERO),
        Fault::BatchSlow(Duration::from_millis(3000)),
    ];
    let (url, api) = start_api(&faults);
    let mut child = start(&url, &spool);
    wait_for("the second batch", || api.lock().unwrap().requests >= 2);
    child.kill().unwrap();
    let _ = child.wait();
    assert_eq!(
        stored(&api).len(),
        10,
        "the kill should come with the second batch in flight"
    );
    wait_for("the batch in flight to be stored", || {
        stored(&api).len() >= 110
    });
    // one restart sends all 110 again: the API answers 109 of them 409 and the newest as a duplicate.
    // That is a long run of 409 but not a counter that is behind, so forwarding carries on
    let (status, log) = run(&url, &spool, "");
    assert!(status.success(), "{log}");
    assert!(!log.contains("counter"), "{log}");
    assert_eq!(stored(&api), (0..150).collect::<Vec<u64>>(), "{log}");
    let repeats = api.lock().unwrap().repeats;
    assert_eq!(repeats, 110, "{log}");
    assert!(repeats <= MAX_REPEATS_AFTER_A_CRASH);
}

#[test]
fn a_proxy_that_answers_200_with_a_page_to_everything_never_empties_the_spool() {
    let (url, api) = start_api(&[Fault::Html; 40]);
    let scratch = Scratch::new("portal");
    let spool = scratch.spool();
    let (status, log) = run(&url, &spool, &readings(0, 5));
    assert_eq!(status.code(), Some(8), "{log}");
    assert!(log.contains("left in the spool 5"), "{log}");
    assert_eq!(stored(&api), Vec::<u64>::new());
    // once the real API answers again every reading still arrives
    api.lock().unwrap().faults.clear();
    drain(&url, &spool);
    assert_eq!(stored(&api), (0..5).collect::<Vec<u64>>());
    assert_eq!(api.lock().unwrap().repeats, 0);
}

#[test]
fn a_proxy_that_answers_a_full_batch_with_a_page_ends_the_run_and_keeps_every_reading() {
    let scratch = Scratch::new("portal-batch");
    let spool = scratch.spool();
    // a full batch is waiting. The wait after a batch of 100 (5 s) is longer than a pass, so a page in
    // place of the answer must not be followed by it: the single post that meets the same page comes
    // straight after, ends the pass in the usual backoff and the run ends
    spool_first(&spool, &readings(0, 100));
    let (url, api) = start_api(&[Fault::Html; 40]);
    let (status, log) = run_within(&url, &spool, "", Duration::from_secs(30));
    assert_eq!(status.code(), Some(8), "{log}");
    assert!(log.contains("left in the spool 100"), "{log}");
    assert_eq!(stored(&api), Vec::<u64>::new());
    let arrivals = api.lock().unwrap().arrivals.clone();
    let (page, _) = arrivals
        .iter()
        .find(|(_, batch)| *batch)
        .expect("a batch post");
    let (single, _) = arrivals
        .iter()
        .find(|(at, batch)| !*batch && at > page)
        .expect("a single post after the page");
    assert!(
        single.duration_since(*page) < Duration::from_secs(3),
        "the single post came {:?} after the page: the wait for the batch allowance was kept",
        single.duration_since(*page)
    );
    api.lock().unwrap().faults.clear();
    drain(&url, &spool);
    assert_eq!(stored(&api), (0..100).collect::<Vec<u64>>());
    assert_eq!(api.lock().unwrap().repeats, 0);
}

#[test]
fn a_proxy_that_breaks_only_the_batch_route_still_delivers_every_reading_one_at_a_time() {
    let scratch = Scratch::new("batch-page");
    let spool = scratch.spool();
    spool_first(&spool, &readings(0, 100));
    // every batch post meets a page and every single post reaches the API: the readings go one at a
    // time in the same pass as the page
    let (url, api) = start_api(&[Fault::BatchHtml; 50]);
    let (status, log) = run_within(&url, &spool, "", Duration::from_secs(30));
    assert!(status.success(), "{log}");
    assert!(
        log.contains("could not be read as the API's answer"),
        "{log}"
    );
    assert_eq!(stored(&api), (0..100).collect::<Vec<u64>>());
    assert_eq!(api.lock().unwrap().repeats, 0);
}

#[test]
fn a_counter_that_is_behind_stops_forwarding_after_150_answers_of_409_and_keeps_the_rest() {
    let scratch = Scratch::new("behind");
    let spool = scratch.spool();
    spool_first(&spool, &readings(0, 200));
    // the API's last pair is ahead of anything this gateway sends (a wiped state folder and a clock
    // set back), so every reading is answered 409. A pass has time for one batch of 100, so the run of
    // 409 answers only reaches the limit when it is counted across passes
    let (url, api) = start_api(&[]);
    api.lock().unwrap().last = Some((u64::MAX, 0));
    let (status, log) = run_within(&url, &spool, "", Duration::from_secs(60));
    assert_eq!(status.code(), Some(6), "{log}");
    assert!(log.contains("answered 409 150 times in a row"), "{log}");
    assert!(log.contains("already known to the API 150"), "{log}");
    assert!(log.contains("left in the spool 50"), "{log}");
    assert_eq!(stored(&api), Vec::<u64>::new());
}

#[test]
fn an_input_that_cannot_be_read_ends_the_gateway_with_exit_code_1() {
    // a folder as standard input: the first read fails (EISDIR on Linux and macOS) and that is never
    // taken for the end of the input
    let (url, api) = start_api(&[]);
    let scratch = Scratch::new("bad-input");
    let spool = scratch.spool();
    let folder = scratch.0.join("input");
    std::fs::create_dir_all(&folder).unwrap();
    let child = Command::new(GATEWAY)
        .args(["--url", &url, "--allow-insecure-http", "--spool"])
        .arg(&spool)
        .env_clear()
        .env("PHAEMOS_DEVICE_KEY", KEY)
        .stdin(Stdio::from(std::fs::File::open(&folder).unwrap()))
        .stdout(Stdio::null())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    let (status, log) = finish(child, Duration::from_secs(30));
    assert_eq!(status.code(), Some(1), "{log}");
    assert!(log.contains("reading standard input failed"), "{log}");
    assert!(log.contains("left in the spool 0"), "{log}");
    assert_eq!(api.lock().unwrap().requests, 0);
}

#[test]
fn a_reading_too_big_for_one_batch_body_goes_in_smaller_batches_without_a_413() {
    // the API refuses a batch body over 600,000 bytes. 40 readings of 30 kB would be 1.2 MB in one post
    let (url, api) = start_api(&[]);
    let scratch = Scratch::new("big");
    let spool = scratch.spool();
    let pad = "x".repeat(30_000);
    let mut input = String::new();
    for n in 0..40 {
        input.push_str(&json!({"device_id": "node-1", "n": n, "pad": pad}).to_string());
        input.push('\n');
    }
    let (status, log) = run(&url, &spool, &input);
    assert!(status.success(), "{log}");
    assert_eq!(stored(&api), (0..40).collect::<Vec<u64>>());
    assert_eq!(api.lock().unwrap().too_large, 0, "{log}");
    assert_eq!(api.lock().unwrap().repeats, 0);
}

/// a server that speaks no TLS: it records every byte it is sent and answers nothing.
#[test]
fn https_to_a_server_that_does_not_speak_tls_never_sends_the_key_in_plain_text() {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let url = format!("https://{}", listener.local_addr().unwrap());
    let seen = Arc::new(Mutex::new(Vec::new()));
    let sink = Arc::clone(&seen);
    thread::spawn(move || {
        for mut stream in listener.incoming().flatten() {
            let sink = Arc::clone(&sink);
            thread::spawn(move || {
                let _ = stream.set_read_timeout(Some(Duration::from_secs(1)));
                let mut chunk = [0u8; 4096];
                while let Ok(n) = stream.read(&mut chunk) {
                    if n == 0 {
                        break;
                    }
                    sink.lock().unwrap().extend_from_slice(&chunk[..n]);
                }
            });
        }
    });
    let scratch = Scratch::new("notls");
    let spool = scratch.spool();
    let child = Command::new(GATEWAY)
        .args(["--url", &url, "--spool"])
        .arg(&spool)
        .env_clear()
        .env("PHAEMOS_DEVICE_KEY", KEY)
        .stdin(Stdio::piped())
        .stdout(Stdio::null())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    let mut child = child;
    child
        .stdin
        .take()
        .unwrap()
        .write_all(readings(0, 2).as_bytes())
        .unwrap();
    let (status, log) = finish(child, Duration::from_secs(60));
    assert_eq!(status.code(), Some(8), "{log}");
    assert!(log.contains("left in the spool 2"), "{log}");
    let seen = seen.lock().unwrap();
    assert!(!seen.is_empty(), "the gateway never connected");
    assert!(
        !seen.windows(KEY.len()).any(|w| w == KEY.as_bytes()),
        "the key was sent in plain text"
    );
    assert!(
        !seen.windows(9).any(|w| w == b"device_id"),
        "a reading was sent in plain text"
    );
}

/// the settings for the test certificate: a server certificate for 127.0.0.1 that is not a
/// certificate authority, as a real server's is. They come from this file and not from the local
/// openssl's defaults, which usually mark a self-signed certificate as an authority: the gateway then
/// refuses it for that (`CaUsedAsEndEntity`) before it ever looks at the issuer.
const LEAF_CONFIG: &str = "[req]
prompt = no
distinguished_name = name
x509_extensions = leaf

[name]
CN = 127.0.0.1

[leaf]
basicConstraints = critical, CA:FALSE
keyUsage = critical, digitalSignature, keyEncipherment
extendedKeyUsage = serverAuth
subjectAltName = IP:127.0.0.1
";

/// makes a self-signed certificate for 127.0.0.1 with the openssl command line tool, so the only thing
/// wrong with it is its issuer. An RSA key is used because every version writes it in a form rustls
/// reads (the `openssl` shipped with macOS writes an EC key that it does not).
fn self_signed(dir: &Path) -> (PathBuf, PathBuf) {
    std::fs::create_dir_all(dir).unwrap();
    let (cert, key, config) = (
        dir.join("cert.pem"),
        dir.join("key.pem"),
        dir.join("leaf.cnf"),
    );
    std::fs::write(&config, LEAF_CONFIG).unwrap();
    let output = Command::new("openssl")
        .args([
            "req", "-x509", "-newkey", "rsa:2048", "-sha256", "-nodes", "-days", "1",
        ])
        .arg("-config")
        .arg(&config)
        .arg("-keyout")
        .arg(&key)
        .arg("-out")
        .arg(&cert)
        .output()
        .expect("the openssl command line tool is needed to make a test certificate");
    assert!(
        output.status.success(),
        "openssl could not make a test certificate: {}",
        String::from_utf8_lossy(&output.stderr)
    );
    (cert, key)
}

#[test]
fn a_certificate_from_an_untrusted_issuer_is_refused_before_the_key_is_sent() {
    use rustls::pki_types::pem::PemObject;
    use rustls::pki_types::{CertificateDer, PrivateKeyDer};

    let scratch = Scratch::new("untrusted");
    let spool = scratch.spool();
    let (cert, key) = self_signed(&scratch.0.join("tls"));
    let certs: Vec<CertificateDer<'static>> = CertificateDer::pem_file_iter(&cert)
        .unwrap()
        .collect::<Result<_, _>>()
        .unwrap();
    let key =
        PrivateKeyDer::from_pem_file(&key).expect("rustls could not read the key openssl wrote");
    let config = Arc::new(
        rustls::ServerConfig::builder_with_provider(Arc::new(
            rustls::crypto::aws_lc_rs::default_provider(),
        ))
        .with_safe_default_protocol_versions()
        .unwrap()
        .with_no_client_auth()
        .with_single_cert(certs, key)
        .unwrap(),
    );
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let url = format!("https://{}", listener.local_addr().unwrap());
    // what the server got from each connection: the TLS error or the plain text it read
    let outcomes = Arc::new(Mutex::new(Vec::<Result<Vec<u8>, String>>::new()));
    let record = Arc::clone(&outcomes);
    thread::spawn(move || {
        for stream in listener.incoming().flatten() {
            let _ = stream.set_read_timeout(Some(Duration::from_secs(5)));
            let connection = rustls::ServerConnection::new(Arc::clone(&config)).unwrap();
            let mut tls = rustls::StreamOwned::new(connection, stream);
            let mut chunk = [0u8; 4096];
            let outcome = match tls.read(&mut chunk) {
                Ok(n) => Ok(chunk[..n].to_vec()),
                Err(error) => Err(error.to_string()),
            };
            record.lock().unwrap().push(outcome);
        }
    });
    let mut child = Command::new(GATEWAY)
        .args(["--url", &url, "--spool"])
        .arg(&spool)
        .env_clear()
        .env("PHAEMOS_DEVICE_KEY", KEY)
        .stdin(Stdio::piped())
        .stdout(Stdio::null())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    child
        .stdin
        .take()
        .unwrap()
        .write_all(readings(0, 2).as_bytes())
        .unwrap();
    let (status, log) = finish(child, Duration::from_secs(60));
    assert_eq!(status.code(), Some(8), "{log}");
    assert!(log.contains("left in the spool 2"), "{log}");
    // refused for its issuer and not for anything else about it
    assert!(log.contains("UnknownIssuer"), "{log}");
    let outcomes = outcomes.lock().unwrap();
    assert!(!outcomes.is_empty(), "the gateway never connected");
    for outcome in outcomes.iter() {
        // the handshake failed on the client's side, so no request (and no key) was ever read
        assert!(outcome.is_err(), "the server read a request: {outcome:?}");
    }
}
