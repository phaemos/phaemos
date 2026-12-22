// oled_rows.h - the text of the OLED telemetry screen with no Arduino or display types, so the host
// test in test_host/ checks the same rows oled.cpp draws.
#pragma once

#include <stddef.h>
#include <stdint.h>

#include "../sensors/bme280.h"
#include "../sensors/ina219.h"
#include "../sensors/mpu6050.h"

#define OLED_ROWS      5
// the characters one row holds at text size 1: 6 px each on the 128 px screen. the display library
// wraps a longer row onto the next text line, which splits a figure in two and pushes the end of the
// last row below the screen. a row buffer one byte longer than this can never hold more
#define OLED_COLS      21
#define OLED_ROW_BYTES (OLED_COLS + 1)

// writes v with the given decimals. it writes dashes when there is no figure to show: an absent reading
// (NaN), an infinite one or one too long for the buffer. a figure cut short would be a wrong figure.
void oledFormatValue(char* out, size_t size, float v, uint8_t decimals);

// builds the five rows of the telemetry screen. dist is in mm and 0 means no reading. every value has
// a fixed width (a reading wider than its field shows as dashes), so no row is longer than OLED_COLS
// and no figure is cut. the status is shown in words on its own row.
void oledBuildRows(char rows[OLED_ROWS][OLED_ROW_BYTES], const BME280Reading& bme, const MPU6050Reading& mpu,
                   const INA219Reading& ina, uint16_t dist, bool gas, bool water, const char* status);

// the rows last drawn, so the screen is redrawn only when the text changes. a full frame takes
// about 90 ms at 100 kHz.
struct OledRowCache {
    char last[OLED_ROWS][OLED_ROW_BYTES];
    bool drawn;
};

// true when rows differ from the last drawn text (or nothing was drawn yet). the cache then holds
// rows. rows are compared as strings: the bytes after each terminator are not part of the text.
bool oledRowsChanged(OledRowCache* cache, const char rows[OLED_ROWS][OLED_ROW_BYTES]);
