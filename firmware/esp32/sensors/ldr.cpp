// include config.h to get LDR_V2_PIN and MAX4466_PIN so the GPIO numbers
// live in one place and are not scattered through sensor implementation files.
#include "../config.h"
#include "ldr.h"
#include "mic_window.h"
#include <Arduino.h>

float readLDR() {
    // read LDR_V2_PIN (GPIO33) which is ADC1_CH5 on the ESP32.
    // the ESP32 ADC returns 0-4095 for a 12-bit read; keep that scale
    // so the backend can apply its own lux calibration curve.
    return (float)analogRead(LDR_V2_PIN);
}

float readMAX4466(float* meanCounts) {
    // read MAX4466_PIN (GPIO32) which is ADC1_CH4.
    // the MAX4466 output swings around Vcc/2, so one sample is meaningless on
    // its own. track the peak-to-peak swing over 20 ms instead, which spans a
    // full cycle down to 50 Hz and rises with loudness. the window is in mic_window.h.
    MicWindow w = micSampleWindow([]() { return (uint32_t)millis(); },
                                  []() { return (int)analogRead(MAX4466_PIN); });
    // the mean is the DC level, which tells a working module (near half supply) from an
    // unplugged one (0 V) when the room is quiet.
    if (meanCounts) *meanCounts = micMean(w);
    return micSwing(w);
}
