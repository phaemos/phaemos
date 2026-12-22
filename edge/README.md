# Edge

`phaemos-edge`, a small gateway that runs next to the machines (a Raspberry Pi or any Linux box) and keeps readings safe on disk while the network is down. The spool holds up to 8 MiB and drops a reading older than 7 days, so a very long outage can lose the oldest readings.

> [!NOTE]
> This folder is published to [phaemos/edge](https://github.com/phaemos/edge) as a read-only copy. Open issues and pull requests on [phaemos/phaemos](https://github.com/phaemos/phaemos).

## What it does

0. `phaemos-edge --help` and `phaemos-edge --version` work. An option may be written `--name value` or `--name=value`.
1. A reader thread takes readings as JSON lines on standard input, for example from a serial bridge or a serial port
   that carries them. No node in this repository writes that format itself. A line
   longer than 65,280 bytes is skipped without being held in memory (`--max-line-bytes` lowers the cap, which can be
   1 to 65,280: the proxy in front of the API takes a single post of at most 64 KiB and the stamp needs room).
   Stamping writes a reading out again, so a reading can grow past that limit: a number in an unusual form (`1e15`
   becomes `1000000000000000.0`) and a byte that is not UTF-8 (replaced by the three bytes of `U+FFFD`) both grow.
   If it is then sent on its own it is refused (413) and set aside in the rejected file.
   Reading never waits for the network, because a forwarding pass is cut short after about two seconds and the loop
   then comes back to the input queue. An unread pipe fills and a serial bridge behind it loses bytes, so this matters.

   If a read of the input fails with an error (for example `EIO` from a serial device the gateway reads itself, as
   in `phaemos-edge --url ... < /dev/ttyUSB0`) the error is logged, the spool is still forwarded and the gateway ends
   with exit code 1. An error is never taken for the end of the input. Behind a pipe
   (`cat /dev/ttyUSB0 | phaemos-edge ...`) the program in front gets the error and the gateway only sees its input
   end, so it ends as it does at any end of input (exit code 0 when nothing is left). A device that is unplugged
   often reads as a plain end of input even when it is read directly. The gateway never reopens the port, so run it
   under a service manager that starts it again whatever the exit code (`Restart=always` in a systemd unit).
2. Checks each line is a real reading (a JSON object with a `device_id`) and skips anything else.
3. Stamps it with the gateway's own `boot` and `seq` and the time it was seen as `observed_at` (see below), appends it to a spool file on disk and syncs it
   before doing anything else.
4. Forwards spooled readings to the API in order, whenever a reading arrives or a second passes with readings
   waiting. When the server has a batch route (`POST /api/v1/telemetry/batch`, up to 100 readings and at most 500,000 bytes of body, under the API's limit of 600,000) they go in batches and each reading is judged on its own result. When it answers 404 or 405 the gateway sends them one at a time for the rest of the run. A batch refused as a whole is retried one reading at a time, so a bad reading is found and set aside on its own. What happens next depends on the reply:

| Reply | What the gateway does |
|---|---|
| 2xx (a 200 `duplicate` too) | The reading is delivered and leaves the spool, but only when the body is the API's answer. A 2xx with any other body (a proxy or captive portal page, a body cut short) proves nothing: a batch is then sent one reading at a time for the rest of the pass, starting at once with no wait after the page. A single post is kept and retried with backoff. Resending is safe: a repeat carries the same pair, so the API answers it as a duplicate (200) when it is the last pair accepted or as stale (409) when it is older and never stores it twice |
| 400, 413 or 422 | The API says the reading itself is bad. It moves to `<spool>.rejected` with the status and the time and forwarding carries on. After three in a row the pass stops, the gateway backs off and the rest is kept |
| 409 | The API already has this reading or something newer. The reading leaves the spool and is counted as stale, never as rejected data. A run of 150 in a row stops forwarding and the rest is kept for a long wait: 5 minutes after the first stop, doubling with each stop up to an hour until a reading is delivered (stored or a duplicate). The run is counted across passes and only a reading delivered or refused as bad ends it. After each stop the run starts again, so while the counter stays behind and the input keeps coming each stop drops up to 150 readings as stale. A crash makes the gateway send at most 149 readings again (see below) and the API answers all but the newest of them 409, so a run that long means the gateway's counter is behind: check the state folder was not wiped and the clock was not set back, then ask an admin to accept a new counter. A 409 for a reading that may have been sent before (loaded behind a damaged spool header or a damaged cursor) is not counted (see below) |
| 401 or 403 | The key was refused. Nothing is rejected, because every reading would be. The spool is kept and the gateway waits 5 minutes, doubling up to an hour |
| 429 | Waits for `Retry-After` (up to an hour, 60 seconds if it is missing) |
| Any other 4xx, 408, 5xx or no reply | Keeps the reading and retries with backoff (1, 2, 4 seconds and so on, capped at one minute). A `Retry-After` longer than that is obeyed. A 404 or 405 says something is wrong with the address or a proxy and nothing about the reading, so nothing is thrown away |
| 3xx | Kept and retried. Redirects are never followed, so a redirect (a 307 from `http://` to `https://` for example) blocks forwarding until the address is fixed. The log says so: check `--url` |

A crash, reboot or outage leaves the spool intact. Forwarding resumes where it stopped. Some readings can be sent
twice after a crash and are never lost: those answered since the cursor was last saved (fewer than 50) and the batch
in flight, which the API may have stored while its answer was lost (up to 100). So at most 149. They carry the same
pair as before, so the API answers the newest of them as a duplicate (200) and the older ones as stale (409). None
is stored twice. That bound holds while the cursor can be saved. If it cannot (a full disk) or a power cut undoes the
last save, more can come back and a run of 150 answers of 409 can then stop forwarding with the advice to accept a
new counter. Do not accept one for that: free the disk and the run ends by itself after one or more waits (each
stop logs the same advice again). A new counter accepted while readings sent again are still waiting makes the API
store those readings a second time.

### The gateway's pair

The API judges each post against the last `(boot, seq)` it accepted for the key and answers 409 to one that is not
newer. The gateway is the one posting under its key, so the pair is the gateway's own. Readings from several
nodes share it. The nodes' counters would clash. Each reading gets the pair as it enters the spool, so a
resend after a crash is the same post. A reading that already carries `boot` or `seq` from its node keeps them
as `node_boot` and `node_seq` (the API ignores unknown fields) and the gateway's pair replaces them.

`observed_at` is the gateway's time (UTC, ISO 8601 with a Z) when it took the line in, so a reading that comes out of a backlog hours later is dated by when it was seen and not when it was sent. A time the node already put there is kept.

`boot` is kept in `<spool>.boot`. At each start it becomes the larger of the stored value plus one and the Unix
time in seconds (capped at 2147483647, the API's limit), so it still rises if the folder was wiped. The gateway
does not start if the counter cannot be stored. `seq` starts at 0 each boot and a used-up `seq` starts a new boot.
Run one gateway at a time per spool.

### Caps and files

The spool is capped. By default it keeps at most 8 MiB and nothing older than 7 days and drops the oldest
readings first. It prints how many it dropped. `--spool-max-mb` and `--spool-max-age-hours` change the caps.
The age cap trusts the wall clock only so far: a forward jump of more than an hour is ignored until it has held
for a minute on the monotonic clock, so a clock being set by the network does not drop the spool. A Raspberry Pi
with no real-time clock should have its clock set before the gateway starts (in a systemd unit, after
`time-sync.target`), because readings stamped before that carry a wrong time.

The rejected file rotates to `<spool>.rejected.old` at 4 MiB. The waiting readings are held in memory and the file
is not reread on every pass. A small `<spool>.cursor` file records how far forwarding has got.

A damaged line in the spool (bytes that are not UTF-8, no time stamp or not a reading) is never forwarded and never
holds up the lines after it. When the spool is opened it is copied as it was to `<spool>.damaged` with the time and
the reason (separated by tabs). The spool is then rewritten without it. One start copies at most 4 MiB there: the
first damaged lines are kept (a single line longer than the room left is cut and the reason says so) and the rest
are counted in a last line and in the log. That file rotates to `<spool>.damaged.old` at 4 MiB. If it cannot be
written the gateway does not start, so nothing is lost. A line cut short by a crash in the middle of a write is cut
off. A damaged header line is set aside the same way and the readings after it still load. Without the header the
saved cursor cannot be matched to the file, so forwarding starts again from the first reading and readings already
sent go again (answered as duplicates or 409). Up to 1 MiB of them can still be in the file. A cursor file that is
there but cannot be read or does not point at the start of a record is handled the same way. Those readings are
marked as possible resends and the spool is rewritten at once with their count in its header
(`#phaemos-spool <generation> resend=<n>`), so the mark holds across restarts until they are through. Their 409
answers are not counted in the run of the 409 row, so they do not stop forwarding. The cost: if the counter is
behind as well, every reading loaded then is dropped as stale before forwarding stops. Do not accept a new counter
while readings sent again after a damaged header or a crash are still waiting, even if forwarding stops with that
advice: the API would store them a second time.

### A full disk

If a reading cannot be written to the spool (a full disk, a folder made read-only) the gateway keeps running. It
keeps forwarding what is already spooled (which frees room) and tries again with the next reading. A reading that
could not be spooled is lost: the fault is logged when it starts and when it clears, the closing line counts the
readings lost and the gateway ends with exit code 1. A write that failed part way is cut off, so the next reading
starts on a line of its own. If the rejected file or the cursor cannot be written, forwarding stops with the reading
kept and tries again with the usual backoff (1 second doubling to a minute) instead of every second. Once enough has
been forwarded the spool file is rewritten, which needs room for a copy. If that rewrite fails after a reading was
written, the reading is safe and is not counted as lost: the fault is logged, forwarding backs off the same way and
the rewrite is not tried again on every reading but after the same growing wait.

Without `--spool` the files live in a private state folder: `STATE_DIRECTORY` (set by systemd), else
`$XDG_STATE_HOME/phaemos`, else `$HOME/.local/state/phaemos`. Never the working directory. The folder is created
with mode 0700 and the gateway refuses one that is a link, belongs to someone else or can be written by anyone
else. Files are created with mode 0600. Temporary files are created new, so a link planted at their name is
replaced and not followed. A spool or rejected file that is a link is refused.

## Running it

```bash
cargo build --release
export PHAEMOS_DEVICE_KEY=<device key>
cat /dev/ttyUSB0 | ./target/release/phaemos-edge --url https://api.phaemos.com
```

The key is never taken from the command line, because the process list shows it. `--api-key` is refused.
It comes from `PHAEMOS_DEVICE_KEY` or from a file named with `--key-file` (or `PHAEMOS_DEVICE_KEY_FILE`). The address is `--url` or `PHAEMOS_URL`, the same names `phaemosctl` uses. The old names (`--api-url`, `--api-key-file`, `PHAEMOS_API_KEY` and `PHAEMOS_API_KEY_FILE`) still work and an old variable prints a one-line notice. The
file must be readable by its owner only (`chmod 600`), owned by the user running the gateway and at most 4,096
bytes. Anything at that path that is not a regular file (a FIFO or a device) is refused before it is opened. The
gateway refuses to start otherwise. It opens the file once and checks the open file, so it cannot be swapped between the
check and the read. The key is never printed or written to a log. An environment variable can still be read by the
same user and by root, so on a shared machine prefer the file under a service account.

The API address must be `https://`. An `http://` address is refused unless `--allow-insecure-http` is passed,
which is for bench testing only and prints a warning.

The HTTP client is `ureq` 3 with its default features. It checks the server's certificate with rustls against the
Mozilla root list built into the binary. It does not use the operating system's trust store, so a private
certificate authority is not trusted. The list only changes when the gateway is rebuilt. Nothing in the code
turns certificate checking off. Redirects are not followed, so the key is not sent to another address. A
request gives up after 10 seconds.

No proxy is used. `ureq` reads `HTTP_PROXY`, `HTTPS_PROXY` and `ALL_PROXY` from the environment by default (a test
shows it). A gateway started under a service manager or a shell profile would then send the key and the
readings through a host nobody chose for it. The gateway turns that off. A site that needs a proxy should ask for
a flag.

## The address

`--url` (or `PHAEMOS_URL`) is the base address only, for example `https://api.example.org`. Trailing slashes are stripped, because the server answers 404 for a path with a trailing slash and never redirects it. A full ingest address such as `https://api.example.org/api/v1/telemetry/` is refused at start with a plain message. A 404 on a post is a wrong address: nothing is rejected, the readings stay in the spool, the fault is reported once and the gateway waits as it does for a refused key (5 minutes, doubling to an hour). It ends with exit code 6 if readings are left.

## Exit codes and the closing line

When input ends the gateway prints one line on standard error with the counts (forwarded, already known to the API, set aside as bad, dropped over a cap, not spooled because the write failed, set aside as damaged, left in the spool and how many of those forwarded went in as backlog). It never ends quietly with readings left behind. The exit codes use the same meanings as `phaemosctl` where they apply:

| Code | Meaning |
|---|---|
| 0 | Nothing is left in the spool, the input ended without a read error and no reading was lost to a failed write |
| 1 | A failure on the gateway itself. The spool could not be opened or the boot counter could not be kept (the gateway stops at once). The input could not be read or a reading could not be spooled (both give 1 even with nothing left in the spool). The last forwarding pass could not write a spool file and readings are left (with nothing left the code is 0: what was not saved as forwarded is sent again at the next start and answered as a duplicate or 409) |
| 2 | A usage error |
| 3 | The server refused the key and readings are left |
| 6 | The server refused the readings or the counter (409 or bad readings) and readings are left |
| 7 | The server rate limited the gateway and readings are left |
| 8 | The server or the network failed and readings are left |

## The batch route and backlog

`POST /api/v1/telemetry/batch` takes `{"readings": [...]}` (up to 100, oldest first) and answers `{"results": [{"index", "status", "outcome", "id", "code", "detail", "backlog"}], "stored", "duplicate", "refused"}`. Each `status` is what a single post of that reading would have answered and the gateway judges each reading on its own:

- 201 is stored. If `backlog` is true the reading was stored at its own time and never judged as live. The closing line counts these.
- 200 is a duplicate (the exact pair last accepted). It counts as delivered.
- 409 is stale (the API already has this reading or something newer). It leaves the spool and is counted apart, never as bad data.
- 422 is a bad reading. It moves to the rejected file with the API's `code` (for example `invalid_reading`) and the pass carries on.
- Anything else for one reading (a 5xx or an odd status) is not judged in the batch: that reading and the ones behind it stay queued and the next send of the front reading is a single post.

A batch refused as a whole as bad, too large or stale is retried one reading at a time, as is a batch whose 2xx answer cannot be read. A batch 429 (`device_rate_limited`) stores nothing, so the gateway waits the `Retry-After` and sends the same batch again. The allowance is 1,200 readings a minute for one device, so once the API has answered a batch the gateway waits long enough that a drain stays inside it (one reading every 50 ms, at most 6 s after one batch). After a page in place of the answer it does not wait: the readings go one at a time at once. A server with no batch route answers 404 and the gateway then sends one at a time for the rest of the run.

The rejected file has a line for each reading: the time, the status, the API's code (`-` when it sent none), the time the reading was spooled and the reading itself, separated by tabs.

### observed_at and the seven day limit

The API honours `observed_at` up to seven days back and refuses an older one (`422 observed_at_too_old`, nothing stored). The gateway stamps `observed_at` when it takes a line in. A reading older than 6 days 23 hours is therefore dropped and counted ("dropped over a cap" in the closing line) even if `--spool-max-age-hours` is longer. We do not send it without `observed_at`, because a week-old reading stamped as arriving now would sit in the wrong place in the history and could be judged as live. A reading that slips past the line anyway is refused with its code and lands in the rejected file, so it is not lost silently.

## What has and has not been tested

`cargo build` and `cargo test` run clean. Each module has its own tests. The HTTP client has tests against a local
listener on 127.0.0.1 in plain HTTP: the key header and body, the status and `Retry-After`, a 4xx as a reply, a
2xx that is not the API's answer or whose body is cut short, a redirect not followed and no proxy used.

`tests/end_to_end.rs` starts the built binary and feeds it readings against a small API written in the test on
127.0.0.1. It judges each reading by its pair as the API does and counts every reading sent to it again (answered
as a duplicate or 409). That server answers slowly, cuts a body short, resets the connection, answers 413 (and
refuses a batch body over 600,000 bytes as the API does), answers 5xx and then recovers, answers 200 with a page that
is not the API's answer (to every post or to batches only) and stores the first readings of a batch before it drops
the connection. The tests check that every reading arrives in order and none is lost across restarts, after the
gateway is killed with a batch in flight and when the server fails part way through a batch or before it stores
anything. They check that a clean restart sends nothing twice and that a kill sends no more again than the 149 above.
A kill that leaves 110 readings to send again (109 of them answered 409) is not taken for a counter that is behind:
one restart delivers the rest. A full batch answered with a page goes one reading at a time in the same pass: the
run ends with every reading kept when those posts meet the page too. When only the batch route is broken everything
is delivered. A counter that is behind stops forwarding after 150 answers of 409 counted across passes,
with the rest kept (exit code 6). An input that cannot be read ends the run with exit code 1. These use plain HTTP
with `--allow-insecure-http`.

For TLS the same file checks two things. An `https://` address to a server that does not speak TLS never sends the
key or a reading in plain text. A self-signed certificate (made with an RSA key by the `openssl` command line tool
when the test runs, marked as a server certificate and not a certificate authority) is refused for its untrusted
issuer before any request is sent: the log names `UnknownIssuer`. The gateway only trusts the
built-in root list and there is no switch to add a certificate authority, so a successful TLS exchange and the other
certificate checks (a wrong name, an expired certificate, one not yet valid) are not covered by an automated test.
They have been tried by hand and each was refused before any key was sent. No gateway has run against a real API or
on real hardware.

## Why Rust

The gateway runs unattended for months on small hardware. Rust gives a single 3 MB binary with no runtime, cross-compiles to ARM for a Raspberry Pi and rules out whole classes of crash.

## Development

```bash
cargo test
cargo clippy --all-targets -- -D warnings
```

The certificate test needs the `openssl` command line tool on the path. Its settings come from a file the test
writes, so the local defaults do not matter. It has been run with OpenSSL 3.6 and 4.1 and with LibreSSL 3.3 (the copy
that comes with macOS).

## Licence

GNU Affero General Public License v3.0, see [LICENSE](LICENSE).
