/**
 * test_mpu6050.c - host test for the MPU6050 driver's bus calls, byte order and scaling
 *
 * covers: every call each driver function makes to the HAL, checked for the
 * bus address 0x68, an 8 bit register address, the register, the length and
 * the 20 ms timeout (or the caller's own for MPU6050_ReadAccelRawTimeout).
 * the reads main.c makes (MPU6050_ReadAccelRaw, its timeout variant,
 * MPU6050_ReadWhoAmI and MPU6050_ReadPwrMgmt1) and the set-up MPU6050_Init
 * writes.  a failed transfer must come back as the HAL status with nothing
 * written, even when some bytes arrived before the failure.  a failure on
 * any one of Init's four writes must come back at once with no write after
 * it.
 *
 * MPU6050_ReadAccel and MPU6050_ReadAll have no caller in the firmware today:
 * the g the node reports is scaled from the raw counts in window_stats.c,
 * which test_window.c covers.  their scaling is still checked so a future
 * caller gets the right units: the six big-endian bytes at 0x3B into g at
 * the +/-2 g range (16384 counts a g) and, for ReadAll, the gyro at 131
 * counts a degree a second with the two temperature bytes skipped.  ReadAll
 * reads two bursts with every sign flipped between them, so each axis is
 * seen negative as well as positive.
 *
 * the real driver is built against the stub HAL in stub/ while the fake
 * HAL_I2C_Mem_Read and HAL_I2C_Mem_Write below serve a register map and log
 * every call.  this proves the arithmetic and the calls only: the part, the
 * bus and the repeated start are only proved on a board.
 *
 * build and run from this folder:
 *   cc -std=c11 -Wall -Wextra -Werror -Istub -I../Core/Inc test_mpu6050.c ../Core/Src/mpu6050_driver.c -o "${TMPDIR:-/tmp}/test_mpu6050" && "${TMPDIR:-/tmp}/test_mpu6050"
 * the same with the address and undefined behaviour checkers:
 *   cc -std=c11 -g -Wall -Wextra -Werror -fsanitize=address,undefined -fno-sanitize-recover=all -Istub -I../Core/Inc test_mpu6050.c ../Core/Src/mpu6050_driver.c -o "${TMPDIR:-/tmp}/test_mpu6050_san" && "${TMPDIR:-/tmp}/test_mpu6050_san"
 */

#include "mpu6050_driver.h"
#include "test_common.h"
#include <math.h>
#include <stdint.h>

/* the part's 7 bit address shifted for the HAL, written out here rather
 * than taken from the driver's header so a wrong macro is caught too */
#define BUS_ADDR   (0x68 << 1)
#define MAX_CALLS  16

/* ---- fake I2C: a register map, a log of every call and a status to return ---- */
typedef struct {
    int      write;      /* 1 for Mem_Write, 0 for Mem_Read */
    uint16_t dev;
    uint16_t mem;
    uint16_t mem_size;
    uint16_t size;
    uint32_t timeout;
    uint8_t  value;      /* the byte written, for a write */
} I2cCall;

static uint8_t  g_regs[256];
static HAL_StatusTypeDef g_status = HAL_OK;
static I2cCall  g_calls[MAX_CALLS];
static int      g_ncalls;
/* when g_fail_write is k (counted from 1) only the k-th write since the last
 * reset fails.  it returns g_fail_status and every other write succeeds */
static int      g_nwrites;
static int      g_fail_write;
static HAL_StatusTypeDef g_fail_status = HAL_ERROR;

static void log_call(int write, uint16_t dev, uint16_t mem, uint16_t mem_size, uint16_t size,
                     uint32_t timeout, uint8_t value)
{
    if (g_ncalls < MAX_CALLS) {
        I2cCall c = { write, dev, mem, mem_size, size, timeout, value };
        g_calls[g_ncalls] = c;
    }
    g_ncalls++;
}

static void reset_calls(void)
{
    g_ncalls = 0;
    g_nwrites = 0;
    memset(g_calls, 0, sizeof g_calls);
}

