// serial_poll.h - one poll of a satellite link as a template over the port, so the firmware passes
// an Arduino Stream and the host test in test_host/ passes a scripted port with the same calls.
#pragma once

#include <stdint.h>
#include <string.h>

#include "link_protocol.h"

// read at most this many bytes per call so a chatty link cannot hold the loop. the UART
// buffer keeps the rest for the next pass.
#define POLL_MAX_BYTES 256

// moves the bytes that have arrived into the parser, never waiting for a line end, then sends a
// ping when one is due. Port needs available(), read() (-1 when empty) and write(const uint8_t*, size_t).
template <typename Port>
void linkPollPort(LinkCore* link, Port& port, uint32_t nowMs) {
    for (int n = 0; n < POLL_MAX_BYTES && port.available() > 0; n++) {
        int c = port.read();
        if (c < 0) break;
        lcFeedByte(link, (uint8_t)c, nowMs);
    }

    // the request is about ten bytes and the UART FIFO holds 128, so writing it cannot block.
    char ping[16];
    if (lcPingDue(link, nowMs, ping, sizeof ping)) {
        port.write((const uint8_t*)ping, strlen(ping));
    }
}
