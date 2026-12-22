// test_bme280_comp.cpp - host test for the Nano's BME280 and BMP280 integer compensation
//
// covers: the Bosch worked example, the 32 bit pressure formula against the data sheet's 64 bit one
// and its floating point one across the whole data sheet range, the humidity formula against the
// data sheet's own integer and floating point code across the whole temperature range, the range
// and zero divisor outcomes of bme280_compensate on both sides of every bound and a sweep of every
// raw temperature word the part can send.  the code under test is ../nano_node/bme280_comp.h,
// which sensors.cpp calls.
//
// the worked example is in the BMP280 data sheet, BST-BMP280-DS001-26 revision 1.26, section 3.12
// "Calculating pressure and temperature", page 23.  the BME280 data sheet (BST-BME280-DS001-12,
// revision 1.3 of May 2016) has no worked example of its own, but its section 4.2.3 and appendix
// 8.2 give the same temperature and pressure formulas, so the BMP280 example checks both parts.
// the example's register table puts UT at 0xF7 and UP at 0xFA, the wrong way round: 0xF7 holds
// pressure.  the values 519888 (temperature) and 415148 (pressure) are the ones that give its
// results.  its footnote says an integer result "may deviate slightly from the values shown here
// due to integer calculation rounding errors".  the integer pressures do.  the 64 bit code gives
// 25767233 against the table's 25767236, a gap of 3/256 Pa, mostly because the table carries t_fine
// unrounded (its var1 is 211.1435, so its t_fine is 128422.287), which moves the pressure up by
// 2.2/256 Pa.  the other 1.1/256 Pa is the 64 bit code's own truncation: the formula worked exactly
// at t_fine 128422 gives 25767234.09.  the 32 bit code gives 100656 Pa against 100653: that 3 Pa is
// the 32 bit formula's own truncation, since at the same integer t_fine the 64 bit code gives
// 100653.25 Pa.
//
// the references below (ref_*) are typed in from that BME280 data sheet: section 4.2.3 for the
// 64 bit pressure and the 32 bit humidity code, appendix 8.1 for the floating point code.
//
// build and run from this folder:
//   c++ -std=c++17 -Wall -Wextra -Werror -I../nano_node test_bme280_comp.cpp -o "${TMPDIR:-/tmp}/nano_test_bme280_comp" && "${TMPDIR:-/tmp}/nano_test_bme280_comp"
// the same with the address and undefined behaviour checkers:
//   c++ -std=c++17 -g -Wall -Wextra -Werror -fsanitize=address,undefined -fno-sanitize-recover=all -I../nano_node test_bme280_comp.cpp -o "${TMPDIR:-/tmp}/nano_test_bme280_comp_san" && "${TMPDIR:-/tmp}/nano_test_bme280_comp_san"

#include <math.h>
#include <stdint.h>
#include <stdlib.h>

#include "bme280_comp.h"
#include "test_common.h"

// trimming values from the worked example.  the humidity values are not in it: they are the set
// the Pico tests use (firmware/pico_w/tests/fakes.py), typical of a real part.
static Bme280Calib example_calib(void) {
    Bme280Calib c;
    memset(&c, 0, sizeof c);
    c.T1 = 27504; c.T2 = 26435; c.T3 = -1000;
    c.P1 = 36477; c.P2 = -10685; c.P3 = 3024; c.P4 = 2855; c.P5 = 140;
    c.P6 = -7; c.P7 = 15500; c.P8 = -14600; c.P9 = 6000;
    c.H1 = 75; c.H2 = 363; c.H3 = 0; c.H4 = 314; c.H5 = 50; c.H6 = 30;
    return c;
}

static const int32_t EX_ADC_T = 519888;
static const int32_t EX_ADC_P = 415148;
static const int32_t EX_ADC_H = 28224;   // 0x6E40, the Pico tests' raw humidity

// ---- references from the data sheet -------------------------------------------------------------

