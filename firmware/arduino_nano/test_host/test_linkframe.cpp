// test_linkframe.cpp - host test for the Nano's side of the serial link, checked against the hub
//
// covers: link_crc16 and link_hex4 on their own, link_seal on the example lines in nano_node.ino
// and a cross-test in which frames sealed by the Nano code are fed byte by byte into the hub's own
// parser.  the hub code is compiled in read-only from firmware/esp32/comms/link_protocol.cpp, so a
// change on either side that breaks the other fails here.  the cross-test checks that good data
// lines and pongs are taken and that every single-bit error in a data line (and every two-bit
// error in a pong) is refused.  the ping the hub sends is parsed by the Nano's nano_parse_ping.
//
// build and run from this folder:
//   c++ -std=c++17 -Wall -Wextra -I../nano_node -I../../esp32 test_linkframe.cpp ../../esp32/comms/link_protocol.cpp ../../esp32/sensors/health.cpp -o "${TMPDIR:-/tmp}/nano_test_linkframe" && "${TMPDIR:-/tmp}/nano_test_linkframe"
// the same with the address and undefined behaviour checkers:
//   c++ -std=c++17 -g -Wall -Wextra -fsanitize=address,undefined -fno-sanitize-recover=all -I../nano_node -I../../esp32 test_linkframe.cpp ../../esp32/comms/link_protocol.cpp ../../esp32/sensors/health.cpp -o "${TMPDIR:-/tmp}/nano_test_linkframe_san" && "${TMPDIR:-/tmp}/nano_test_linkframe_san"
//
// -Werror is left off these two lines because they also build the hub's sources, which have their
// own warning policy in firmware/esp32/test_host.

#include <math.h>
#include <stdint.h>
#include <stdlib.h>

#include "comms/link_protocol.h"
#include "config.h"
#include "linkframe.h"
#include "nano_logic.h"
#include "test_common.h"

// the line buffer in nano_node.ino: LINE_MAX bytes, of which the body may use LINE_MAX - 8.
static const size_t NANO_LINE_MAX = 160;
static const size_t NANO_BODY_MAX = NANO_LINE_MAX - (LINK_SEAL_BYTES + 1);

// seals a body the way LineBuffer::seal does and returns the frame as a string.
static size_t seal(const char *body, char *out) {
    size_t len = strlen(body);
    memcpy(out, body, len);
    return link_seal(out, len);
}

// feeds a frame to the hub and returns the outcome of its last byte, plus the number of OUT_GOOD and
// OUT_PONG outcomes seen on any byte.
static Outcome feed(LinkCore *c, const char *frame, size_t len, uint32_t now, int *taken) {
    Outcome last = OUT_NONE;
    for (size_t i = 0; i < len; i++) {
        last = lcFeedByte(c, (uint8_t)frame[i], now);
        if (taken && (last == OUT_GOOD || last == OUT_PONG)) {
            (*taken)++;
        }
    }
    return last;
}

// the example lines in the header of nano_node.ino, with the checksums written there.
static const char *const EXAMPLES[][2] = {
    { "TEMP:25.1,HUM:50.7,PRES:1006.6,LIGHT:300,MOIST:700,WATER:0,ST:0,SEQ:12,UP:26,VCC:4980", "F6B1" },
    { "TEMP:-1,HUM:-1,PRES:-1,LIGHT:512,MOIST:301,WATER:1,ST:1,SEQ:13,UP:28,VCC:4979", "AFBC" },
    { "TEMP:28.5,HUM:-1,PRES:1013.2,LIGHT:340,MOIST:210,WATER:0,ST:0,SEQ:14,UP:30,VCC:4980", "8157" },
    { "PONG:1234", "EBBB" },
};
static const int N_EXAMPLES = (int)(sizeof EXAMPLES / sizeof EXAMPLES[0]);

