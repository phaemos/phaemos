// test_logic.cpp - host test for the Nano's water threshold, ping parser and uptime counter
//
// covers: nano_water_detected at and around the 500 threshold and nano_parse_ping on every shape
// of line the hub or a noisy link can produce.  it also covers nano_uptime_update counting whole
// seconds across the 32 bit millis() wrap after 49.7 days.  the functions are the ones nano_node.ino and
// sensors.cpp call, from ../nano_node/nano_logic.h.
//
// build and run from this folder:
//   c++ -std=c++17 -Wall -Wextra -Werror -I../nano_node test_logic.cpp -o "${TMPDIR:-/tmp}/nano_test_logic" && "${TMPDIR:-/tmp}/nano_test_logic"
// the same with the address and undefined behaviour checkers:
//   c++ -std=c++17 -g -Wall -Wextra -Werror -fsanitize=address,undefined -fno-sanitize-recover=all -I../nano_node test_logic.cpp -o "${TMPDIR:-/tmp}/nano_test_logic_san" && "${TMPDIR:-/tmp}/nano_test_logic_san"

#include <stdint.h>

#include "nano_logic.h"
#include "test_common.h"

// runs the parser on a C string and reports whether it was taken and the number it gave.
static bool ping(const char *s, uint16_t *n) {
    *n = 0xBEEF;   // a value the parser never writes on a refusal
    return nano_parse_ping(s, (uint8_t)strlen(s), n);
}

static void test_water(void) {
    CHECK(nano_water_detected(0), "0 counts is wet");
    CHECK(nano_water_detected(499), "499 counts is wet (just under the threshold)");
    CHECK(!nano_water_detected(500), "500 counts is dry (the threshold itself)");
    CHECK(!nano_water_detected(501), "501 counts is dry");
    CHECK(!nano_water_detected(1023), "1023 counts, the top of the 10 bit ADC and an unplugged probe, is dry");
}

static void test_ping(void) {
    uint16_t n;

    // what the hub sends: "PING:%u\n".  the newline never reaches the parser.
    CHECK(ping("PING:1234", &n) && n == 1234, "PING:1234 gives 1234 (got %u)", n);
    CHECK(ping("PING:1234\r", &n) && n == 1234, "one trailing CR is allowed");
    CHECK(ping("PING:0", &n) && n == 0, "PING:0, the hub's first ping, gives 0");
    CHECK(ping("PING:65535", &n) && n == 65535, "PING:65535, the largest, is taken");
    CHECK(ping("PING:65535\r", &n) && n == 65535, "PING:65535 with a CR is taken (11 bytes)");
    CHECK(ping("PING:00007", &n) && n == 7, "leading zeros up to five digits are taken");

    CHECK(!ping("PING:65536", &n) && n == 0xBEEF, "65536 is refused and n is left alone");
    CHECK(!ping("PING:99999", &n), "99999 is refused");
    CHECK(!ping("PING:", &n), "no digits is refused");
    CHECK(!ping("PING:\r", &n), "no digits with a CR is refused");
    CHECK(!ping("PING:123456", &n), "six digits is refused");
    CHECK(!ping("PING:000001", &n), "six digits is refused even when the value is small");
    CHECK(!ping("PING:12a", &n), "a letter among the digits is refused");
    CHECK(!ping("PING:-1", &n), "a sign is refused");
    CHECK(!ping("PING:+1", &n), "a plus sign is refused");
    CHECK(!ping("PING: 1", &n), "a space after the colon is refused");
    CHECK(!ping("PING:1 ", &n), "a trailing space is refused");
    CHECK(!ping(" PING:1", &n), "a leading space is refused");
    CHECK(!ping("PING:1\r\r", &n), "two CRs are refused");
    CHECK(!ping("ping:1", &n), "lower case is refused");
    CHECK(!ping("PONG:1", &n), "a pong is not a ping");
    CHECK(!ping("PINGX1", &n), "the colon is required");
    CHECK(!ping("", &n), "an empty line is refused");
    CHECK(!ping("\r", &n), "a bare CR is refused");

    // a zero byte from a framing error inside the line
    static const char with_nul[] = { 'P', 'I', 'N', 'G', ':', '1', '\0', '2' };
    n = 0xBEEF;
    CHECK(!nano_parse_ping(with_nul, sizeof with_nul, &n) && n == 0xBEEF,
          "a zero byte among the digits is refused");

    // the longest line pollSerial can hand over is 12 bytes (RX_MAX)
    static const char twelve[] = { 'P', 'I', 'N', 'G', ':', '1', '2', '3', '4', '5', '\r', '\r' };
    CHECK(!nano_parse_ping(twelve, sizeof twelve, &n), "12 bytes ending in two CRs is refused");

    // every value round trips through the decimal text the hub sends
    int bad = 0;
    for (uint32_t v = 0; v <= 65535U; v++) {
        char buf[16];
        snprintf(buf, sizeof buf, "PING:%u", (unsigned)v);
        if (!ping(buf, &n) || n != v) {
            bad++;
        }
    }
    CHECK(bad == 0, "every ping from 0 to 65535 is parsed to its own number (%d wrong)", bad);
}

