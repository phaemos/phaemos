#include "oled_rows.h"

#include <math.h>
#include <stdio.h>
#include <string.h>

void oledFormatValue(char* out, size_t size, float v, uint8_t decimals) {
    if (size == 0) return;
    if (!isfinite(v)) {
        snprintf(out, size, "--");
        return;
    }
    int n = snprintf(out, size, "%.*f", decimals, v);
    if (n < 0 || (size_t)n >= size) snprintf(out, size, "--");
}

void oledBuildRows(char rows[OLED_ROWS][OLED_ROW_BYTES], const BME280Reading& bme, const MPU6050Reading& mpu,
                   const INA219Reading& ina, uint16_t dist, bool gas, bool water, const char* status) {
    // each field is as wide as its buffer less the terminator and holds the widest real reading
    // (the ranges are in the comments). a reading that needs more shows as dashes. so the rows are at
    // most 20, 20, 18, 19 and 21 characters and none passes OLED_COLS
    char t[6], h[4], p[5], ax[5], ay[5], az[5], v[6], i[6];
    oledFormatValue(t, sizeof t, bme.temperature, 1);    // -40.0 to 85.0 degC
    oledFormatValue(h, sizeof h, bme.humidity, 0);       // 0 to 100 %
    oledFormatValue(p, sizeof p, bme.pressure, 0);       // 300 to 1100 hPa
    oledFormatValue(ax, sizeof ax, mpu.accel_x, 1);      // -8.0 to 8.0 g at the range the driver sets
    oledFormatValue(ay, sizeof ay, mpu.accel_y, 1);
    oledFormatValue(az, sizeof az, mpu.accel_z, 1);
    oledFormatValue(v, sizeof v, ina.bus_voltage, 2);    // 0 to 32.76 V
    oledFormatValue(i, sizeof i, ina.current_ma, 0);     // -3277 to 3277 mA at the default calibration

    memset(rows, 0, OLED_ROWS * OLED_ROW_BYTES);
    // row 1 - environmental data from BME280, kept short so T/H/P fit on 128 px.
    snprintf(rows[0], OLED_ROW_BYTES, "T:%s H:%s P:%s", t, h, p);
    // row 2 - acceleration on the three axes from the MPU6050 in g. one-letter labels keep it inside
    // the width with a minus sign on every axis, which noise around zero gives ("-0.0")
    snprintf(rows[1], OLED_ROW_BYTES, "X:%s Y:%s Z:%s", ax, ay, az);
    // row 3 - power rail health from INA219, voltage and current as a pair.
    snprintf(rows[2], OLED_ROW_BYTES, "V:%sV I:%smA", v, i);
    // row 4 - distance and alert flags, abbreviated to fit within 128 px.
    if (dist > 0) {
        snprintf(rows[3], OLED_ROW_BYTES, "D:%umm%s%s", (unsigned)dist, gas ? " GAS!" : "", water ? " H2O!" : "");
    } else {
        snprintf(rows[3], OLED_ROW_BYTES, "D:--%s%s", gas ? " GAS!" : "", water ? " H2O!" : "");
    }
    // row 5 - overall status in words so the state never depends on colour. the words have the row to
    // themselves, so the longest fault list status_logic builds (17 characters) shows whole
    snprintf(rows[4], OLED_ROW_BYTES, "%s", status);
}

bool oledRowsChanged(OledRowCache* cache, const char rows[OLED_ROWS][OLED_ROW_BYTES]) {
    bool same = cache->drawn;
    for (uint8_t r = 0; same && r < OLED_ROWS; r++) same = strcmp(cache->last[r], rows[r]) == 0;
    if (same) return false;
    for (uint8_t r = 0; r < OLED_ROWS; r++) {
        memcpy(cache->last[r], rows[r], OLED_ROW_BYTES);
    }
    cache->drawn = true;
    return true;
}
