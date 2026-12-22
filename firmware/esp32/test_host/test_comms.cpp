// test_comms.cpp - host test for two thin pieces of the hub's comms: the poll that moves bytes from a
// satellite's serial port into the link parser (comms/serial_poll.h, called by serialLinkPoll in
// comms/serial_parser.cpp) and the copy of mbedTLS's certificate time into the hub's own date check
// (certTimeFrom in comms/tls_checks.h, called by toCertTime in comms/http_client.cpp). a scripted port
// stands in for the Arduino Stream with the same three calls. the parser and the date rules have
// their own tests (test_link.cpp, test_tls.cpp). nothing here touches a UART or a TLS session.
//
// build and run from this folder:
//   c++ -std=c++17 -Wall -Wextra -I.. test_comms.cpp ../comms/link_protocol.cpp ../comms/tls_checks.cpp ../sensors/health.cpp -o "${TMPDIR:-/tmp}/test_comms" && "${TMPDIR:-/tmp}/test_comms"
//   c++ -std=c++17 -g -fsanitize=address,undefined -fno-sanitize-recover=all -Wall -Wextra -I.. test_comms.cpp ../comms/link_protocol.cpp ../comms/tls_checks.cpp ../sensors/health.cpp -o "${TMPDIR:-/tmp}/test_comms_san" && "${TMPDIR:-/tmp}/test_comms_san"

#include <cstdint>
#include <cstdio>
#include <cstring>
#include <string>

#include "../comms/link_protocol.h"
#include "../comms/serial_poll.h"
#include "../comms/tls_checks.h"
#include "../config.h"

static int g_checks = 0;
static int g_failed = 0;

