#include "buzzer_steps.h"

// a table keeps the timing out of the loop so beepPattern never has to wait.
static const uint16_t STEPS_NORMAL[]   = { 100, 0 };
static const uint16_t STEPS_WARNING[]  = { 200, 150, 200, 0 };
static const uint16_t STEPS_CRITICAL[] = { 100, 80, 100, 80, 100, 300, 100, 80, 100, 80, 100, 0 };

void bsInit(BuzzerSequencer* s) {
    s->steps     = nullptr;
    s->index     = 0;
    s->stepStart = 0;
    s->playing   = PATTERN_NORMAL;
}

const uint16_t* bsSteps(BuzzerPattern p) {
    switch (p) {
        case PATTERN_NORMAL:   return STEPS_NORMAL;
        case PATTERN_WARNING:  return STEPS_WARNING;
        case PATTERN_CRITICAL: return STEPS_CRITICAL;
        default:
            // nothing for an unknown pattern rather than an assert, so a stale enum value cannot
            // crash the firmware.
            return nullptr;
    }
}

bool bsStart(BuzzerSequencer* s, BuzzerPattern p, uint32_t nowMs, bool* cut) {
    *cut = false;
    const uint16_t* steps = bsSteps(p);
    if (steps == nullptr) return false;

    if (s->steps != nullptr) {
        // drop the request while a pattern plays, so a repeating alert cannot restart itself on
        // every pass. only a critical request cuts in on a lesser pattern.
        if (!(p == PATTERN_CRITICAL && s->playing != PATTERN_CRITICAL)) return false;
        *cut = true;
    }

    s->steps     = steps;
    s->playing   = p;
    s->index     = 0;
    s->stepStart = nowMs;
    return true;
}

BuzzerAction bsUpdate(BuzzerSequencer* s, uint32_t nowMs) {
    if (s->steps == nullptr) return BUZZ_NONE;
    if (nowMs - s->stepStart < s->steps[s->index]) return BUZZ_NONE;

    s->index++;
    if (s->steps[s->index] == 0) {
        s->steps = nullptr;
        return BUZZ_STOP;
    }
    s->stepStart = nowMs;
    // even indexes are tones and odd indexes are gaps.
    return (s->index & 1) == 0 ? BUZZ_TONE : BUZZ_SILENCE;
}

bool bsPlaying(const BuzzerSequencer* s) {
    return s->steps != nullptr;
}
