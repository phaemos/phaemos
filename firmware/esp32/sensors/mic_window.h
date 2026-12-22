// mic_window.h - the microphone's sampling window with no Arduino types. readMAX4466 passes the
// real clock and ADC in. the host test in test_host/ passes a scripted clock and scripted samples.
#pragma once

#include <stdint.h>

// 20 ms spans a full cycle down to 50 Hz.
#define MIC_WINDOW_MS 20

struct MicWindow {
    int      lo;
    int      hi;
    uint32_t sum;
    uint32_t n;
};

// the peak-to-peak swing in ADC counts. zero for an empty window.
inline float micSwing(const MicWindow& w) {
    return w.n ? (float)(w.hi - w.lo) : 0.0f;
}

// the mean ADC count, which is the DC level. zero for an empty window.
inline float micMean(const MicWindow& w) {
    return w.n ? (float)w.sum / (float)w.n : 0.0f;
}

// samples until windowMs has passed since the first clock read. the first sample is always taken,
// so a task switch that holds the loop past the whole window between the clock read and the first
// check still gives a reading and not an empty window. the time is an unsigned difference, so a
// millis() rollover inside the window changes nothing.
template <typename NowFn, typename SampleFn>
MicWindow micSampleWindow(NowFn nowMs, SampleFn sample, uint32_t windowMs = MIC_WINDOW_MS) {
    MicWindow w = { 4095, 0, 0, 0 };
    uint32_t start = nowMs();
    do {
        int v = sample();
        if (v < w.lo) w.lo = v;
        if (v > w.hi) w.hi = v;
        w.sum += (uint32_t)v;
        w.n++;
    } while ((uint32_t)(nowMs() - start) < windowMs);
    return w;
}