#define CHECK(cond)                                                          \
    do {                                                                     \
        g_checks++;                                                          \
        if (!(cond)) {                                                       \
            g_failed++;                                                      \
            std::printf("FAIL line %d: %s\n", __LINE__, #cond);              \
        }                                                                    \
    } while (0)

// a port with Stream's behaviour where the poll depends on it: available() is the count of bytes
// waiting, read() returns the next byte or -1 when there is none and write() takes a buffer. it can
// also be told to report bytes that a read then fails to deliver, the way a UART error looks.
struct ScriptPort {
    std::string rx;
    size_t pos = 0;
    std::string tx;
    int reads = 0;
    int writes = 0;
    int failReadAt = -1;     // the read with this index returns -1 even though bytes are waiting

    int available() { return (int)(rx.size() - pos); }
    int read() {
        int idx = reads++;
        if (idx == failReadAt) return -1;
        if (pos >= rx.size()) return -1;
        return (unsigned char)rx[pos++];
    }
    size_t write(const uint8_t* b, size_t n) {
        writes++;
        tx.append((const char*)b, n);
        return n;
    }
};

static std::string withCrc(const std::string& body) {
    char tail[16];
    std::snprintf(tail, sizeof tail, "*%04X\r\n",
                  (unsigned)crc16ccitt((const uint8_t*)body.data(), body.size()));
    return body + tail;
}

static std::string nanoLine(unsigned seq) {
    char b[200];
    std::snprintf(b, sizeof b,
                  "TEMP:25.1,HUM:50.7,PRES:1006.6,LIGHT:300,MOIST:700,WATER:0,ST:0,SEQ:%u,UP:26,VCC:4980", seq);
    return withCrc(b);
}

// ─── serial poll ─────────────────────────────────────────────────────────────

static void testPollDeliversLines() {
    LinkCore c;
    lcInit(&c, LINK_NANO, 0);
    ScriptPort port;
    port.rx = nanoLine(1) + nanoLine(2);
    linkPollPort(&c, port, 1000);
    CHECK(port.available() == 0);
    CHECK(c.stats.good == 2);
    CHECK(c.hasReading);
    CHECK(c.sawChecksum);
    // nothing written before a ping is due
    CHECK(port.writes == 0 && port.tx.empty());
}

static void testPollPartialLine() {
    // half a line now and the rest on a later pass: the poll never waits for a line end
    LinkCore c;
    lcInit(&c, LINK_NANO, 0);
    std::string line = nanoLine(3);
    ScriptPort port;
    port.rx = line.substr(0, 40);
    linkPollPort(&c, port, 1000);
    CHECK(c.stats.good == 0);
    CHECK(port.available() == 0);
    port.rx += line.substr(40);
    linkPollPort(&c, port, 1010);
    CHECK(c.stats.good == 1);
}

static void testPollByteBudget() {
    // a chatty link gives up the loop after POLL_MAX_BYTES and the rest waits in the buffer
    LinkCore c;
    lcInit(&c, LINK_NANO, 0);
    ScriptPort port;
    std::string many;
    while (many.size() < 3 * POLL_MAX_BYTES) many += nanoLine((unsigned)many.size());
    port.rx = many;
    linkPollPort(&c, port, 1000);
    CHECK(port.pos == POLL_MAX_BYTES);
    CHECK(port.reads == POLL_MAX_BYTES);
    linkPollPort(&c, port, 1001);
    CHECK(port.pos == 2 * POLL_MAX_BYTES);
    // every byte is read in the end and in order. every whole line counts once
    int passes = 0;
    while (port.available() > 0 && passes < 100) {
        linkPollPort(&c, port, 1002);
        passes++;
    }
    CHECK(port.available() == 0);
    size_t lines = 0;
    for (char ch : many) if (ch == '\n') lines++;
    CHECK(c.stats.good == lines);
    CHECK(c.stats.crc == 0 && c.stats.overlong == 0);
}

static void testPollFailedRead() {
    // a read that fails with bytes still waiting ends the pass. the byte is not fed as 0xFF and
    // the rest is read on the next pass
    LinkCore c;
    lcInit(&c, LINK_NANO, 0);
    std::string line = nanoLine(4);
    ScriptPort port;
    port.rx = line;
    port.failReadAt = 10;
    linkPollPort(&c, port, 1000);
    CHECK(port.pos == 10);
    CHECK(c.stats.good == 0);
    linkPollPort(&c, port, 1001);
    CHECK(port.available() == 0);
    CHECK(c.stats.good == 1);
    CHECK(c.stats.crc == 0);
}

static void testPollPing() {
    LinkCore c;
    lcInit(&c, LINK_NANO, 0);
    ScriptPort port;
    // not due yet: nothing written
    linkPollPort(&c, port, 29999);
    CHECK(port.writes == 0);
    // due: the ping is written once, whole, in one call
    linkPollPort(&c, port, 30000);
    CHECK(port.writes == 1);
    CHECK(port.tx == "PING:0\n");
    linkPollPort(&c, port, 30001);
    CHECK(port.writes == 1);
    // the pong arrives through the same poll
    port.rx = withCrc("PONG:0");
    linkPollPort(&c, port, 30100);
    CHECK(c.stats.pongsRcvd == 1);
    // the ping is due even on a pass with bytes waiting past the budget
    std::string many;
    while (many.size() < 2 * POLL_MAX_BYTES) many += nanoLine((unsigned)many.size());
    port.rx += many;
    linkPollPort(&c, port, 60000);
    CHECK(port.writes == 2);
    CHECK(port.tx == "PING:0\nPING:1\n");
}

static void testPollStm32() {
    // the same poll serves the Black Pill
    LinkCore c;
    lcInit(&c, LINK_STM32, 0);
    ScriptPort port;
    port.rx = withCrc("VIB:0.02,-0.01,1.01,MAG:1.01,FFT_PEAK:12.5Hz,RMS:0.012,0.010,0.031,PK:0.094,"
                      "ST:0,SEQ:7,UP:9,MT:0,RF:0,BR:0");
    linkPollPort(&c, port, 500);
    CHECK(c.stats.good == 1);
    CHECK(c.hasReading);
}

// ─── certificate time ────────────────────────────────────────────────────────

// mbedtls_x509_time as the pinned core declares it (mbedtls/x509.h): int year, mon, day, hour, min, sec
struct FakeX509Time {
    int year, mon, day;
    int hour, min, sec;
};

// the same fields declared in another order. certTimeFrom reads them by name, so the order of a
// struct it is given cannot swap a month and a day
struct ShuffledX509Time {
    int sec, min, hour;
    int day, mon, year;
};

static void testCertTime() {
    FakeX509Time t = { 2026, 12, 21, 13, 45, 59 };
    CertTime c = certTimeFrom(t);
    CHECK(c.year == 2026 && c.mon == 12 && c.day == 21);
    CHECK(c.hour == 13 && c.min == 45 && c.sec == 59);

    ShuffledX509Time s;
    s.year = 2030; s.mon = 2; s.day = 3; s.hour = 4; s.min = 5; s.sec = 6;
    c = certTimeFrom(s);
    CHECK(c.year == 2030 && c.mon == 2 && c.day == 3 && c.hour == 4 && c.min == 5 && c.sec == 6);

    // through the date rule: the epoch of a known time
    FakeX509Time epoch = { 2026, 1, 1, 0, 0, 0 };
    int64_t e = 0;
    CHECK(certTimeToEpoch(certTimeFrom(epoch), &e));
    CHECK(e == 1767225600);
    // the fields are copied whatever they hold. the date rule refuses a malformed one
    FakeX509Time bad = { 2026, 2, 30, 0, 0, 0 };
    c = certTimeFrom(bad);
    CHECK(c.mon == 2 && c.day == 30);
    CHECK(!certTimeToEpoch(c, &e));

    // a whole certificate through the copy and the check, as tlsAfterHandshake does
    FakeX509Time from = { 2025, 6, 1, 0, 0, 0 };
    FakeX509Time to = { 2027, 6, 1, 0, 0, 0 };
    CHECK(certDatesValid(certTimeFrom(from), certTimeFrom(to), 1767225600, 1700000000));
    CHECK(!certDatesValid(certTimeFrom(to), certTimeFrom(from), 1767225600, 1700000000));
}

int main() {
    testPollDeliversLines();
    testPollPartialLine();
    testPollByteBudget();
    testPollFailedRead();
    testPollPing();
    testPollStm32();
    testCertTime();
    std::printf("%d checks, %d failed\n", g_checks, g_failed);
    return g_failed ? 1 : 0;
}