static void test_crc_and_hex(void) {
    const char *check = "123456789";
    CHECK(link_crc16((const uint8_t *)check, 9) == 0x29B1, "CRC of 123456789 is the CRC-16/CCITT-FALSE check value 0x29B1");
    CHECK(link_crc16((const uint8_t *)"", 0) == 0xFFFF, "CRC of nothing is the start value 0xFFFF");

    char h[5] = { 0 };
    link_hex4(0x0000, h);
    CHECK(strcmp(h, "0000") == 0, "0x0000 is 0000 (got %s)", h);
    link_hex4(0xFFFF, h);
    CHECK(strcmp(h, "FFFF") == 0, "0xFFFF is FFFF, upper case (got %s)", h);
    link_hex4(0x29B1, h);
    CHECK(strcmp(h, "29B1") == 0, "0x29B1 is 29B1 (got %s)", h);
    link_hex4(0xA05F, h);
    CHECK(strcmp(h, "A05F") == 0, "0xA05F is A05F (got %s)", h);

    // the same CRC as the hub's own on pseudo-random lines of every length up to a full line
    uint32_t seed = 12345;
    int differ = 0;
    for (int trial = 0; trial < 2000; trial++) {
        uint8_t buf[NANO_LINE_MAX];
        size_t len = (size_t)(trial % (NANO_LINE_MAX + 1));
        for (size_t i = 0; i < len; i++) {
            seed = seed * 1103515245U + 12345U;
            buf[i] = (uint8_t)(seed >> 16);
        }
        if (link_crc16(buf, len) != crc16ccitt(buf, len)) {
            differ++;
        }
    }
    CHECK(differ == 0, "the Nano CRC equals the hub CRC on 2000 lines of 0 to 160 bytes (%d differ)", differ);
}

static void test_seal_examples(void) {
    for (int i = 0; i < N_EXAMPLES; i++) {
        char frame[NANO_LINE_MAX];
        size_t len = seal(EXAMPLES[i][0], frame);
        char want[NANO_LINE_MAX];
        snprintf(want, sizeof want, "%s*%s\r\n", EXAMPLES[i][0], EXAMPLES[i][1]);
        CHECK(len == strlen(want) && memcmp(frame, want, len) == 0, "example %d seals to *%s and CR LF", i,
              EXAMPLES[i][1]);
    }
}

static void test_hub_takes_nano_frames(void) {
    LinkCore c;
    lcInit(&c, LINK_NANO, 0);
    for (int i = 0; i < 3; i++) {
        char frame[NANO_LINE_MAX];
        size_t len = seal(EXAMPLES[i][0], frame);
        Outcome o = feed(&c, frame, len, 1000U * (uint32_t)(i + 1), NULL);
        CHECK(o == OUT_GOOD, "the hub takes data line %d as good", i);
        if (i == 0) {
            CHECK(fabsf(c.nano.temp - 25.1f) < 0.01f && fabsf(c.nano.hum - 50.7f) < 0.01f &&
                      fabsf(c.nano.pres - 1006.6f) < 0.01f && c.nano.vccMv == 4980 && c.nano.up == 26 &&
                      c.nano.st == 0 && !c.nano.water && c.nano.checksummed,
                  "and reads every value of the first line back");
        }
    }
    CHECK(c.stats.good == 3 && c.stats.crc == 0 && c.stats.format == 0 && c.stats.gaps == 0,
          "three good lines, no checksum, format or sequence errors (good %lu crc %lu format %lu gaps %lu)",
          (unsigned long)c.stats.good, (unsigned long)c.stats.crc, (unsigned long)c.stats.format,
          (unsigned long)c.stats.gaps);

    // the longest line the Nano can build stays under the hub's limit
    char body[NANO_BODY_MAX + 1];
    memset(body, '9', NANO_BODY_MAX);
    memcpy(body, "PONG:", 5);
    body[NANO_BODY_MAX] = 0;
    char frame[NANO_LINE_MAX];
    size_t len = seal(body, frame);
    CHECK(len == NANO_LINE_MAX - 1, "the longest Nano frame is %u bytes with its CR LF", (unsigned)len);
    LinkCore l;
    lcInit(&l, LINK_NANO, 0);
    feed(&l, frame, len, 1000, NULL);
    CHECK(l.stats.overlong == 0, "the hub does not count the longest Nano frame as overlong");
}

