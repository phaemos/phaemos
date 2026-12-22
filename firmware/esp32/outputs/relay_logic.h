// relay_logic.h - the relay driver's pin rule and restore plan with no Arduino types, so the host
// test in test_host/ checks the same decisions relay.cpp makes.
#pragma once

#include <stdint.h>

// GPIO14 is relay 3 only in the present-board image and only once the board has been recognised.
// on the revised board it is the sensor supply switch, so it is never driven before that.
inline bool relayPinAllowed(uint8_t pin, bool gpio14Allowed) {
    return pin != 14 || gpio14Allowed;
}

// the channels relayRestore switches on for a saved mask: bit n for relay n+1, only the four relay
// bits and never a channel whose pin may not be driven yet.
inline uint8_t relayRestorePlan(uint8_t mask, const uint8_t pins[4], bool gpio14Allowed) {
    uint8_t plan = 0;
    for (uint8_t i = 0; i < 4; i++) {
        if ((mask & (1u << i)) && relayPinAllowed(pins[i], gpio14Allowed)) plan |= (uint8_t)(1u << i);
    }
    return plan;
}