// section 4.2.3, BME280_compensate_P_int64: pressure in Pa as Q24.8
static uint32_t ref_p_int64(int32_t adc_P, int32_t t_fine, const Bme280Calib *c) {
    int64_t var1, var2, p;
    var1 = ((int64_t)t_fine) - 128000;
    var2 = var1 * var1 * (int64_t)c->P6;
    var2 = var2 + ((var1 * (int64_t)c->P5) * 131072);          // << 17
    var2 = var2 + (((int64_t)c->P4) * 34359738368LL);           // << 35
    var1 = ((var1 * var1 * (int64_t)c->P3) >> 8) + ((var1 * (int64_t)c->P2) * 4096);   // << 12
    var1 = (((((int64_t)1) << 47) + var1)) * ((int64_t)c->P1) >> 33;
    if (var1 == 0) {
        return 0;
    }
    p = 1048576 - adc_P;
    p = (((p * 2147483648LL) - var2) * 3125) / var1;            // p << 31
    var1 = (((int64_t)c->P9) * (p >> 13) * (p >> 13)) >> 25;
    var2 = (((int64_t)c->P8) * p) >> 19;
    p = ((p + var1 + var2) >> 8) + (((int64_t)c->P7) * 16);     // << 4
    return (uint32_t)p;
}

// section 4.2.3, bme280_compensate_H_int32 with its clamp: Q22.10
static uint32_t ref_h_int32(int32_t adc_H, int32_t t_fine, const Bme280Calib *c) {
    int32_t v = (t_fine - ((int32_t)76800));
    v = (((((adc_H << 14) - (((int32_t)c->H4) << 20) - (((int32_t)c->H5) * v)) +
           ((int32_t)16384)) >> 15) * (((((((v * ((int32_t)c->H6)) >> 10) * (((v *
           ((int32_t)c->H3)) >> 11) + ((int32_t)32768))) >> 10) + ((int32_t)2097152)) *
           ((int32_t)c->H2) + 8192) >> 14));
    v = (v - (((((v >> 15) * (v >> 15)) >> 7) * ((int32_t)c->H1)) >> 4));
    v = (v < 0 ? 0 : v);
    v = (v > 419430400 ? 419430400 : v);
    return (uint32_t)(v >> 12);
}

// appendix 8.1, the floating point code
static double ref_t_double(int32_t adc_T, const Bme280Calib *c) {
    double var1 = (((double)adc_T) / 16384.0 - ((double)c->T1) / 1024.0) * ((double)c->T2);
    double var2 = ((((double)adc_T) / 131072.0 - ((double)c->T1) / 8192.0) *
                   (((double)adc_T) / 131072.0 - ((double)c->T1) / 8192.0)) * ((double)c->T3);
    return (var1 + var2) / 5120.0;
}

static double ref_p_double(int32_t adc_P, int32_t t_fine, const Bme280Calib *c) {
    double var1 = ((double)t_fine / 2.0) - 64000.0;
    double var2 = var1 * var1 * ((double)c->P6) / 32768.0;
    var2 = var2 + var1 * ((double)c->P5) * 2.0;
    var2 = (var2 / 4.0) + (((double)c->P4) * 65536.0);
    var1 = (((double)c->P3) * var1 * var1 / 524288.0 + ((double)c->P2) * var1) / 524288.0;
    var1 = (1.0 + var1 / 32768.0) * ((double)c->P1);
    if (var1 == 0.0) {
        return 0;
    }
    double p = 1048576.0 - (double)adc_P;
    p = (p - (var2 / 4096.0)) * 6250.0 / var1;
    var1 = ((double)c->P9) * p * p / 2147483648.0;
    var2 = p * ((double)c->P8) / 32768.0;
    return p + (var1 + var2 + ((double)c->P7)) / 16.0;
}

static double ref_h_double(int32_t adc_H, int32_t t_fine, const Bme280Calib *c) {
    double var_H = (((double)t_fine) - 76800.0);
    var_H = (adc_H - (((double)c->H4) * 64.0 + ((double)c->H5) / 16384.0 * var_H)) *
            (((double)c->H2) / 65536.0 * (1.0 + ((double)c->H6) / 67108864.0 * var_H *
            (1.0 + ((double)c->H3) / 67108864.0 * var_H)));
    var_H = var_H * (1.0 - ((double)c->H1) * var_H / 524288.0);
    if (var_H > 100.0) {
        var_H = 100.0;
    } else if (var_H < 0.0) {
        var_H = 0.0;
    }
    return var_H;
}

// ---- tests ---------------------------------------------------------------------------------------

