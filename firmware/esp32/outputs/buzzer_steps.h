// buzzer_steps.h - the buzzer's pattern player as a plain state machine with no Arduino types, so
// the host test in test_host/ drives the same steps buzzer.cpp plays. buzzer.cpp turns each action
// into tone() and noTone() calls.
#pragma once

#include <stdint.h>

#include "buzzer.h"

// what the pin has to do after a call
enum BuzzerAction : uint8_t {
    BUZZ_NONE,      // nothing changes
    BUZZ_TONE,      // start the tone (an even step)
    BUZZ_SILENCE,   // stop the tone for a gap (an odd step)
    BUZZ_STOP       // the pattern has ended: stop the tone and hold the pin low
};

struct BuzzerSequencer {
    const uint16_t* steps;      // the pattern playing, nullptr when idle
    uint8_t         index;
    uint32_t        stepStart;
    BuzzerPattern   playing;
};

void bsInit(BuzzerSequencer* s);

// the step table of a pattern: alternating tone and silence lengths in milliseconds, starting with a
// tone and ended by a zero. nullptr for an unknown pattern.
const uint16_t* bsSteps(BuzzerPattern p);

// starts pattern p at nowMs. false when it was dropped: an unknown pattern or any request while a
// pattern plays except CRITICAL cutting in on a lesser one. *cut is set when a playing pattern was
// cut short. on true the first step is a tone.
bool bsStart(BuzzerSequencer* s, BuzzerPattern p, uint32_t nowMs, bool* cut);

// advances at most one step. the time is measured as an unsigned difference, so a millis() rollover
// in the middle of a step changes nothing.
BuzzerAction bsUpdate(BuzzerSequencer* s, uint32_t nowMs);

bool bsPlaying(const BuzzerSequencer* s);