HAL_StatusTypeDef HAL_I2C_Mem_Read(I2C_HandleTypeDef *hi2c, uint16_t DevAddress, uint16_t MemAddress,
                                   uint16_t MemAddSize, uint8_t *pData, uint16_t Size, uint32_t Timeout)
{
    (void)hi2c;
    log_call(0, DevAddress, MemAddress, MemAddSize, Size, Timeout, 0);
    /* the pinned blocking HAL returns HAL_BUSY before a transfer starts and
     * stores each byte as it arrives, so a failure part way through leaves
     * the first bytes in the buffer.  half the transfer stands in for that */
    if (g_status == HAL_BUSY) return HAL_BUSY;
    uint16_t n = (g_status == HAL_OK) ? Size : (uint16_t)(Size / 2);
    for (uint16_t i = 0; i < n; i++) pData[i] = g_regs[(MemAddress + i) & 0xFF];
    return g_status;
}

HAL_StatusTypeDef HAL_I2C_Mem_Write(I2C_HandleTypeDef *hi2c, uint16_t DevAddress, uint16_t MemAddress,
                                    uint16_t MemAddSize, uint8_t *pData, uint16_t Size, uint32_t Timeout)
{
    (void)hi2c;
    log_call(1, DevAddress, MemAddress, MemAddSize, Size, Timeout, Size ? pData[0] : 0);
    g_nwrites++;
    if (g_fail_write != 0) return (g_nwrites == g_fail_write) ? g_fail_status : HAL_OK;
    return g_status;
}

/* true when calls were logged since the last reset and every one went to
 * the MPU6050 with an 8 bit register address and the given timeout.  a 16
 * bit register address would send the register as two bytes, which the part
 * takes as a register then a value to write */
static int calls_ok(uint32_t timeout)
{
    if (g_ncalls == 0 || g_ncalls > MAX_CALLS) return 0;
    for (int i = 0; i < g_ncalls; i++) {
        if (g_calls[i].dev != BUS_ADDR || g_calls[i].mem_size != I2C_MEMADD_SIZE_8BIT ||
            g_calls[i].timeout != timeout) {
            return 0;
        }
    }
    return 1;
}

/* true when exactly one call was logged and it read size bytes from mem */
static int one_read(uint16_t mem, uint16_t size)
{
    return g_ncalls == 1 && !g_calls[0].write && g_calls[0].mem == mem && g_calls[0].size == size;
}

/* puts one signed count, big-endian, at reg */
static void put16(uint8_t reg, int16_t v)
{
    g_regs[reg] = (uint8_t)((uint16_t)v >> 8);
    g_regs[reg + 1] = (uint8_t)((uint16_t)v & 0xFF);
}

static int near(float a, float b) { return fabsf(a - b) < 1e-6f; }