static void test_worked_example(void) {
    Bme280Calib c = example_calib();
    int32_t t_fine = bme280_t_fine(EX_ADC_T, &c);
    CHECK(t_fine == 128422, "t_fine is 128422 as in the worked example (got %ld)", (long)t_fine);
    CHECK(bme280_t_centi(t_fine) == 2508, "temperature is 2508, 25.08 degrees, as in the example (got %ld)",
          (long)bme280_t_centi(t_fine));

    uint32_t p = 0;
    CHECK(bme280_pressure_pa(EX_ADC_P, t_fine, &c, &p), "the example pressure has a non-zero divisor");
    CHECK(p == 100656U, "32 bit pressure is 100656 Pa, 3 Pa from the example's 100653 (got %lu)", (unsigned long)p);
    uint32_t p64 = ref_p_int64(EX_ADC_P, t_fine, &c);
    CHECK(p64 == 25767233U && p64 + 256U > 25767236U,
          "the typed-in 64 bit reference gives 25767233, under 1 Pa from the example's 25767236 (got %lu)",
          (unsigned long)p64);
    CHECK(fabs(ref_p_double(EX_ADC_P, t_fine, &c) - 100653.27) < 0.02,
          "the typed-in floating point reference gives 100653.27 Pa to 0.02 Pa (got %.2f)",
          ref_p_double(EX_ADC_P, t_fine, &c));

    Bme280Values v;
    Bme280CompResult r = bme280_compensate(&c, false, EX_ADC_T, EX_ADC_P, 0, &v);
    CHECK(r == BME280_COMP_OK && v.t_centi == 2508 && v.p_pa == 100656U && v.h_q22 == 0,
          "bme280_compensate on a BMP280 gives the example values and no humidity");
}

static void test_humidity(void) {
    Bme280Calib c = example_calib();
    int32_t t_fine = bme280_t_fine(EX_ADC_T, &c);
    int32_t raw = bme280_humidity_q22(EX_ADC_H, t_fine, &c);
    uint32_t h = (uint32_t)(bme280_humidity_clamp(raw) >> 12);
    CHECK(h == ref_h_int32(EX_ADC_H, t_fine, &c),
          "humidity matches the data sheet's 32 bit code (%lu, ref %lu)", (unsigned long)h,
          (unsigned long)ref_h_int32(EX_ADC_H, t_fine, &c));
    double rh = h / 1024.0;
    double rh_ref = ref_h_double(EX_ADC_H, t_fine, &c);
    CHECK(fabs(rh - rh_ref) < 0.05, "humidity %.3f %%RH is within 0.05 of the floating point code (%.3f)", rh,
          rh_ref);
    CHECK(rh > 30.0 && rh < 70.0, "the example raw word gives an indoor humidity (%.2f %%RH)", rh);

    Bme280Values v;
    Bme280CompResult r = bme280_compensate(&c, true, EX_ADC_T, EX_ADC_P, EX_ADC_H, &v);
    CHECK(r == BME280_COMP_OK && v.h_q22 == bme280_humidity_clamp(raw),
          "bme280_compensate on a BME280 gives the same humidity");
}

static void test_clamp(void) {
    CHECK(bme280_humidity_clamp(-1) == 0, "a negative humidity is clamped to 0");
    CHECK(bme280_humidity_clamp(0) == 0, "0 stays 0");
    CHECK(bme280_humidity_clamp(BME280_H_MAX_Q22) == BME280_H_MAX_Q22, "100 per cent stays");
    CHECK(bme280_humidity_clamp(BME280_H_MAX_Q22 + 1) == BME280_H_MAX_Q22, "above 100 per cent is clamped");
}

// adc_T for a temperature in hundredths, by search: t_centi rises with adc_T.
static int32_t adc_t_for(int32_t centi, const Bme280Calib *c) {
    int32_t lo = 0, hi = 0xFFFFF;
    while (lo < hi) {
        int32_t mid = (lo + hi) / 2;
        if (bme280_t_centi(bme280_t_fine(mid, c)) < centi) {
            lo = mid + 1;
        } else {
            hi = mid;
        }
    }
    return lo;
}

// one humidity comparison against both references.  counts a result that differs from the 32 bit
// code, one more than 0.05 %RH from the floating point code and one that the clamp decided.
typedef struct {
    long compared, bad_int, bad_double, clamped;
    double worst;
} HumidityTally;

