#pragma once
// bme280_comp.h - the BME280 and BMP280 integer compensation, free of any Arduino header
//
// kept apart from sensors.cpp so the same code is compiled into the firmware and into the host test
// ../test_host/test_bme280_comp.cpp, which checks it against the Bosch worked example.  the
// formulas are the data sheet's 32 bit ones (BME280 data sheet BST-BME280-DS001 section 4.2.3 for
// temperature and humidity, appendix 8.2 for pressure).  they avoid the 64 bit pressure formula,
// which the 8 bit AVR core runs slowly and in more flash.  every type has a fixed width so the
// host build does the same arithmetic as the board, where an int is 16 bits.
//
// two departures from the data sheet text, neither of which changes a result.  a left shift of a
// value that can be negative is written as a multiplication, because shifting a negative value left
// is undefined in C and C++ (GCC happens to give the same answer, a sanitizer build does not accept
// it).  and bme280_compensate stops at a temperature outside the data sheet range before the
// pressure formula runs, because a raw temperature word far outside it (from a damaged transfer)
// makes the pressure divisor overflow 32 bits.  that reading was refused as out of range before
// and still is.

#include <stdbool.h>
#include <stdint.h>

// trimming values read from the part, named as in the data sheet (dig_T1 is T1 and so on).
typedef struct {
    uint16_t T1;
    int16_t  T2, T3;
    uint16_t P1;
    int16_t  P2, P3, P4, P5, P6, P7, P8, P9;
    uint8_t  H1, H3;
    int16_t  H2, H4, H5;
    int8_t   H6;
} Bme280Calib;

// data sheet range of the compensated values.  temperature is in hundredths of a degree and pressure
// in pascals, the units the compensation returns.
#define BME280_T_MIN_CENTI   (-4000L)
#define BME280_T_MAX_CENTI   8500L
#define BME280_P_MIN_PA      30000UL
#define BME280_P_MAX_PA      110000UL
// 100 %RH as the Q22.10 value, where the output is clamped.  a working part in condensing air can
// compute a little over 100 per cent, so a value is only refused when it is under -5 or over 105
// per cent before the clamp (1 per cent is 4194304).
#define BME280_H_MAX_Q22     419430400L
#define BME280_H_MIN_Q22_BAD (-20971520L)
#define BME280_H_MAX_Q22_BAD 440401920L

// fine temperature carried into the pressure and humidity formulas.
static inline int32_t bme280_t_fine(int32_t adc_T, const Bme280Calib *c) {
    int32_t var1 = (((adc_T >> 3) - ((int32_t)c->T1 << 1)) * (int32_t)c->T2) >> 11;
    int32_t var2 = (((((adc_T >> 4) - (int32_t)c->T1) * ((adc_T >> 4) - (int32_t)c->T1)) >> 12)
                    * (int32_t)c->T3) >> 14;
    return var1 + var2;
}

// temperature in hundredths of a degree.
static inline int32_t bme280_t_centi(int32_t t_fine) {
    return (t_fine * 5 + 128) >> 8;
}

// pressure in pascals.  false when the divisor comes out zero, which no real raw word gives.
static inline bool bme280_pressure_pa(int32_t adc_P, int32_t t_fine, const Bme280Calib *c,
                                      uint32_t *out) {
    int32_t var1 = (t_fine >> 1) - 64000;
    int32_t var2 = (((var1 >> 2) * (var1 >> 2)) >> 11) * (int32_t)c->P6;
    var2 = var2 + ((var1 * (int32_t)c->P5) * 2);
    var2 = (var2 >> 2) + ((int32_t)c->P4 * (int32_t)65536);
    var1 = ((((int32_t)c->P3 * (((var1 >> 2) * (var1 >> 2)) >> 13)) >> 3)
            + (((int32_t)c->P2 * var1) >> 1)) >> 18;
    var1 = ((32768 + var1) * (int32_t)c->P1) >> 15;
    if (var1 == 0) {
        return false;
    }
    uint32_t p = (((uint32_t)(((int32_t)1048576) - adc_P) - (uint32_t)(var2 >> 12))) * 3125;
    if (p < 0x80000000UL) {
        p = (p << 1) / (uint32_t)var1;
    } else {
        p = (p / (uint32_t)var1) * 2;
    }
    var1 = ((int32_t)c->P9 * ((int32_t)(((p >> 3) * (p >> 3)) >> 13))) >> 12;
    var2 = ((int32_t)(p >> 2) * (int32_t)c->P8) >> 13;
    *out = (uint32_t)((int32_t)p + ((var1 + var2 + (int32_t)c->P7) >> 4));
    return true;
}

// relative humidity as Q22.10 before the data sheet's clamp to 0 to 100 per cent.  the caller
// checks the range on this value first, because a clamped value always passes and would hide an
// impossible reading.
static inline int32_t bme280_humidity_q22(int32_t adc_H, int32_t t_fine, const Bme280Calib *c) {
    int32_t v = t_fine - 76800;
    v = (((((adc_H << 14) - ((int32_t)c->H4 * (int32_t)1048576) - ((int32_t)c->H5 * v)) + 16384) >> 15)
         * (((((((v * (int32_t)c->H6) >> 10) * (((v * (int32_t)c->H3) >> 11) + 32768)) >> 10)
              + 2097152) * (int32_t)c->H2 + 8192) >> 14));
    return v - (((((v >> 15) * (v >> 15)) >> 7) * (int32_t)c->H1) >> 4);
}

static inline int32_t bme280_humidity_clamp(int32_t v) {
    if (v < 0) {
        return 0;
    }
    if (v > BME280_H_MAX_Q22) {
        return BME280_H_MAX_Q22;
    }
    return v;
}

typedef enum {
    BME280_COMP_OK = 0,        // every value is real and inside the data sheet range
    BME280_COMP_RANGE,         // a value is outside the data sheet range
    BME280_COMP_ZERO_DIVISOR   // the pressure divisor came out zero
} Bme280CompResult;

typedef struct {
    int32_t  t_centi;   // hundredths of a degree
    uint32_t p_pa;      // pascals
    int32_t  h_q22;     // Q22.10 per cent, clamped to 0 to 100.  0 when the part has no humidity
} Bme280Values;

// the whole compensation of one raw sample.  adc_H is ignored when has_humidity is false (a BMP280).
static inline Bme280CompResult bme280_compensate(const Bme280Calib *c, bool has_humidity,
                                                 int32_t adc_T, int32_t adc_P, int32_t adc_H,
                                                 Bme280Values *out) {
    int32_t t_fine = bme280_t_fine(adc_T, c);
    out->t_centi = bme280_t_centi(t_fine);
    out->p_pa = 0;
    out->h_q22 = 0;
    if (out->t_centi < BME280_T_MIN_CENTI || out->t_centi > BME280_T_MAX_CENTI) {
        // the pressure and humidity formulas are only safe from 32 bit overflow inside this range
        return BME280_COMP_RANGE;
    }
    if (!bme280_pressure_pa(adc_P, t_fine, c, &out->p_pa)) {
        return BME280_COMP_ZERO_DIVISOR;
    }
    bool in_range = out->p_pa >= BME280_P_MIN_PA && out->p_pa <= BME280_P_MAX_PA;
    if (has_humidity) {
        int32_t v = bme280_humidity_q22(adc_H, t_fine, c);
        if (v < BME280_H_MIN_Q22_BAD || v > BME280_H_MAX_Q22_BAD) {
            in_range = false;
        }
        out->h_q22 = bme280_humidity_clamp(v);
    }
    return in_range ? BME280_COMP_OK : BME280_COMP_RANGE;
}