int main(void)
{
    I2C_HandleTypeDef bus = { 0 };
    MPU6050_Data d;
    HAL_StatusTypeDef s;

    /* ---- scaling, one axis at a time ---- */
    static const struct { int16_t raw; float g; const char *what; } cases[] = {
        { 0,      0.0f,                  "0 counts is 0 g" },
        { 1,      1.0f / 16384.0f,       "1 count is 1/16384 g" },
        { -1,     -1.0f / 16384.0f,      "-1 count (bytes FF FF) is -1/16384 g" },
        { 16384,  1.0f,                  "16384 counts is 1 g" },
        { -16384, -1.0f,                 "-16384 counts is -1 g" },
        { 8192,   0.5f,                  "8192 counts is 0.5 g" },
        { 32767,  32767.0f / 16384.0f,   "32767, the top of full scale, is just under 2 g" },
        { -32768, -2.0f,                 "-32768, the bottom of full scale, is -2 g" },
    };
    for (unsigned i = 0; i < sizeof cases / sizeof cases[0]; i++) {
        for (int axis = 0; axis < 3; axis++) {
            memset(g_regs, 0, sizeof g_regs);
            put16((uint8_t)(MPU6050_ACCEL_XOUT_H + 2 * axis), cases[i].raw);
            memset(&d, 0, sizeof d);
            s = MPU6050_ReadAccel(&bus, &d);
            float got[3] = { d.accel_x, d.accel_y, d.accel_z };
            int others_zero = 1;
            for (int k = 0; k < 3; k++) if (k != axis && got[k] != 0.0f) others_zero = 0;
            CHECK(s == HAL_OK && near(got[axis], cases[i].g) && others_zero,
                  "axis %c: %s (got %.7f)", 'X' + axis, cases[i].what, (double)got[axis]);
        }
    }

    /* ---- byte order: the high byte comes first ---- */
    memset(g_regs, 0, sizeof g_regs);
    g_regs[0x3B] = 0x40; g_regs[0x3C] = 0x00;   /* X = 0x4000 = 16384 */
    g_regs[0x3D] = 0x00; g_regs[0x3E] = 0x40;   /* Y = 0x0040 = 64 */
    g_regs[0x3F] = 0xC0; g_regs[0x40] = 0x00;   /* Z = 0xC000 = -16384 */
    reset_calls();
    MPU6050_ReadAccel(&bus, &d);
    CHECK(near(d.accel_x, 1.0f) && near(d.accel_y, 64.0f / 16384.0f) && near(d.accel_z, -1.0f),
          "bytes 40 00, 00 40 and C0 00 are 1 g, 64 counts and -1 g");
    CHECK(one_read(0x3B, 6) && calls_ok(20U),
          "ReadAccel: one read of 6 bytes from 0x3B at address 0x68, 8 bit register, 20 ms timeout");

    /* ---- every raw count scales to count / 16384 exactly ---- */
    {
        int bad = 0;
        for (int32_t v = -32768; v <= 32767; v++) {
            put16(MPU6050_ACCEL_XOUT_H, (int16_t)v);
            MPU6050_ReadAccel(&bus, &d);
            if (d.accel_x != (float)v / 16384.0f) bad++;
        }
        CHECK(bad == 0, "all 65536 raw counts scale to count / 16384 g (%d wrong)", bad);
    }

    /* ---- ReadAccel leaves the gyro fields alone ---- */
    memset(g_regs, 0, sizeof g_regs);
    d.gyro_x = 1.5f; d.gyro_y = 2.5f; d.gyro_z = 3.5f;
    MPU6050_ReadAccel(&bus, &d);
    CHECK(d.gyro_x == 1.5f && d.gyro_y == 2.5f && d.gyro_z == 3.5f, "ReadAccel does not touch the gyro fields");

    /* ---- the raw read main.c makes every tick, with the default timeout ---- */
    {
        int16_t raw[3] = { 0, 0, 0 };
        memset(g_regs, 0, sizeof g_regs);
        put16(0x3B, -2); put16(0x3D, 300); put16(0x3F, 32767);
        reset_calls();
        s = MPU6050_ReadAccelRaw(&bus, raw);
        CHECK(s == HAL_OK && raw[0] == -2 && raw[1] == 300 && raw[2] == 32767,
              "ReadAccelRaw gives the raw counts X, Y then Z");
        CHECK(one_read(0x3B, 6) && calls_ok(20U),
              "ReadAccelRaw: one read of 6 bytes from 0x3B at address 0x68, 8 bit register, 20 ms timeout");
    }

    /* ---- the raw read with its own timeout ---- */
    {
        int16_t raw[3] = { 0, 0, 0 };
        reset_calls();
        s = MPU6050_ReadAccelRawTimeout(&bus, raw, 3U);
        CHECK(s == HAL_OK && raw[0] == -2 && raw[1] == 300 && raw[2] == 32767,
              "ReadAccelRawTimeout gives the raw counts");
        CHECK(one_read(0x3B, 6) && calls_ok(3U),
              "ReadAccelRawTimeout: the same read with the caller's 3 ms timeout passed on");
    }

    /* ---- WHO_AM_I and PWR_MGMT_1, read by main.c's identity and sleep checks ---- */
    {
        uint8_t id = 0, pwr = 0;
        memset(g_regs, 0, sizeof g_regs);
        g_regs[0x75] = 0x68;
        g_regs[0x6B] = 0x40;
        reset_calls();
        s = MPU6050_ReadWhoAmI(&bus, &id);
        CHECK(s == HAL_OK && id == 0x68 && one_read(0x75, 1) && calls_ok(20U),
              "ReadWhoAmI: one byte from 0x75 at address 0x68, 8 bit register, 20 ms timeout (got 0x%02X)", id);
        reset_calls();
        s = MPU6050_ReadPwrMgmt1(&bus, &pwr);
        CHECK(s == HAL_OK && pwr == 0x40 && one_read(0x6B, 1) && calls_ok(20U),
              "ReadPwrMgmt1: one byte from 0x6B at address 0x68, 8 bit register, 20 ms timeout (got 0x%02X)", pwr);
    }

    /* ---- a failed transfer: the status comes back and nothing is written ---- */
    {
        /* the pinned HAL's blocking read returns HAL_BUSY or HAL_ERROR.
         * HAL_TIMEOUT is there too because the driver must pass any failure on */
        HAL_StatusTypeDef fails[3] = { HAL_ERROR, HAL_BUSY, HAL_TIMEOUT };
        memset(g_regs, 0, sizeof g_regs);
        put16(0x3B, 16384); put16(0x3D, 16384); put16(0x3F, 16384);
        put16(0x43, 131); put16(0x45, 131); put16(0x47, 131);
        g_regs[0x75] = 0x68;
        for (int i = 0; i < 3; i++) {
            g_status = fails[i];

            d.accel_x = d.accel_y = d.accel_z = 123.0f;
            d.gyro_x = d.gyro_y = d.gyro_z = 7.0f;
            s = MPU6050_ReadAccel(&bus, &d);
            CHECK(s == fails[i] && d.accel_x == 123.0f && d.accel_y == 123.0f && d.accel_z == 123.0f &&
                      d.gyro_x == 7.0f,
                  "ReadAccel: status %d comes back and the readings are left alone", (int)fails[i]);

            int16_t raw[3] = { 111, 222, 333 };
            s = MPU6050_ReadAccelRaw(&bus, raw);
            CHECK(s == fails[i] && raw[0] == 111 && raw[1] == 222 && raw[2] == 333,
                  "ReadAccelRaw: status %d comes back and the counts are left alone", (int)fails[i]);

            d.accel_x = d.accel_y = d.accel_z = 123.0f;
            s = MPU6050_ReadAll(&bus, &d);
            CHECK(s == fails[i] && d.accel_x == 123.0f && d.accel_y == 123.0f && d.accel_z == 123.0f &&
                      d.gyro_x == 7.0f && d.gyro_y == 7.0f && d.gyro_z == 7.0f,
                  "ReadAll: status %d comes back and all six readings are left alone", (int)fails[i]);

            uint8_t id = 0;
            CHECK(MPU6050_ReadWhoAmI(&bus, &id) == fails[i], "ReadWhoAmI: status %d comes back", (int)fails[i]);
            CHECK(MPU6050_ReadPwrMgmt1(&bus, &id) == fails[i], "ReadPwrMgmt1: status %d comes back", (int)fails[i]);
        }
        g_status = HAL_OK;
    }

    /* ---- the 14 byte burst: accel, then 2 temperature bytes skipped, then gyro ---- */
    memset(g_regs, 0, sizeof g_regs);
    put16(0x3B, 16384); put16(0x3D, -8192); put16(0x3F, 0x1234);
    put16(0x41, 0x7FFF);                       /* temperature, which must not leak into an axis */
    put16(0x43, 131); put16(0x45, -262); put16(0x47, 32767);
    memset(&d, 0, sizeof d);
    reset_calls();
    s = MPU6050_ReadAll(&bus, &d);
    CHECK(s == HAL_OK && one_read(0x3B, 14) && calls_ok(20U),
          "ReadAll: one read of 14 bytes from 0x3B at address 0x68, 8 bit register, 20 ms timeout");
    CHECK(near(d.accel_x, 1.0f) && near(d.accel_y, -0.5f) && near(d.accel_z, 4660.0f / 16384.0f),
          "ReadAll scales the accelerometer by 16384 (got %.7f %.7f %.7f)",
          (double)d.accel_x, (double)d.accel_y, (double)d.accel_z);
    CHECK(near(d.gyro_x, 1.0f) && near(d.gyro_y, -2.0f) && near(d.gyro_z, 32767.0f / 131.0f),
          "ReadAll scales the gyro by 131 and skips the temperature (got %.4f %.4f %.4f)",
          (double)d.gyro_x, (double)d.gyro_y, (double)d.gyro_z);

    /* ---- the same burst with every sign flipped, so each axis is seen both
     * ways: a count read as unsigned gives the same answer for a positive value
     * and a wrong one for a negative value ---- */
    memset(g_regs, 0, sizeof g_regs);
    put16(0x3B, -16384); put16(0x3D, 8192); put16(0x3F, -0x1234);
    put16(0x41, -32768);                       /* temperature, which must not leak into an axis */
    put16(0x43, -131); put16(0x45, 262); put16(0x47, -32768);
    memset(&d, 0, sizeof d);
    s = MPU6050_ReadAll(&bus, &d);
    CHECK(s == HAL_OK && near(d.accel_x, -1.0f) && near(d.accel_y, 0.5f) && near(d.accel_z, -4660.0f / 16384.0f),
          "ReadAll reads each accelerometer axis as signed (got %.7f %.7f %.7f)",
          (double)d.accel_x, (double)d.accel_y, (double)d.accel_z);
    CHECK(near(d.gyro_x, -1.0f) && near(d.gyro_y, 2.0f) && near(d.gyro_z, -32768.0f / 131.0f),
          "ReadAll reads each gyro axis as signed (got %.4f %.4f %.4f)",
          (double)d.gyro_x, (double)d.gyro_y, (double)d.gyro_z);

    /* ---- Init writes the set-up the scaling depends on ---- */
    reset_calls();
    s = MPU6050_Init(&bus);
    {
        static const uint8_t want[4][2] = { { 0x6B, 0x00 }, { 0x1A, 0x03 }, { 0x1C, 0x00 }, { 0x1B, 0x00 } };
        int writes_ok = (g_ncalls == 4);
        for (int i = 0; i < 4 && writes_ok; i++) {
            writes_ok = g_calls[i].write && g_calls[i].size == 1 &&
                        g_calls[i].mem == want[i][0] && g_calls[i].value == want[i][1];
        }
        CHECK(s == HAL_OK && writes_ok,
              "Init wakes the part, sets the 44 Hz filter and the +/-2 g and +/-250 deg/s ranges");
        CHECK(calls_ok(20U), "Init: every write goes to address 0x68 with an 8 bit register and a 20 ms timeout");
    }
    reset_calls();
    g_status = HAL_ERROR;
    s = MPU6050_Init(&bus);
    CHECK(s == HAL_ERROR && g_ncalls == 1, "Init stops at the first failed write");
    g_status = HAL_OK;

    /* ---- one failed write among the four: main.c counts the sensor as lost
     * when Init fails and checks WHO_AM_I only after an Init that worked, so a
     * failure on any write must come back at once with no write after it ---- */
    {
        static const uint8_t regs[4] = { 0x6B, 0x1A, 0x1C, 0x1B };
        static const HAL_StatusTypeDef fails[3] = { HAL_ERROR, HAL_BUSY, HAL_TIMEOUT };
        for (int k = 1; k <= 4; k++) {
            HAL_StatusTypeDef want = fails[(k - 1) % 3];
            reset_calls();
            g_fail_write = k;
            g_fail_status = want;
            s = MPU6050_Init(&bus);
            int order_ok = (g_ncalls <= MAX_CALLS);
            for (int i = 0; i < k && i < g_ncalls && order_ok; i++) {
                order_ok = g_calls[i].write && g_calls[i].mem == regs[i];
            }
            CHECK(s == want && g_ncalls == k && order_ok,
                  "Init: write %d of 4 failing with status %d comes back after %d write(s) in order (got status %d after %d)",
                  k, (int)want, k, (int)s, g_ncalls);
        }
        g_fail_write = 0;
    }

    TEST_FINISH();
}