// the hub's ping goes to nano_parse_ping, the pong comes back sealed by link_seal, as in handleLine.
static void test_ping_round_trip(void) {
    LinkCore c;
    lcInit(&c, LINK_NANO, 0);
    char frame[NANO_LINE_MAX];
    size_t len = seal(EXAMPLES[0][0], frame);
    feed(&c, frame, len, 1, NULL);   // a checksummed line has been seen, as on a running link

    uint32_t now = 0;
    long sent = 0, parsed = 0, ponged = 0;
    for (long i = 0; i < 66000; i++) {   // past the hub's 16 bit ping number wrap
        now += LINK_PING_INTERVAL_MS;
        char ping[32];
        if (!lcPingDue(&c, now, ping, sizeof ping)) {
            continue;
        }
        sent++;
        // pollSerial stops at the LF and hands over what came before it
        uint8_t plen = (uint8_t)(strchr(ping, '\n') - ping);
        uint16_t n;
        if (!nano_parse_ping(ping, plen, &n)) {
            continue;
        }
        parsed++;
        char body[16];
        snprintf(body, sizeof body, "PONG:%u", (unsigned)n);   // line.print((unsigned int)n)
        len = seal(body, frame);
        if (feed(&c, frame, len, now + 50, NULL) == OUT_PONG) {
            ponged++;
        }
    }
    CHECK(sent == 66000 && parsed == sent && ponged == sent,
          "66000 pings across the wrap: every one parsed by the Nano and its pong taken by the hub (%ld %ld %ld)",
          sent, parsed, ponged);
    CHECK(c.stats.pingsSent == c.stats.pongsRcvd && lcPingsUnanswered(&c, now + 50) == 0,
          "the hub counts no unanswered ping");
}

// a fresh hub link, optionally after one good line has closed the old unchecked format.
static void fresh(LinkCore *c, bool primed) {
    lcInit(c, LINK_NANO, 0, false);
    if (primed) {
        char frame[NANO_LINE_MAX];
        size_t len = seal(EXAMPLES[2][0], frame);
        feed(c, frame, len, 1, NULL);
    }
}

static void test_corruption_refused(void) {
    for (int primed = 0; primed < 2; primed++) {
        long trials = 0, taken = 0;
        for (int i = 0; i < 3; i++) {
            char good[NANO_LINE_MAX];
            size_t len = seal(EXAMPLES[i][0], good);
            // every bit of every byte but the closing LF, which only ends the line
            for (size_t pos = 0; pos + 1 < len; pos++) {
                for (int bit = 0; bit < 8; bit++) {
                    char bad[NANO_LINE_MAX];
                    memcpy(bad, good, len);
                    bad[pos] = (char)(bad[pos] ^ (1 << bit));
                    LinkCore c;
                    fresh(&c, primed != 0);
                    uint32_t before = c.stats.good;
                    int t = 0;
                    feed(&c, bad, len, 2, &t);
                    trials++;
                    if (t != 0 || c.stats.good != before) {
                        taken++;
                    }
                }
            }
        }
        CHECK(taken == 0, "%s: all %ld single-bit errors in the three data lines are refused (%ld taken)",
              primed ? "after a good line" : "on a link that has not yet seen a checksum", trials, taken);
    }

    // every two-bit error in a pong, on a link waiting for that pong
    char good[NANO_LINE_MAX];
    size_t len = seal("PONG:0", good);
    long trials = 0, taken = 0;
    for (size_t a = 0; a + 1 < len * 8 - 8; a++) {
        for (size_t b = a + 1; b < len * 8 - 8; b++) {
            char bad[NANO_LINE_MAX];
            memcpy(bad, good, len);
            bad[a / 8] = (char)(bad[a / 8] ^ (1 << (a % 8)));
            bad[b / 8] = (char)(bad[b / 8] ^ (1 << (b % 8)));
            LinkCore c;
            fresh(&c, true);
            char ping[32];
            lcPingDue(&c, LINK_PING_INTERVAL_MS, ping, sizeof ping);   // outstanding ping 0
            int t = 0;
            feed(&c, bad, len, LINK_PING_INTERVAL_MS + 10, &t);
            trials++;
            if (t != 0) {
                taken++;
            }
        }
    }
    CHECK(taken == 0, "all %ld two-bit errors in PONG:0 are refused (%ld taken)", trials, taken);

    // the hub only takes upper-case hex, which is what link_hex4 writes
    char lower[NANO_LINE_MAX];
    size_t l2 = seal(EXAMPLES[0][0], lower);
    for (size_t i = l2 - 6; i < l2 - 2; i++) {
        if (lower[i] >= 'A' && lower[i] <= 'F') {
            lower[i] = (char)(lower[i] - 'A' + 'a');
        }
    }
    LinkCore c;
    fresh(&c, true);
    CHECK(feed(&c, lower, l2, 2, NULL) == OUT_REJECTED, "the same line with lower-case hex is refused");
}

int main(void) {
    test_crc_and_hex();
    test_seal_examples();
    test_hub_takes_nano_frames();
    test_ping_round_trip();
    test_corruption_refused();
    TEST_FINISH();
}
