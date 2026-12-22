// include Arduino.h explicitly because this is a .cpp file - the Arduino
// build system injects it automatically only in .ino files.
#include <Arduino.h>

#include "../config.h"
#include "buzzer.h"
#include "buzzer_steps.h"

#define BUZZER_FREQ_HZ 2000

void initBuzzer() {
    // set the pin mode here rather than in the sketch so the buzzer module
    // owns its own initialisation and setup() stays uncluttered.
    pinMode(BUZZER_PIN, OUTPUT);
    // ensure the pin starts LOW so the buzzer does not emit noise during
    // the rest of the boot sequence before any pattern is played.
    digitalWrite(BUZZER_PIN, LOW);
}

void beep(uint16_t ms) {
    // 2 kHz cuts through ambient noise without being painfully shrill in an
    // enclosed cabinet. the NPN stage energises on HIGH so tone() drives it directly.
    tone(BUZZER_PIN, BUZZER_FREQ_HZ);
    delay(ms);
    noTone(BUZZER_PIN);
    digitalWrite(BUZZER_PIN, LOW);
}

// the steps and the rules for cutting in live in buzzer_steps.cpp, where the host test reaches them.
// this file only turns each action into a pin change.
static BuzzerSequencer s_seq = { nullptr, 0, 0, PATTERN_NORMAL };

bool beepPattern(BuzzerPattern p) {
    bool cut = false;
    if (!bsStart(&s_seq, p, millis(), &cut)) return false;
    if (cut) noTone(BUZZER_PIN);
    tone(BUZZER_PIN, BUZZER_FREQ_HZ);
    return true;
}

void buzzerUpdate() {
    switch (bsUpdate(&s_seq, millis())) {
        case BUZZ_TONE:
            tone(BUZZER_PIN, BUZZER_FREQ_HZ);
            break;
        case BUZZ_SILENCE:
            noTone(BUZZER_PIN);
            break;
        case BUZZ_STOP:
            // pattern finished - release the pin and go idle.
            noTone(BUZZER_PIN);
            digitalWrite(BUZZER_PIN, LOW);
            break;
        default:
            break;
    }
}
