#pragma once
// nano_logic.h - small pieces of the sketch's decision logic, free of any Arduino header
//
// kept apart from the sketch, like linkframe.h, so the same code is compiled into the firmware and
// into the host tests in ../test_host.  every type has a fixed width: on the AVR an int is 16 bits
// and an unsigned long 32, so fixed widths make the host build do the same arithmetic as the board.

#include <stdbool.h>
#include <stdint.h>

// ---- water ---------------------------------------------------------------------------------------

// raw FC-28 reading below which the soil counts as wet.  see isWaterDetected in sensors.h for why 500.
#define NANO_WATER_THRESHOLD 500

static inline bool nano_water_detected(int16_t moisture) {
    return moisture < NANO_WATER_THRESHOLD;
}

// ---- uptime --------------------------------------------------------------------------------------

// whole seconds since boot.  millis() wraps after 49.7 days, so the seconds are accumulated from the
// elapsed time on every call and keep counting.  each call comes far sooner than the wrap, so the
// unsigned subtraction is always right.
typedef struct {
    uint32_t s;        // whole seconds
    uint32_t rem_ms;   // milliseconds not yet counted as a second
    uint32_t last_ms;  // millis() at the previous call
} NanoUptime;

static inline void nano_uptime_update(NanoUptime *u, uint32_t now_ms) {
    u->rem_ms += now_ms - u->last_ms;
    u->last_ms = now_ms;
    while (u->rem_ms >= 1000UL) {
        u->rem_ms -= 1000UL;
        u->s++;
    }
}

// ---- ping ----------------------------------------------------------------------------------------

// true when the len bytes at s are a ping: exactly "PING:", then one to five digits that make a
// number up to 65535, then at most one CR.  *n gets the number.  anything else is refused.
static inline bool nano_parse_ping(const char *s, uint8_t len, uint16_t *n) {
    static const char word[] = "PING:";
    if (len > 0 && s[len - 1] == '\r') {
        len--;
    }
    if (len < 6 || len > 10) {
        return false;
    }
    for (uint8_t i = 0; i < 5; i++) {
        if (s[i] != word[i]) {
            return false;
        }
    }
    uint32_t value = 0;
    for (uint8_t i = 5; i < len; i++) {
        if (s[i] < '0' || s[i] > '9') {
            return false;
        }
        value = value * 10 + (uint32_t)(s[i] - '0');
    }
    if (value > 65535UL) {
        return false;
    }
    *n = (uint16_t)value;
    return true;
}