static void test_uptime(void) {
    NanoUptime u;

    // setup() starts the counter at the millis() it sees, which is not zero after the start-up
    u = (NanoUptime){0, 0, 0};
    u.last_ms = 1234;
    nano_uptime_update(&u, 1234);
    CHECK(u.s == 0, "no time since setup is 0 s");
    nano_uptime_update(&u, 2233);
    CHECK(u.s == 0, "999 ms after setup is 0 s");
    nano_uptime_update(&u, 2234);
    CHECK(u.s == 1, "1000 ms after setup is 1 s");

    // uneven steps keep the remainder
    u = (NanoUptime){0, 0, 0};
    nano_uptime_update(&u, 700);
    nano_uptime_update(&u, 1400);
    CHECK(u.s == 1 && u.rem_ms == 400, "700 then 1400 ms is 1 s with 400 ms over (got %lu s, %lu ms)",
          (unsigned long)u.s, (unsigned long)u.rem_ms);
    nano_uptime_update(&u, 2100);
    CHECK(u.s == 2, "and 2100 ms is 2 s");

    // the 2 s report cadence for a day adds up without drift
    u = (NanoUptime){0, 0, 0};
    uint32_t t = 0;
    for (uint32_t i = 0; i < 43200U; i++) {
        t += 2000U;
        nano_uptime_update(&u, t);
    }
    CHECK(u.s == 86400U, "43200 reports 2 s apart are 86400 s (got %lu)", (unsigned long)u.s);

    // a step straddling the wrap: 255 ms before it to 744 ms after it is 1000 ms
    u = (NanoUptime){0, 0, 0xFFFFFF00U};
    nano_uptime_update(&u, 0xFFFFFFFFU);
    CHECK(u.s == 0, "255 ms before the wrap is 0 s");
    nano_uptime_update(&u, 0x000002E8U);
    CHECK(u.s == 1 && u.rem_ms == 0, "a step across the wrap adds 1000 ms: 1 s (got %lu s, %lu ms)",
          (unsigned long)u.s, (unsigned long)u.rem_ms);

    // walk the whole 49.7 days and past the wrap in steps of 1000 s
    u = (NanoUptime){0, 0, 0};
    t = 0;
    while (t < 4294000000U) {
        t += 1000000U;
        nano_uptime_update(&u, t);
    }
    CHECK(u.s == 4294000U, "4294000 s just before the wrap (got %lu)", (unsigned long)u.s);
    t += 1000000U;   // 4295000000 wraps to 32704
    nano_uptime_update(&u, t);
    CHECK(t == 32704U, "the simulated millis() has wrapped (now %lu)", (unsigned long)t);
    CHECK(u.s == 4295000U, "seconds carry on across the wrap (4295000, got %lu)", (unsigned long)u.s);

    // twenty wraps in steps of one minute
    u = (NanoUptime){0, 0, 0};
    for (uint64_t i = 1; i <= 1433000U; i++) {
        nano_uptime_update(&u, (uint32_t)(i * 60000U));
    }
    CHECK(u.s == 1433000UL * 60UL, "twenty wraps give %lu s (got %lu)", 1433000UL * 60UL,
          (unsigned long)u.s);

    // the longest gap the counter can see is 2^32 - 1 ms
    u = (NanoUptime){0, 0, 12345U};
    nano_uptime_update(&u, 12344U);
    CHECK(u.s == 4294967U && u.rem_ms == 295U, "a gap of 2^32 - 1 ms is 4294967 s and 295 ms (got %lu s)",
          (unsigned long)u.s);
}

int main(void) {
    test_water();
    test_ping();
    test_uptime();
    TEST_FINISH();
}