static void compare_humidity(int32_t adc_H, int32_t t_fine, const Bme280Calib *k, HumidityTally *tally) {
    int32_t q = bme280_humidity_clamp(bme280_humidity_q22(adc_H, t_fine, k));
    if ((uint32_t)(q >> 12) != ref_h_int32(adc_H, t_fine, k)) {
        tally->bad_int++;
    }
    if (q == 0 || q == BME280_H_MAX_Q22) {
        tally->clamped++;
    }
    double gap = fabs((q >> 12) / 1024.0 - ref_h_double(adc_H, t_fine, k));
    if (gap > tally->worst) {
        tally->worst = gap;
    }
    if (gap > 0.05) {
        tally->bad_double++;
    }
    tally->compared++;
}

// the 32 bit humidity formula rounds twice, first (x + 16384) >> 15 then (y * H2 + 8192) >> 14.  a
// rounding constant one too small changes a result only where the value rounded sits exactly on a
// half.  one too big changes a result only where it sits one under the half.  2097152 is 1.0 in the
// formula's fixed point and one out moves y by one, which shows only where y * H2 + 8192 sits within
// H2 of a multiple of 16384.  where these fall depends on the trims.  the example trims have an even
// H5, so x is always even and never one under its half.  their H3 is 0, so y is a multiple of 32 and
// the second rounding is never one under its half either.  so four raw words of both parities are
// compared at every t_fine across the data sheet range, once with the example trims and once with an
// odd H5 (51) and a non-zero H3 (10).  none of the four is clamped anywhere in the range, so a slip
// cannot hide behind the clamp.  every raw word is also compared at both ends of the range and at the
// example.
static void test_humidity_sweep(void) {
    Bme280Calib c = example_calib();
    int32_t t_cold = bme280_t_fine(adc_t_for(BME280_T_MIN_CENTI, &c), &c);
    int32_t t_hot = bme280_t_fine(adc_t_for(BME280_T_MAX_CENTI + 1, &c) - 1, &c);
    CHECK(bme280_t_centi(t_cold) == BME280_T_MIN_CENTI && bme280_t_centi(t_hot) == BME280_T_MAX_CENTI,
          "humidity is compared at every t_fine from %ld (-40.00 degrees) to %ld (85.00), %ld values",
          (long)t_cold, (long)t_hot, (long)(t_hot - t_cold + 1));
    const int32_t words[4] = { 30000, 30001, 36000, 36001 };
    const int32_t points[3] = { t_cold, t_hot, bme280_t_fine(EX_ADC_T, &c) };

    for (int set = 0; set < 2; set++) {
        Bme280Calib k = c;
        if (set == 1) {
            k.H5 = 51;
            k.H3 = 10;
        }
        HumidityTally sweep = { 0, 0, 0, 0, 0.0 };
        for (int32_t t = t_cold; t <= t_hot; t++) {
            for (int w = 0; w < 4; w++) {
                compare_humidity(words[w], t, &k, &sweep);
            }
        }
        HumidityTally every = { 0, 0, 0, 0, 0.0 };
        for (int i = 0; i < 3; i++) {
            for (int32_t adc_H = 0; adc_H <= 0xFFFF; adc_H++) {
                compare_humidity(adc_H, points[i], &k, &every);
            }
        }
        CHECK(sweep.bad_int == 0 && every.bad_int == 0,
              "H5 %d H3 %d: raw 30000, 30001, 36000 and 36001 at every t_fine (%ld) and every raw word at both ends "
              "and the example (%ld) match the 32 bit reference (%ld and %ld differ)",
              (int)k.H5, (int)k.H3, sweep.compared, every.compared, sweep.bad_int, every.bad_int);
        CHECK(sweep.bad_double == 0 && every.bad_double == 0,
              "H5 %d H3 %d: all are within 0.05 %%RH of the floating point code (%ld and %ld differ, worst %.4f and %.4f)",
              (int)k.H5, (int)k.H3, sweep.bad_double, every.bad_double, sweep.worst, every.worst);
        CHECK(sweep.clamped == 0, "H5 %d H3 %d: none of the four words is clamped at any t_fine (%ld clamped)",
              (int)k.H5, (int)k.H3, sweep.clamped);
    }
}

