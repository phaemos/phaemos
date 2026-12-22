// strip_cap.h - the current cap on the status strip as plain arithmetic. header only and free of
// Arduino types, so the host test in test_host/ checks the same sums setStripColour makes.
#pragma once

#include <stdint.h>

#include "../config.h"

struct StripColour {
    uint8_t r, g, b;
};

// the estimated draw of the whole strip in milliamps. each channel scales linearly with its level
// and every pixel has a small idle draw.
inline uint32_t stripDrawMa(uint32_t pixels, uint8_t r, uint8_t g, uint8_t b,
                            uint32_t idleMaPerLed = STRIP_IDLE_MA_PER_LED,
                            uint32_t maPerChannel = STRIP_MA_PER_CHANNEL) {
    return pixels * idleMaPerLed + pixels * ((uint32_t)r + g + b) * maPerChannel / 255UL;
}

// the colour to send. the supply rail only gives limitMa, so the colour is scaled down (keeping its
// hue) whenever the request would pull more than that.
inline StripColour stripCapColour(uint32_t pixels, uint8_t r, uint8_t g, uint8_t b,
                                  uint32_t limitMa = STRIP_CURRENT_LIMIT_MA,
                                  uint32_t idleMaPerLed = STRIP_IDLE_MA_PER_LED,
                                  uint32_t maPerChannel = STRIP_MA_PER_CHANNEL) {
    uint32_t drawMa = stripDrawMa(pixels, r, g, b, idleMaPerLed, maPerChannel);
    uint32_t idleMa = pixels * idleMaPerLed;
    if (drawMa > limitMa && drawMa > idleMa) {
        uint32_t allowed = (limitMa > idleMa) ? (limitMa - idleMa) : 0;
        uint32_t wanted  = drawMa - idleMa;
        r = (uint8_t)((uint32_t)r * allowed / wanted);
        g = (uint8_t)((uint32_t)g * allowed / wanted);
        b = (uint8_t)((uint32_t)b * allowed / wanted);
    }
    StripColour c = { r, g, b };
    return c;
}
