// analog_checks.h - pure decisions about analogue readings. header only and free of
// Arduino types, so the host test in test_host/ can include it unchanged.
#pragma once

#include <stdint.h>

#include "../config.h"
#include "health.h"

// microphone: judged on the mean of the samples and not on the swing, because a quiet room
// gives a tiny swing from a working module too. only a mean inside the band is ok, so a mean that
// is not a number (both comparisons false) reads as no signal and never as a working module.
inline HealthState micState(float meanCounts) {
    if (meanCounts > MIC_UNPLUGGED_MAX_COUNTS && meanCounts < MIC_RAIL_MIN_COUNTS) return HS_OK;
    if (meanCounts >= MIC_RAIL_MIN_COUNTS) return HS_OUT_OF_RANGE;
    return HS_UNPLUGGED;
}

// the water alarm. without the series resistor any reading under WATER_THRESHOLD raises it,
// zero included, because an unplugged input and a flooded probe cannot be told apart and a
// missed leak is worse than a false one. with the series resistor (HAS_PROBE_SERIES_R) a
// reading at or under PROBE_UNPLUGGED_MAX_COUNTS is an unplugged probe and never an alarm.
// only a real flood (above that and under the threshold) raises it.
inline bool waterAlarm(float counts) {
#if HAS_PROBE_SERIES_R
    return counts > PROBE_UNPLUGGED_MAX_COUNTS && counts < WATER_THRESHOLD;
#else
    return counts < WATER_THRESHOLD;
#endif
}

// the band an unplugged probe reads in
#if HAS_PROBE_SERIES_R
#define MOISTURE_UNPLUGGED_BAND PROBE_UNPLUGGED_MAX_COUNTS
#else
#define MOISTURE_UNPLUGGED_BAND MOISTURE_UNPLUGGED_MAX_COUNTS
#endif

// moisture: only the low end can be a fault. only after MOISTURE_UNPLUGGED_PASSES passes
// in a row, so one dip from a flooded probe is not named. a dry probe reads high on purpose.
// the run length is kept by the caller. this says nothing about the water alarm (see waterAlarm).
inline HealthState moistureState(float counts, uint8_t* lowPasses) {
    if (counts <= MOISTURE_UNPLUGGED_BAND) {
        if (*lowPasses < 255) (*lowPasses)++;
    } else {
        *lowPasses = 0;
    }
    return *lowPasses >= MOISTURE_UNPLUGGED_PASSES ? HS_UNPLUGGED : HS_OK;
}

// MQ-2 after its warm-up: an analogue reading near zero is a fault (a dead 5 V rail or an
// unplugged module) whatever the digital line says. the digital line is pulled up by the board,
// so an unplugged module reads high and would otherwise look like clean air.
inline bool mq2ReadingIsFault(int rawCounts) {
    return rawCounts < MQ2_FAULT_ADC_MAX;
}

// the gas judgement after the warm-up, from both paths. either path raises the alarm: the
// digital output (the module's comparator, set by its potentiometer) or the analogue level over
// GAS_ANALOGUE_ALARM_COUNTS. a reading near zero is a fault and raises nothing. a digital alarm with
// the analogue level inside the clean-air band is a disagreement between the two paths and is
// reported as a fault, while the alarm is still raised (the safe side).
struct GasJudgement {
    bool alarm;
    bool fault;           // the analogue reading is near zero
    bool disagree;        // the digital line alarms but the analogue level reads clean air
    bool digitalAlarm;
    bool analogueAlarm;
};

inline GasJudgement gasJudge(int rawCounts, bool digitalLow) {
    GasJudgement g;
    g.fault = mq2ReadingIsFault(rawCounts);
    g.digitalAlarm = digitalLow && !g.fault;
    g.analogueAlarm = !g.fault && rawCounts >= GAS_ANALOGUE_ALARM_COUNTS;
    g.alarm = g.digitalAlarm || g.analogueAlarm;
    g.disagree = g.digitalAlarm && rawCounts <= MQ2_CLEAN_AIR_MAX_COUNTS;
    return g;
}

// the MQ-2 level in telemetry: the 12-bit ADC reading (0-4095) on the 10-bit scale (0-1023) the
// satellite nodes use. the same integer sum as the core's map(raw, 0, 4095, 0, 1023), which truncates.
inline long mq2LevelFromCounts(int rawCounts) {
    return (long)rawCounts * 1023L / 4095L;
}

// the MQ-2 heater reads as gas until it has warmed. true while it still warms up. the end is
// latched in *done, so a millis() rollover after about 49 days cannot mute the alarm again.
inline bool mq2WarmupStep(bool* done, uint32_t nowMs) {
    if (!*done && nowMs >= MQ2_WARMUP_MS) *done = true;
    return !*done;
}

// one MQ-2 pass: the level for telemetry and the judgement. while the heater warms up nothing
// alarms and no fault or disagreement is named.
struct Mq2Pass {
    float level;
    bool  alert;
    bool  fault;
    bool  disagree;
};

inline Mq2Pass mq2Pass(int rawCounts, bool digitalLow, bool warmingUp) {
    Mq2Pass p;
    p.level = (float)mq2LevelFromCounts(rawCounts);
    if (warmingUp) {
        p.alert = p.fault = p.disagree = false;
        return p;
    }
    GasJudgement g = gasJudge(rawCounts, digitalLow);
    p.alert    = g.alarm;
    p.fault    = g.fault;
    p.disagree = g.disagree;
    return p;
}

// the LDR has no fault band. a bright LDR already reads full scale, so a short to 3.3 V
// cannot be told from bright light. zero is darkness.

// pin millivolts to the volts at the 12 V input. the divider is 100 kohm over 10 kohm.
inline float inputVoltsFromPinMilliVolts(float pinMv) {
    const float factor = (float)(INPUT_DIVIDER_TOP_OHM + INPUT_DIVIDER_BOTTOM_OHM)
                       / (float)INPUT_DIVIDER_BOTTOM_OHM;
    return pinMv * factor / 1000.0f;
}

// the 12 V input from the sum of n calibrated pin reads in millivolts: their mean through the
// divider. n is at least one in the firmware (INPUT_VOLTAGE_SAMPLES). zero reads give 0 V.
inline float inputVoltsFromMilliVoltSum(uint32_t sumMv, uint8_t n) {
    if (n == 0) return 0.0f;
    return inputVoltsFromPinMilliVolts((float)sumMv / (float)n);
}

// the supply is ok only inside the band. written that way round, a reading that is not a number
// (both comparisons false) is out of range and never a healthy supply.
inline HealthState supplyState(float volts) {
    return (volts >= SUPPLY_MIN_V && volts <= SUPPLY_MAX_V) ? HS_OK : HS_OUT_OF_RANGE;
}