static void test_range_sweep(void) {
    Bme280Calib c = example_calib();
    int32_t t_lo = adc_t_for(BME280_T_MIN_CENTI, &c);
    int32_t t_hi = adc_t_for(BME280_T_MAX_CENTI + 1, &c) - 1;
    CHECK(t_lo > 0 && t_hi < 0xFFFFF && t_lo < t_hi, "the data sheet range is raw %ld to %ld", (long)t_lo,
          (long)t_hi);

    // temperature against the floating point code, every raw word in range
    int bad_t = 0;
    for (int32_t a = t_lo; a <= t_hi; a++) {
        double d = ref_t_double(a, &c) * 100.0;
        if (fabs(bme280_t_centi(bme280_t_fine(a, &c)) - d) > 1.0) {
            bad_t++;
        }
    }
    CHECK(bad_t == 0, "temperature is within 0.01 degree of the floating point code from -40 to 85 (%d differ)",
          bad_t);

    // pressure: the 32 bit formula against the 64 bit one wherever the 64 bit one is in range.  the
    // data sheet puts the 32 bit formula at typically 1 Pa (1 sigma) from it.  the bound here is
    // 10 Pa, the 0.1 hPa the node prints, so a gap this test allows never shows on the line.
    long compared = 0;
    int worst = 0;
    for (int32_t a = t_lo; a <= t_hi; a += 1024) {
        int32_t t_fine = bme280_t_fine(a, &c);
        for (int32_t p_raw = 0; p_raw <= 0xFFFFF; p_raw += 61) {
            uint32_t ref = ref_p_int64(p_raw, t_fine, &c) >> 8;
            if (ref < BME280_P_MIN_PA || ref > BME280_P_MAX_PA) {
                continue;
            }
            uint32_t p = 0;
            if (!bme280_pressure_pa(p_raw, t_fine, &c, &p)) {
                worst = 1000000;
                continue;
            }
            int diff = abs((int)p - (int)ref);
            if (diff > worst) {
                worst = diff;
            }
            compared++;
        }
    }
    CHECK(compared > 100000 && worst < 10,
          "32 bit pressure is within 10 Pa of the 64 bit formula over %ld samples (worst %d Pa)", compared, worst);
}

// past the top of the real range the 32 bit formula wraps and its result rises again.  this checks the
// wrap can never land back inside 300 to 1100 hPa and pass as a reading: the raw words that give an
// in-range pressure form one unbroken block and pressure only falls inside it.
static void test_pressure_wrap(void) {
    Bme280Calib c = example_calib();
    int32_t temps[3] = { adc_t_for(BME280_T_MIN_CENTI, &c), EX_ADC_T, adc_t_for(BME280_T_MAX_CENTI + 1, &c) - 1 };
    for (int e = 0; e < 3; e++) {
        int32_t t_fine = bme280_t_fine(temps[e], &c);
        int32_t first = -1, last = -1;
        long in_range = 0, rises = 0;
        uint32_t prev = 0;
        for (int32_t a = 0; a <= 0xFFFFF; a++) {
            uint32_t p = 0;
            bme280_pressure_pa(a, t_fine, &c, &p);
            if (p >= BME280_P_MIN_PA && p <= BME280_P_MAX_PA) {
                if (first < 0) {
                    first = a;
                }
                if (last >= 0 && p > prev) {
                    rises++;
                }
                last = a;
                in_range++;
            }
            prev = p;
        }
        CHECK(first >= 0 && in_range == (long)(last - first + 1) && rises == 0,
              "at raw temperature %ld the in-range pressures are one falling block, raw %ld to %ld",
              (long)temps[e], (long)first, (long)last);
    }
}

