// test_analog.cpp - host test for the arithmetic of the hub's analogue reads: the MQ-2 level and its
// warm-up gating (sensors/analog_checks.h, called by readMQ2), the microphone's sampling window
// (sensors/mic_window.h, called by readMAX4466), the 12 V input divider with its averaging
// (sensors/analog_checks.h, called by readInputVoltage) and the supply and microphone bands for a
// reading that is not a number. gasJudge itself is covered in
// test_health.cpp. a scripted clock and scripted samples stand in for millis() and the ADC: what is
// proved is the arithmetic and the timing rules, not the ADC or the sensors.
//
// build and run from this folder:
//   c++ -std=c++17 -Wall -Wextra -I.. test_analog.cpp ../sensors/health.cpp -o "${TMPDIR:-/tmp}/test_analog" && "${TMPDIR:-/tmp}/test_analog"
//   c++ -std=c++17 -g -fsanitize=address,undefined -fno-sanitize-recover=all -Wall -Wextra -I.. test_analog.cpp ../sensors/health.cpp -o "${TMPDIR:-/tmp}/test_analog_san" && "${TMPDIR:-/tmp}/test_analog_san"

#include <cmath>
#include <cstdint>
#include <cstdio>
#include <vector>

#include "../config.h"
#include "../sensors/analog_checks.h"
#include "../sensors/mic_window.h"

static int g_checks = 0;
static int g_failed = 0;