static void test_outcomes(void) {
    Bme280Calib c = example_calib();
    Bme280Values v;

    int32_t hot = adc_t_for(BME280_T_MAX_CENTI + 1, &c);
    CHECK(bme280_compensate(&c, false, hot, EX_ADC_P, 0, &v) == BME280_COMP_RANGE,
          "85.01 degrees is out of range (got %ld)", (long)v.t_centi);
    CHECK(bme280_compensate(&c, false, hot - 1, EX_ADC_P, 0, &v) == BME280_COMP_OK,
          "85.00 degrees is in range (got %ld)", (long)v.t_centi);
    int32_t cold = adc_t_for(BME280_T_MIN_CENTI, &c);
    CHECK(bme280_compensate(&c, false, cold, EX_ADC_P, 0, &v) == BME280_COMP_OK,
          "-40.00 degrees is in range (got %ld)", (long)v.t_centi);
    CHECK(bme280_compensate(&c, false, cold - 1, EX_ADC_P, 0, &v) == BME280_COMP_RANGE,
          "-40.01 degrees is out of range (got %ld)", (long)v.t_centi);

    // pressure rises as the raw word falls
    CHECK(bme280_compensate(&c, false, EX_ADC_T, 0, 0, &v) == BME280_COMP_RANGE,
          "raw pressure 0 is far above 1100 hPa and out of range (%lu Pa)", (unsigned long)v.p_pa);
    CHECK(bme280_compensate(&c, false, EX_ADC_T, 0xFFFFF, 0, &v) == BME280_COMP_RANGE,
          "raw pressure 0xFFFFF is out of range: the 32 bit formula wraps there to %lu Pa", (unsigned long)v.p_pa);

    // both pressure bounds are inclusive.  at the example temperature raw 361103 gives exactly
    // 110000 Pa and raw 829553 exactly 30000 Pa, so each bound is checked on its own value and on
    // the value one pascal past it.
    static const struct {
        int32_t raw;
        uint32_t pa;
        Bme280CompResult want;
        const char *what;
    } edges[] = {
        { 361103, 110000U, BME280_COMP_OK, "exactly 1100 hPa is a reading" },
        { 361102, 110001U, BME280_COMP_RANGE, "1100.01 hPa is out of range" },
        { 829553, 30000U, BME280_COMP_OK, "exactly 300 hPa is a reading" },
        { 829554, 29999U, BME280_COMP_RANGE, "299.99 hPa is out of range" },
    };
    for (unsigned i = 0; i < sizeof edges / sizeof edges[0]; i++) {
        Bme280CompResult r = bme280_compensate(&c, false, EX_ADC_T, edges[i].raw, 0, &v);
        CHECK(r == edges[i].want && v.p_pa == edges[i].pa, "raw pressure %ld gives %lu Pa: %s (outcome %d)",
              (long)edges[i].raw, (unsigned long)v.p_pa, edges[i].what, (int)r);
    }

    // humidity is judged before the clamp
    CHECK(bme280_compensate(&c, true, EX_ADC_T, EX_ADC_P, 0, &v) == BME280_COMP_RANGE && v.h_q22 == 0,
          "raw humidity 0 computes far below -5 per cent: out of range, clamped to 0");
    CHECK(bme280_compensate(&c, true, EX_ADC_T, EX_ADC_P, 0xFFFF, &v) == BME280_COMP_RANGE &&
              v.h_q22 == BME280_H_MAX_Q22,
          "raw humidity 0xFFFF computes far above 105 per cent: out of range, clamped to 100");
    // the first raw word above 100 per cent is still a reading, the data sheet clamp applies
    int32_t t_fine = bme280_t_fine(EX_ADC_T, &c);
    int32_t over = 0;
    while (over <= 0xFFFF && bme280_humidity_q22(over, t_fine, &c) <= BME280_H_MAX_Q22) {
        over++;
    }
    CHECK(bme280_compensate(&c, true, EX_ADC_T, EX_ADC_P, over, &v) == BME280_COMP_OK &&
              v.h_q22 == BME280_H_MAX_Q22,
          "just over 100 per cent (raw %ld) is a reading clamped to 100", (long)over);
    int32_t bad = over;
    while (bad <= 0xFFFF && bme280_humidity_q22(bad, t_fine, &c) <= BME280_H_MAX_Q22_BAD) {
        bad++;
    }
    CHECK(bme280_compensate(&c, true, EX_ADC_T, EX_ADC_P, bad - 1, &v) == BME280_COMP_OK,
          "the last raw word at or under 105 per cent (raw %ld) is a reading", (long)(bad - 1));
    CHECK(bme280_compensate(&c, true, EX_ADC_T, EX_ADC_P, bad, &v) == BME280_COMP_RANGE,
          "the first raw word over 105 per cent (raw %ld) is out of range", (long)bad);
    // with the example trims no raw word lands exactly on 105 per cent at any temperature in range,
    // so the two checks above take the words either side of it.  moving H1 alone to 73 gives an exact
    // hit: raw humidity 40262 at raw temperature 394848 (-14.27 degrees).  the first rounding steps
    // once every two raw words, so 40263 computes the same value and 40264 is the first word over.
    // the example raw pressure is 946.73 hPa there, inside its range.
    Bme280Calib h73 = c;
    h73.H1 = 73;
    const int32_t top_t = 394848, top_h = 40262;
    const int32_t top_fine = bme280_t_fine(top_t, &h73);
    CHECK(bme280_humidity_q22(top_h, top_fine, &h73) == BME280_H_MAX_Q22_BAD &&
              bme280_humidity_q22(top_h + 1, top_fine, &h73) == BME280_H_MAX_Q22_BAD &&
              bme280_humidity_q22(top_h + 2, top_fine, &h73) > BME280_H_MAX_Q22_BAD,
          "H1 73: raw humidity %ld and %ld at raw temperature %ld compute exactly 105 per cent, %ld is over",
          (long)top_h, (long)(top_h + 1), (long)top_t, (long)(top_h + 2));
    CHECK(bme280_compensate(&h73, true, top_t, EX_ADC_P, top_h, &v) == BME280_COMP_OK &&
              v.h_q22 == BME280_H_MAX_Q22,
          "exactly 105 per cent is a reading, clamped to 100");
    CHECK(bme280_compensate(&h73, true, top_t, EX_ADC_P, top_h + 2, &v) == BME280_COMP_RANGE,
          "the first raw word over it (raw %ld) is out of range", (long)(top_h + 2));
    // the -5 per cent floor has an exact hit with the example trims: raw humidity 19721 at raw
    // temperature 583784 (45.06 degrees).
    const int32_t floor_t = 583784, floor_h = 19721;
    CHECK(bme280_humidity_q22(floor_h, bme280_t_fine(floor_t, &c), &c) == BME280_H_MIN_Q22_BAD,
          "raw humidity %ld at raw temperature %ld computes exactly -5 per cent", (long)floor_h, (long)floor_t);
    CHECK(bme280_compensate(&c, true, floor_t, EX_ADC_P, floor_h, &v) == BME280_COMP_OK && v.h_q22 == 0,
          "exactly -5 per cent is a reading, clamped to 0");
    CHECK(bme280_compensate(&c, true, floor_t, EX_ADC_P, floor_h - 1, &v) == BME280_COMP_RANGE,
          "the raw word under it (raw %ld) is out of range", (long)(floor_h - 1));

    // a zero P1 makes the divisor zero, which must not divide
    Bme280Calib z = c;
    z.P1 = 0;
    CHECK(bme280_compensate(&z, true, EX_ADC_T, EX_ADC_P, EX_ADC_H, &v) == BME280_COMP_ZERO_DIVISOR,
          "a zero pressure divisor is reported and nothing is divided by it");
}

// every raw temperature word the part can send reaches the compensation (only 0x80000, not ready,
// is stopped before it).  a word from a damaged transfer can be anything, so none may run the
// arithmetic past 32 bits.  the sanitizer build of this test is what catches a signed overflow.
static void test_every_raw_temperature(void) {
    Bme280Calib c = example_calib();
    Bme280Values v;
    long ok = 0, range = 0, other = 0;
    for (int32_t a = 0; a <= 0xFFFFF; a++) {
        if (a == 0x80000) {
            continue;
        }
        Bme280CompResult r = bme280_compensate(&c, true, a, EX_ADC_P, EX_ADC_H, &v);
        if (r == BME280_COMP_OK) {
            ok++;
        } else if (r == BME280_COMP_RANGE) {
            range++;
        } else {
            other++;
        }
    }
    CHECK(other == 0 && ok > 0 && range > 0,
          "every raw temperature word gives a reading (%ld) or out of range (%ld), never another outcome (%ld)",
          ok, range, other);

    // and every raw pressure and humidity word at the coldest, the example and the hottest in-range
    // temperature
    long bad = 0;
    int32_t temps[3] = { adc_t_for(BME280_T_MIN_CENTI, &c), EX_ADC_T, adc_t_for(BME280_T_MAX_CENTI + 1, &c) - 1 };
    for (int e = 0; e < 3; e++) {
        for (int32_t p = 0; p <= 0xFFFFF; p++) {
            if (bme280_compensate(&c, true, temps[e], p, EX_ADC_H, &v) == BME280_COMP_ZERO_DIVISOR) {
                bad++;
            }
        }
        for (int32_t h = 0; h <= 0xFFFF; h++) {
            if (bme280_compensate(&c, true, temps[e], EX_ADC_P, h, &v) == BME280_COMP_ZERO_DIVISOR) {
                bad++;
            }
        }
    }
    CHECK(bad == 0, "every raw pressure and humidity word at -40, 25 and 85 degrees gives an answer (%ld zero divisors)",
          bad);
}

int main(void) {
    test_worked_example();
    test_humidity();
    test_humidity_sweep();
    test_clamp();
    test_range_sweep();
    test_pressure_wrap();
    test_outcomes();
    test_every_raw_temperature();
    TEST_FINISH();
}