#define CHECK(cond)                                                          \
    do {                                                                     \
        g_checks++;                                                          \
        if (!(cond)) {                                                       \
            g_failed++;                                                      \
            std::printf("FAIL line %d: %s\n", __LINE__, #cond);              \
        }                                                                    \
    } while (0)

static bool near(float a, float b, float tol = 0.001f) {
    return std::fabs(a - b) <= tol;
}

// the core's map() as it is written in the pinned arduino-esp32 WMath.cpp, kept here as an
// independent model of what readMQ2 did before the arithmetic moved to analog_checks.h.
static long coreMap(long x, long in_min, long in_max, long out_min, long out_max) {
    const long run = in_max - in_min;
    if (run == 0) return -1;
    const long rise = out_max - out_min;
    const long delta = x - in_min;
    return (delta * rise) / run + out_min;
}

// ─── MQ-2 ────────────────────────────────────────────────────────────────────

static void testMq2Level() {
    CHECK(mq2LevelFromCounts(0) == 0);
    CHECK(mq2LevelFromCounts(4095) == 1023);
    CHECK(mq2LevelFromCounts(4094) == 1022);    // truncates and does not round
    CHECK(mq2LevelFromCounts(2048) == 511);
    CHECK(mq2LevelFromCounts(4) == 0);
    CHECK(mq2LevelFromCounts(5) == 1);
    // every reading the ADC can give matches the core's map() and the scale never runs backwards
    bool same = true, monotonic = true;
    for (int raw = 0; raw <= 4095; raw++) {
        if (mq2LevelFromCounts(raw) != coreMap(raw, 0, 4095, 0, 1023)) same = false;
        if (raw > 0 && mq2LevelFromCounts(raw) < mq2LevelFromCounts(raw - 1)) monotonic = false;
    }
    CHECK(same);
    CHECK(monotonic);
}

static void testMq2Warmup() {
    bool done = false;
    // warming up from power-on until MQ2_WARMUP_MS
    CHECK(mq2WarmupStep(&done, 0));
    CHECK(mq2WarmupStep(&done, MQ2_WARMUP_MS - 1));
    CHECK(!done);
    CHECK(!mq2WarmupStep(&done, MQ2_WARMUP_MS));
    CHECK(done);
    // latched: millis() rolling over after about 49 days does not start the warm-up again
    CHECK(!mq2WarmupStep(&done, 0));
    CHECK(!mq2WarmupStep(&done, 1000));
    // a warm reset after the warm-up passes the latch in already set (initMQ2(true))
    bool warm = true;
    CHECK(!mq2WarmupStep(&warm, 0));
    // a call that comes late still ends it
    bool late = false;
    CHECK(!mq2WarmupStep(&late, 0xFFFFFFF0u));
    CHECK(late);
}

static void testMq2Pass() {
    // while warming up: the level is reported, nothing alarms and no fault is named, whatever the
    // two paths say
    const int raws[] = { 0, 10, 300, GAS_ANALOGUE_ALARM_COUNTS, 4095 };
    for (int raw : raws) {
        for (int dl = 0; dl < 2; dl++) {
            Mq2Pass p = mq2Pass(raw, dl != 0, true);
            CHECK(!p.alert && !p.fault && !p.disagree);
            CHECK(p.level == (float)mq2LevelFromCounts(raw));
        }
    }
    // after the warm-up the judgement is gasJudge's, field for field
    for (int raw = 0; raw <= 4095; raw += 7) {
        for (int dl = 0; dl < 2; dl++) {
            Mq2Pass p = mq2Pass(raw, dl != 0, false);
            GasJudgement g = gasJudge(raw, dl != 0);
            CHECK(p.alert == g.alarm && p.fault == g.fault && p.disagree == g.disagree);
            CHECK(p.level == (float)mq2LevelFromCounts(raw));
        }
    }
    // the cases by name: clean air, an analogue alarm, a digital alarm in clean air (raised and
    // named as a disagreement) and a dead module (a fault and no alarm, whatever the digital line)
    Mq2Pass p = mq2Pass(300, false, false);
    CHECK(!p.alert && !p.fault && !p.disagree);
    p = mq2Pass(GAS_ANALOGUE_ALARM_COUNTS, false, false);
    CHECK(p.alert && !p.fault);
    p = mq2Pass(MQ2_CLEAN_AIR_MAX_COUNTS, true, false);
    CHECK(p.alert && p.disagree);
    p = mq2Pass(0, true, false);
    CHECK(!p.alert && p.fault);
}

// ─── microphone window ───────────────────────────────────────────────────────

// a clock that returns a scripted time on each call. once the script runs out it keeps adding step.
struct ScriptClock {
    std::vector<uint32_t> times;
    size_t i = 0;
    uint32_t step = 1;
    uint32_t last = 0;
    uint32_t calls = 0;
    uint32_t operator()() {
        calls++;
        if (i < times.size()) last = times[i++];
        else last += step;
        return last;
    }
};

// samples from a list, cycling
struct ScriptAdc {
    std::vector<int> values;
    size_t i = 0;
    uint32_t calls = 0;
    int operator()() {
        calls++;
        int v = values[i % values.size()];
        i++;
        return v;
    }
};

static void testMicWindow() {
    // a sine-like swing around half supply: peak to peak and the DC level
    ScriptClock clk;
    clk.times = { 1000 };
    ScriptAdc adc;
    adc.values = { 2048, 2500, 2048, 1600 };
    MicWindow w = micSampleWindow([&] { return clk(); }, [&] { return adc(); });
    // one clock read for the start, then one per sample until 20 ms have passed
    CHECK(adc.calls == 20);
    CHECK(w.n == 20);
    CHECK(near(micSwing(w), 900.0f));
    CHECK(near(micMean(w), 2049.0f));

    // a quiet room from a working module: no swing, the mean at half supply
    clk = ScriptClock();
    adc = ScriptAdc();
    adc.values = { 2050 };
    w = micSampleWindow([&] { return clk(); }, [&] { return adc(); });
    CHECK(micSwing(w) == 0.0f);
    CHECK(near(micMean(w), 2050.0f));
    CHECK(micState(micMean(w)) == HS_OK);

    // an unplugged module reads 0 V
    clk = ScriptClock();
    adc = ScriptAdc();
    adc.values = { 0 };
    w = micSampleWindow([&] { return clk(); }, [&] { return adc(); });
    CHECK(micSwing(w) == 0.0f && micMean(w) == 0.0f);
    CHECK(micState(micMean(w)) == HS_UNPLUGGED);

    // the full ADC range
    clk = ScriptClock();
    adc = ScriptAdc();
    adc.values = { 0, 4095 };
    w = micSampleWindow([&] { return clk(); }, [&] { return adc(); });
    CHECK(micSwing(w) == 4095.0f);
}

static void testMicWindowStalled() {
    // a task switch holds the loop past the whole window between the start and the first check.
    // the window still holds a sample, so the swing is never negative and a working module is not
    // reported as unplugged for a mean of zero
    ScriptClock clk;
    clk.times = { 5000, 5025 };
    ScriptAdc adc;
    adc.values = { 2051 };
    MicWindow w = micSampleWindow([&] { return clk(); }, [&] { return adc(); });
    CHECK(w.n == 1);
    CHECK(micSwing(w) == 0.0f);
    CHECK(near(micMean(w), 2051.0f));
    CHECK(micState(micMean(w)) == HS_OK);
}

static void testMicWindowEmpty() {
    // an empty window (never built by micSampleWindow) has no swing and no mean
    MicWindow w = { 4095, 0, 0, 0 };
    CHECK(micSwing(w) == 0.0f);
    CHECK(micMean(w) == 0.0f);
}

static void testMicWindowRollover() {
    // a window that starts 5 ms before millis() wraps still lasts 20 ms
    ScriptClock clk;
    clk.times = { 0xFFFFFFFBu };
    ScriptAdc adc;
    adc.values = { 2000, 2100 };
    MicWindow w = micSampleWindow([&] { return clk(); }, [&] { return adc(); });
    CHECK(w.n == 20);
    CHECK(near(micSwing(w), 100.0f));
    // a slow ADC (5 ms a sample) gives four samples in the window
    clk = ScriptClock();
    clk.step = 5;
    adc = ScriptAdc();
    adc.values = { 2048 };
    w = micSampleWindow([&] { return clk(); }, [&] { return adc(); });
    CHECK(w.n == 4);
    // the window length is a parameter: 1 ms gives one sample per millisecond tick
    clk = ScriptClock();
    adc = ScriptAdc();
    adc.values = { 2048 };
    w = micSampleWindow([&] { return clk(); }, [&] { return adc(); }, 1);
    CHECK(w.n == 1);
}

static void testMicSumBounded() {
    // the sum is 32 bits. a 20 ms window at the ADC's fastest rate is far under the 1048833 samples
    // of 4095 it would take to wrap: a window of 100000 full-scale samples keeps an exact mean
    ScriptClock clk;
    clk.times.push_back(0);
    for (int k = 0; k < 99999; k++) clk.times.push_back(0);
    clk.step = 20;
    ScriptAdc adc;
    adc.values = { 4095 };
    MicWindow w = micSampleWindow([&] { return clk(); }, [&] { return adc(); });
    CHECK(w.n == 100000);
    CHECK(near(micMean(w), 4095.0f));
    // an output stuck at the top rail has no swing: it must never read as sound
    CHECK(micSwing(w) == 0.0f);
    CHECK(micState(micMean(w)) == HS_OUT_OF_RANGE);
}

// ─── a reading that is not a number ──────────────────────────────────────────

// the two band tests as they were written before, kept as an independent model: the firmware must
// give the same answer for every number and differ only where they read NaN as healthy
static HealthState bandMicState(float m) {
    if (m <= MIC_UNPLUGGED_MAX_COUNTS) return HS_UNPLUGGED;
    if (m >= MIC_RAIL_MIN_COUNTS) return HS_OUT_OF_RANGE;
    return HS_OK;
}

static HealthState bandSupplyState(float v) {
    return (v < SUPPLY_MIN_V || v > SUPPLY_MAX_V) ? HS_OUT_OF_RANGE : HS_OK;
}

static void testNotANumber() {
    // NaN fails every comparison. a read that one day reports NAN for "no value", the way the other
    // readings do, must fail closed: never a healthy supply and never a working microphone
    CHECK(supplyState(NAN) == HS_OUT_OF_RANGE);
    CHECK(supplyState(-NAN) == HS_OUT_OF_RANGE);
    CHECK(micState(NAN) == HS_UNPLUGGED);
    CHECK(micState(-NAN) == HS_UNPLUGGED);
    // every number keeps its old answer: the supply in millivolt steps from -1 V to 40 V and the
    // microphone mean in quarter counts below zero to past full scale, the infinities too
    bool sameSupply = true, sameMic = true;
    for (int mv = -1000; mv <= 40000; mv++) {
        float v = (float)mv / 1000.0f;
        if (supplyState(v) != bandSupplyState(v)) sameSupply = false;
    }
    for (int q = -400; q <= 20000; q++) {
        float m = (float)q / 4.0f;
        if (micState(m) != bandMicState(m)) sameMic = false;
    }
    const float ends[] = { INFINITY, -INFINITY, SUPPLY_MIN_V, SUPPLY_MAX_V,
                           (float)MIC_UNPLUGGED_MAX_COUNTS, (float)MIC_RAIL_MIN_COUNTS };
    for (float e : ends) {
        if (supplyState(e) != bandSupplyState(e)) sameSupply = false;
        if (micState(e) != bandMicState(e)) sameMic = false;
    }
    CHECK(sameSupply);
    CHECK(sameMic);
}

// ─── 12 V input ──────────────────────────────────────────────────────────────

static void testInputVoltage() {
    // the divider is 100 kohm over 10 kohm, a factor of 11
    CHECK(INPUT_DIVIDER_TOP_OHM == 100000 && INPUT_DIVIDER_BOTTOM_OHM == 10000);
    // eight reads of 1050 mV at the pin: 11.55 V at the input
    CHECK(near(inputVoltsFromMilliVoltSum(8 * 1050, INPUT_VOLTAGE_SAMPLES), 11.55f));
    CHECK(INPUT_VOLTAGE_SAMPLES == 8);
    // the mean of uneven reads and not the last one
    CHECK(near(inputVoltsFromMilliVoltSum(1000 + 1100, 2), 11.55f));
    // the ends of the supply band through the whole path
    CHECK(supplyState(inputVoltsFromMilliVoltSum(8 * 1000, 8)) == HS_OK);           // 11.0 V
    CHECK(supplyState(inputVoltsFromMilliVoltSum(8 * 819, 8)) == HS_OK);            // 9.009 V
    CHECK(supplyState(inputVoltsFromMilliVoltSum(8 * 818, 8)) == HS_OUT_OF_RANGE);  // 8.998 V
    CHECK(supplyState(inputVoltsFromMilliVoltSum(8 * 1363, 8)) == HS_OK);           // 14.993 V
    CHECK(supplyState(inputVoltsFromMilliVoltSum(8 * 1364, 8)) == HS_OUT_OF_RANGE); // 15.004 V
    // no input at all
    CHECK(inputVoltsFromMilliVoltSum(0, 8) == 0.0f);
    CHECK(supplyState(inputVoltsFromMilliVoltSum(0, 8)) == HS_OUT_OF_RANGE);
    // no reads gives 0 V and never a division by zero
    CHECK(inputVoltsFromMilliVoltSum(5000, 0) == 0.0f);
    // the largest a pin can read (about 3.1 V at 11 dB) summed eight times
    CHECK(near(inputVoltsFromMilliVoltSum(8 * 3100, 8), 34.1f, 0.01f));
}

int main() {
    testMq2Level();
    testMq2Warmup();
    testMq2Pass();
    testMicWindow();
    testMicWindowStalled();
    testMicWindowEmpty();
    testMicWindowRollover();
    testMicSumBounded();
    testInputVoltage();
    testNotANumber();
    std::printf("%d checks, %d failed\n", g_checks, g_failed);
    return g_failed ? 1 : 0;
}
