// test_outputs.cpp - host test for the pure parts of the hub's outputs: the current cap on the status
// strip (outputs/strip_cap.h), the buzzer's pattern player (outputs/buzzer_steps.cpp), the relay pin
// rule and restore plan (outputs/relay_logic.h) and the text of the OLED screen (outputs/oled_rows.cpp,
// with every status outputs/status_logic.cpp can give). they are the same functions rgb_led.cpp,
// buzzer.cpp, relay.cpp and oled.cpp call. nothing here proves anything about a strip, a buzzer, a
// relay or a display: no board exists. it proves the sums, the steps and the text the firmware hands
// to them.
//
// build and run from this folder:
//   c++ -std=c++17 -Wall -Wextra -I.. test_outputs.cpp ../outputs/buzzer_steps.cpp ../outputs/oled_rows.cpp ../outputs/status_logic.cpp -o "${TMPDIR:-/tmp}/test_outputs" && "${TMPDIR:-/tmp}/test_outputs"
//   c++ -std=c++17 -g -fsanitize=address,undefined -fno-sanitize-recover=all -Wall -Wextra -I.. test_outputs.cpp ../outputs/buzzer_steps.cpp ../outputs/oled_rows.cpp ../outputs/status_logic.cpp -o "${TMPDIR:-/tmp}/test_outputs_san" && "${TMPDIR:-/tmp}/test_outputs_san"
// relay 3 moves from GPIO14 to GPIO23 on the revised board, so the same test also builds for it:
//   c++ -std=c++17 -Wall -Wextra -DHAS_SENSOR_RAIL_SWITCH=1 -I.. test_outputs.cpp ../outputs/buzzer_steps.cpp ../outputs/oled_rows.cpp ../outputs/status_logic.cpp -o "${TMPDIR:-/tmp}/test_outputs_revb" && "${TMPDIR:-/tmp}/test_outputs_revb"

#include <cmath>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <string>

#include "../config.h"
#include "../outputs/buzzer_steps.h"
#include "../outputs/oled_rows.h"
#include "../outputs/relay_logic.h"
#include "../outputs/status_logic.h"
#include "../outputs/strip_cap.h"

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

// ─── strip cap ───────────────────────────────────────────────────────────────

static void testStripNamedColours() {
    // the four status colours on the real strip (RGB_LED_COUNT pixels, the config limits).
    // green 180: 30 + 30*180*20/255 = 453 mA, under the limit, so it is sent unchanged
    StripColour c = stripCapColour(RGB_LED_COUNT, 0, 180, 0);
    CHECK(c.r == 0 && c.g == 180 && c.b == 0);
    CHECK(stripDrawMa(RGB_LED_COUNT, 0, 180, 0) == 453);
    // amber 255,100,0: 30 + 30*355*20/255 = 865 mA, unchanged
    c = stripCapColour(RGB_LED_COUNT, 255, 100, 0);
    CHECK(c.r == 255 && c.g == 100 && c.b == 0);
    // red 255: 630 mA, unchanged
    c = stripCapColour(RGB_LED_COUNT, 255, 0, 0);
    CHECK(c.r == 255 && c.g == 0 && c.b == 0);
    // violet 160,0,160: 30 + 30*320*20/255 = 782 mA, unchanged
    c = stripCapColour(RGB_LED_COUNT, 160, 0, 160);
    CHECK(c.r == 160 && c.g == 0 && c.b == 160);
}

static void testStripFullWhite() {
    // full white asks for 30 + 30*765*20/255 = 1830 mA. 1170 mA is left above the idle draw and
    // 1800 mA was wanted, so each channel becomes 255*1170/1800 = 165
    CHECK(stripDrawMa(RGB_LED_COUNT, 255, 255, 255) == 1830);
    StripColour c = stripCapColour(RGB_LED_COUNT, 255, 255, 255);
    CHECK(c.r == 165 && c.g == 165 && c.b == 165);
    CHECK(stripDrawMa(RGB_LED_COUNT, c.r, c.g, c.b) <= STRIP_CURRENT_LIMIT_MA);
}

static void testStripEdges() {
    // black is never scaled and draws the idle current only
    StripColour c = stripCapColour(RGB_LED_COUNT, 0, 0, 0);
    CHECK(c.r == 0 && c.g == 0 && c.b == 0);
    CHECK(stripDrawMa(RGB_LED_COUNT, 0, 0, 0) == RGB_LED_COUNT * STRIP_IDLE_MA_PER_LED);
    // exactly at the limit is allowed: 10 pixels, 1 mA idle each, 20 mA per channel, limit 50:
    // 10 + 10*(r+g+b)*20/255 = 50 needs r+g+b = 51
    c = stripCapColour(10, 51, 0, 0, 50, 1, 20);
    CHECK(c.r == 51);
    // the estimate rounds down, so 52 still estimates 50 mA and is sent unchanged. 53 estimates
    // 51 mA and is scaled
    c = stripCapColour(10, 52, 0, 0, 50, 1, 20);
    CHECK(c.r == 52);
    c = stripCapColour(10, 53, 0, 0, 50, 1, 20);
    CHECK(c.r < 53);
    CHECK(stripDrawMa(10, c.r, 0, 0, 1, 20) <= 50);
    // a limit at or under the idle draw leaves nothing for colour, so the strip goes dark rather
    // than pulling more than the rail gives
    c = stripCapColour(30, 255, 255, 255, 30, 1, 20);
    CHECK(c.r == 0 && c.g == 0 && c.b == 0);
    c = stripCapColour(30, 255, 255, 255, 10, 1, 20);
    CHECK(c.r == 0 && c.g == 0 && c.b == 0);
    // only the draw above the idle draw is ever scaled. a colour that adds nothing to the estimate
    // (black or one too faint to add a whole milliamp) is sent as it is even under such a limit. the
    // scaling never divides by a wanted draw of zero
    c = stripCapColour(30, 0, 0, 0, 10, 1, 20);
    CHECK(c.r == 0 && c.g == 0 && c.b == 0);
    c = stripCapColour(1, 1, 0, 0, 0, 1, 20);              // 1 + 1*1*20/255 = 1 mA, all of it idle
    CHECK(c.r == 1 && c.g == 0 && c.b == 0);
    // no pixels: nothing to scale and nothing drawn
    c = stripCapColour(0, 255, 255, 255);
    CHECK(c.r == 255 && c.g == 255 && c.b == 255);
    CHECK(stripDrawMa(0, 255, 255, 255) == 0);
}

static void testStripSweep() {
    // every colour on a grid: the capped draw never passes the limit, a colour already under it is
    // untouched, scaling never raises a channel and the hue is kept (a channel that was zero stays
    // zero and the largest channel stays the largest)
    bool overLimit = false, changedUnder = false, raised = false, hueLost = false;
    for (int r = 0; r <= 255; r += 3) {
        for (int g = 0; g <= 255; g += 3) {
            for (int b = 0; b <= 255; b += 3) {
                uint32_t want = stripDrawMa(RGB_LED_COUNT, r, g, b);
                StripColour c = stripCapColour(RGB_LED_COUNT, r, g, b);
                if (stripDrawMa(RGB_LED_COUNT, c.r, c.g, c.b) > STRIP_CURRENT_LIMIT_MA) overLimit = true;
                if (want <= STRIP_CURRENT_LIMIT_MA && (c.r != r || c.g != g || c.b != b)) changedUnder = true;
                if (c.r > r || c.g > g || c.b > b) raised = true;
                if ((r == 0 && c.r) || (g == 0 && c.g) || (b == 0 && c.b)) hueLost = true;
                if (r >= g && r >= b && (c.r < c.g || c.r < c.b)) hueLost = true;
            }
        }
    }
    CHECK(!overLimit);
    CHECK(!changedUnder);
    CHECK(!raised);
    CHECK(!hueLost);
}

// ─── buzzer ──────────────────────────────────────────────────────────────────

// plays a pattern to its end, one update per millisecond from start. it returns the run of
// actions as text: T for a tone, S for a gap, X for the stop, each with the time it happened.
static std::string playOut(BuzzerSequencer* s, uint32_t start, uint32_t limitMs = 5000) {
    std::string out;
    char buf[24];
    for (uint32_t t = 0; t <= limitMs && bsPlaying(s); t++) {
        BuzzerAction a = bsUpdate(s, start + t);
        if (a == BUZZ_NONE) continue;
        std::snprintf(buf, sizeof buf, "%c%u ", a == BUZZ_TONE ? 'T' : a == BUZZ_SILENCE ? 'S' : 'X', (unsigned)t);
        out += buf;
    }
    return out;
}

static void testBuzzerPatterns() {
    BuzzerSequencer s;
    bool cut = true;
    bsInit(&s);
    CHECK(!bsPlaying(&s));
    CHECK(bsUpdate(&s, 0) == BUZZ_NONE);

    // normal: one 100 ms tone
    CHECK(bsStart(&s, PATTERN_NORMAL, 1000, &cut) && !cut);
    CHECK(bsPlaying(&s));
    CHECK(playOut(&s, 1000) == "X100 ");
    CHECK(!bsPlaying(&s));

    // warning: tone 200, gap 150, tone 200
    CHECK(bsStart(&s, PATTERN_WARNING, 5000, &cut) && !cut);
    CHECK(playOut(&s, 5000) == "S200 T350 X550 ");

    // critical: three beeps, a 300 ms pause and three more
    CHECK(bsStart(&s, PATTERN_CRITICAL, 0, &cut) && !cut);
    CHECK(playOut(&s, 0) == "S100 T180 S280 T360 S460 T760 S860 T940 S1040 T1120 X1220 ");

    // an unknown pattern is dropped and changes nothing. 3 is the only value outside the three
    // patterns that the enum can hold without undefined behaviour
    CHECK(!bsStart(&s, (BuzzerPattern)3, 0, &cut) && !cut);
    CHECK(!bsPlaying(&s));
    CHECK(bsSteps((BuzzerPattern)3) == nullptr);
}

static void testBuzzerStepBoundary() {
    BuzzerSequencer s;
    bool cut;
    bsInit(&s);
    bsStart(&s, PATTERN_NORMAL, 50, &cut);
    // a step ends when its full length has passed and not a millisecond before
    CHECK(bsUpdate(&s, 50) == BUZZ_NONE);
    CHECK(bsUpdate(&s, 149) == BUZZ_NONE);
    CHECK(bsPlaying(&s));
    CHECK(bsUpdate(&s, 150) == BUZZ_STOP);
    CHECK(!bsPlaying(&s));
    CHECK(bsUpdate(&s, 151) == BUZZ_NONE);
}

static void testBuzzerCutIn() {
    BuzzerSequencer s;
    bool cut;
    bsInit(&s);
    // while a pattern plays, a repeat of it is dropped, so a repeating alert cannot restart itself
    CHECK(bsStart(&s, PATTERN_WARNING, 0, &cut));
    CHECK(bsUpdate(&s, 200) == BUZZ_SILENCE);
    CHECK(!bsStart(&s, PATTERN_WARNING, 210, &cut) && !cut);
    CHECK(!bsStart(&s, PATTERN_NORMAL, 210, &cut) && !cut);
    // the warning goes on from where it was
    CHECK(bsUpdate(&s, 350) == BUZZ_TONE);
    // critical cuts in on a lesser pattern and starts from its first tone
    CHECK(bsStart(&s, PATTERN_CRITICAL, 360, &cut) && cut);
    CHECK(s.index == 0 && s.playing == PATTERN_CRITICAL);
    CHECK(bsUpdate(&s, 459) == BUZZ_NONE);
    CHECK(bsUpdate(&s, 460) == BUZZ_SILENCE);
    // critical never restarts itself. nothing lesser cuts in on it
    CHECK(!bsStart(&s, PATTERN_CRITICAL, 470, &cut) && !cut);
    CHECK(!bsStart(&s, PATTERN_WARNING, 470, &cut) && !cut);
    // once it ends, a lesser pattern plays again
    playOut(&s, 470);
    CHECK(!bsPlaying(&s));
    CHECK(bsStart(&s, PATTERN_NORMAL, 3000, &cut) && !cut);

    // a warning that arrives during a normal beep waits for it: only critical cuts in. the alert
    // service asks again on its next pass (esp32.ino serviceAlerts), so nothing is lost
    CHECK(!bsStart(&s, PATTERN_WARNING, 3010, &cut) && !cut);
    CHECK(s.playing == PATTERN_NORMAL && s.index == 0);
    CHECK(bsUpdate(&s, 3100) == BUZZ_STOP);
    CHECK(bsStart(&s, PATTERN_WARNING, 3110, &cut) && !cut);
    // critical cuts in on a normal beep as it does on a warning
    bsInit(&s);
    CHECK(bsStart(&s, PATTERN_NORMAL, 4000, &cut) && !cut);
    CHECK(bsStart(&s, PATTERN_CRITICAL, 4010, &cut) && cut);
    CHECK(s.playing == PATTERN_CRITICAL);
}

static void testBuzzerRollover() {
    // a pattern that starts just before millis() wraps keeps its timing across the wrap
    BuzzerSequencer s;
    bool cut;
    bsInit(&s);
    uint32_t start = 0xFFFFFFFFu - 120u;
    CHECK(bsStart(&s, PATTERN_WARNING, start, &cut));
    CHECK(playOut(&s, start) == "S200 T350 X550 ");

    // a tone that started right at the wrap ends 100 ms later and not 49 days later
    bsInit(&s);
    bsStart(&s, PATTERN_NORMAL, 0xFFFFFFF0u, &cut);
    CHECK(bsUpdate(&s, 0x00000010u) == BUZZ_NONE);       // 32 ms in
    CHECK(bsUpdate(&s, 0x00000053u) == BUZZ_NONE);       // 99 ms in
    CHECK(bsUpdate(&s, 0x00000054u) == BUZZ_STOP);       // 100 ms in
}

static void testBuzzerLateUpdate() {
    // a loop pass that comes late advances one step only and times the next step from then, so a
    // stalled loop stretches the pattern and never skips a beep
    BuzzerSequencer s;
    bool cut;
    bsInit(&s);
    bsStart(&s, PATTERN_WARNING, 0, &cut);
    CHECK(bsUpdate(&s, 1000) == BUZZ_SILENCE);
    CHECK(bsUpdate(&s, 1149) == BUZZ_NONE);
    CHECK(bsUpdate(&s, 1150) == BUZZ_TONE);
    CHECK(bsUpdate(&s, 1350) == BUZZ_STOP);
}

static void testBuzzerTables() {
    // every table starts with a tone, ends with a zero within twelve steps and has no zero inside
    const BuzzerPattern all[3] = { PATTERN_NORMAL, PATTERN_WARNING, PATTERN_CRITICAL };
    for (BuzzerPattern p : all) {
        const uint16_t* st = bsSteps(p);
        CHECK(st != nullptr);
        if (!st) continue;
        CHECK(st[0] > 0);
        size_t n = 0;
        while (n < 16 && st[n] != 0) n++;
        CHECK(n < 16);
        CHECK(n % 2 == 1);     // tones on both ends
    }
}

// ─── relay ───────────────────────────────────────────────────────────────────

static void testRelayPins() {
    const uint8_t pins[4] = { RELAY_CH1_PIN, RELAY_CH2_PIN, RELAY_CH3_PIN, RELAY_CH4_PIN };
    // only GPIO14 waits for the board check
    CHECK(!relayPinAllowed(14, false));
    CHECK(relayPinAllowed(14, true));
    for (uint8_t p = 0; p < 40; p++) {
        if (p == 14) continue;
        CHECK(relayPinAllowed(p, false) && relayPinAllowed(p, true));
    }
#if HAS_SENSOR_RAIL_SWITCH
    // the revised board moves relay 3 to GPIO23, so no relay ever waits there
    CHECK(RELAY_CH3_PIN == 23);
    CHECK(relayRestorePlan(0x0F, pins, false) == 0x0F);
#else
    // the present board: relay 3 is GPIO14
    CHECK(RELAY_CH3_PIN == 14);
    CHECK(relayRestorePlan(0x0F, pins, false) == 0x0B);
    CHECK(relayRestorePlan(0x04, pins, false) == 0x00);
    CHECK(relayRestorePlan(0x04, pins, true) == 0x04);
    CHECK(relayRestorePlan(0x0F, pins, true) == 0x0F);
#endif
    // GPIO12 is the boot strap pin and relay 2. it is a relay pin like the others
    CHECK(RELAY_CH2_PIN == 12);
    // the bits above the four relays are never acted on
    CHECK(relayRestorePlan(0xF0, pins, true) == 0x00);
    CHECK(relayRestorePlan(0xFF, pins, true) == 0x0F);
    CHECK(relayRestorePlan(0x00, pins, true) == 0x00);
    // each single relay
    for (uint8_t i = 0; i < 4; i++) {
        uint8_t bit = (uint8_t)(1u << i);
        CHECK(relayRestorePlan(bit, pins, true) == bit);
        CHECK(relayRestorePlan(bit, pins, false) == (pins[i] == 14 ? 0 : bit));
    }
}

// ─── OLED text ───────────────────────────────────────────────────────────────

static std::string fmt(float v, uint8_t decimals, size_t size = 10) {
    char out[32];
    std::memset(out, 'Z', sizeof out);
    oledFormatValue(out, size, v, decimals);
    return out;
}

static void testOledFormat() {
    CHECK(fmt(23.45f, 1) == "23.4" || fmt(23.45f, 1) == "23.5");
    CHECK(fmt(23.46f, 1) == "23.5");
    CHECK(fmt(1013.2f, 0) == "1013");
    CHECK(fmt(12.0f, 2) == "12.00");
    CHECK(fmt(-0.98f, 1) == "-1.0");
    CHECK(fmt(0.0f, 0) == "0");
    // an absent reading is dashes, never "nan"
    CHECK(fmt(NAN, 1) == "--");
    CHECK(fmt(-NAN, 2) == "--");
    // an infinite reading is not a figure either
    CHECK(fmt(INFINITY, 1) == "--");
    CHECK(fmt(-INFINITY, 0) == "--");
    // the longest value that fits nine characters is shown whole
    CHECK(fmt(9999999.0f, 1) == "9999999.0");
    CHECK(fmt(-999999.0f, 1) == "-999999.0");
    // one that does not fit would be cut to a different number ("100000000" for 1e12), so it is
    // shown as dashes
    CHECK(fmt(1e12f, 1) == "--");
    CHECK(fmt(10000000.0f, 1) == "--");
    CHECK(fmt(-9999999.0f, 1) == "--");
    // a buffer too small for the dashes still ends in a terminator and never overruns
    CHECK(fmt(NAN, 1, 2) == "-");
    CHECK(fmt(5.0f, 0, 1) == "");
    char untouched[4] = { 'a', 'b', 'c', 0 };
    oledFormatValue(untouched, 0, 1.0f, 0);
    CHECK(std::strcmp(untouched, "abc") == 0);
}

static void readings(BME280Reading* bme, MPU6050Reading* mpu, INA219Reading* ina) {
    bme->temperature = 24.3f;
    bme->humidity = 45.6f;
    bme->pressure = 1013.2f;
    mpu->accel_x = 0.02f;
    mpu->accel_y = -0.01f;
    mpu->accel_z = 1.01f;
    mpu->gyro_x = mpu->gyro_y = mpu->gyro_z = 0.0f;
    ina->bus_voltage = 11.95f;
    ina->current_ma = 420.4f;
    ina->power_mw = 5000.0f;
}

static void testOledRows() {
    BME280Reading bme;
    MPU6050Reading mpu;
    INA219Reading ina;
    readings(&bme, &mpu, &ina);
    char rows[OLED_ROWS][OLED_ROW_BYTES];

    oledBuildRows(rows, bme, mpu, ina, 312, false, false, "NORMAL");
    CHECK(std::strcmp(rows[0], "T:24.3 H:46 P:1013") == 0);
    CHECK(std::strcmp(rows[1], "X:0.0 Y:-0.0 Z:1.0") == 0);
    CHECK(std::strcmp(rows[2], "V:11.95V I:420mA") == 0);
    CHECK(std::strcmp(rows[3], "D:312mm") == 0);
    CHECK(std::strcmp(rows[4], "NORMAL") == 0);

    // a board at rest upside down with noise on the other two axes: a minus sign on every axis. the
    // old labels made this 23 characters, so "-1.0" was split across two lines
    mpu.accel_x = -0.02f;
    mpu.accel_y = -0.04f;
    mpu.accel_z = -1.0f;
    oledBuildRows(rows, bme, mpu, ina, 312, false, false, "NORMAL");
    CHECK(std::strcmp(rows[1], "X:-0.0 Y:-0.0 Z:-1.0") == 0);
    readings(&bme, &mpu, &ina);

    // the alert flags in words. no distance reading shows as dashes
    oledBuildRows(rows, bme, mpu, ina, 0, true, true, "CRITICAL");
    CHECK(std::strcmp(rows[3], "D:-- GAS! H2O!") == 0);
    CHECK(std::strcmp(rows[4], "CRITICAL") == 0);
    oledBuildRows(rows, bme, mpu, ina, 65535, true, false, "WARNING");
    CHECK(std::strcmp(rows[3], "D:65535mm GAS!") == 0);
    oledBuildRows(rows, bme, mpu, ina, 1, false, true, "WARNING");
    CHECK(std::strcmp(rows[3], "D:1mm H2O!") == 0);

    // every sensor lost: dashes everywhere, the status still in words (displayStatusOnly)
    bme.temperature = bme.humidity = bme.pressure = NAN;
    mpu.accel_x = mpu.accel_y = mpu.accel_z = NAN;
    ina.bus_voltage = ina.current_ma = NAN;
    oledBuildRows(rows, bme, mpu, ina, 0, false, false, "FAULT");
    CHECK(std::strcmp(rows[0], "T:-- H:-- P:--") == 0);
    CHECK(std::strcmp(rows[1], "X:-- Y:-- Z:--") == 0);
    CHECK(std::strcmp(rows[2], "V:--V I:--mA") == 0);
    CHECK(std::strcmp(rows[3], "D:--") == 0);
    CHECK(std::strcmp(rows[4], "FAULT") == 0);
}

static void testOledRowsBounded() {
    // values far wider than any field: each row stays inside its buffer and ends in a terminator, so
    // nothing past a row is ever drawn. a status longer than the row is cut at the screen's width
    BME280Reading bme = { -999999.0f, -99999999.0f, -99999999.0f };
    MPU6050Reading mpu = { -999999.0f, -999999.0f, -999999.0f, 0, 0, 0 };
    INA219Reading ina = { -99999.0f, -99999999.0f, 0 };
    char rows[OLED_ROWS][OLED_ROW_BYTES];
    std::memset(rows, 'Z', sizeof rows);
    oledBuildRows(rows, bme, mpu, ina, 65535, true, true,
                  "A STATUS FAR LONGER THAN THE ROW CAN HOLD");
    for (int r = 0; r < OLED_ROWS; r++) {
        CHECK(std::memchr(rows[r], 0, OLED_ROW_BYTES) != nullptr);
        CHECK(std::strlen(rows[r]) <= OLED_COLS);
    }
    CHECK(std::strcmp(rows[0], "T:-- H:-- P:--") == 0);
    CHECK(std::strcmp(rows[1], "X:-- Y:-- Z:--") == 0);
    CHECK(std::strcmp(rows[2], "V:--V I:--mA") == 0);
    CHECK(std::strcmp(rows[4], "A STATUS FAR LONGER T") == 0);
}

// the width the screen gives a row: 6 px a character at text size 1. the library wraps when the next
// character would pass the right edge (Adafruit_GFX::write)
static size_t screenColumns() {
    size_t n = 0;
    while ((n + 1) * 6 <= (size_t)OLED_WIDTH) n++;
    return n;
}

static void testOledRowsFitTheScreen() {
    CHECK(OLED_COLS == screenColumns());
    // every combination of the widest text each field can hold: a full-width negative figure, a
    // figure too wide for its field (dashes), NaN and the infinities. no row is ever longer than the
    // screen, so nothing wraps and no figure is split. the longest each row can be is also pinned, so
    // a field that grows is caught here
    const float wide[] = { -40.04f, 85.0f, -99.94f, 100.0f, 1100.0f, -100.0f, -8.0f, -0.04f, 32.76f,
                           -9.99f, -3276.8f, 3276.7f, 99999.0f, -1e12f, 1e12f, NAN, INFINITY, -INFINITY };
    const size_t nw = sizeof wide / sizeof wide[0];
    char rows[OLED_ROWS][OLED_ROW_BYTES];
    size_t longest[OLED_ROWS] = { 0, 0, 0, 0, 0 };
    BME280Reading bme;
    MPU6050Reading mpu = { 0, 0, 0, 0, 0, 0 };
    INA219Reading ina = { 0, 0, 0 };
    for (size_t a = 0; a < nw; a++) {
        for (size_t b = 0; b < nw; b++) {
            for (size_t c = 0; c < nw; c++) {
                bme = { wide[a], wide[b], wide[c] };
                mpu.accel_x = wide[a];
                mpu.accel_y = wide[b];
                mpu.accel_z = wide[c];
                ina.bus_voltage = wide[a];
                ina.current_ma = wide[b];
                oledBuildRows(rows, bme, mpu, ina, (uint16_t)(c * 3855), c & 1, c & 2, "NORMAL");
                for (int r = 0; r < OLED_ROWS; r++) {
                    if (std::strlen(rows[r]) > longest[r]) longest[r] = std::strlen(rows[r]);
                }
            }
        }
    }
    oledBuildRows(rows, bme, mpu, ina, 65535, true, true, "A STATUS FAR LONGER THAN THE ROW CAN HOLD");
    if (std::strlen(rows[4]) > longest[4]) longest[4] = std::strlen(rows[4]);
    for (int r = 0; r < OLED_ROWS; r++) CHECK(longest[r] <= OLED_COLS);
    CHECK(longest[0] == 20);     // T:-40.0 H:100 P:1100
    CHECK(longest[1] == 20);     // X:-8.0 Y:-8.0 Z:-8.0
    CHECK(longest[2] == 18);     // V:-9.99V I:-3277mA
    CHECK(longest[3] == 19);     // D:65535mm GAS! H2O!
    CHECK(longest[4] == 21);     // a status cut at the screen's width
}

static void testOledRealReadingsShown() {
    // the fixed widths hold every real reading, so none of them turns into dashes
    BME280Reading bme;
    MPU6050Reading mpu = { 0, 0, 0, 0, 0, 0 };
    INA219Reading ina = { 0, 0, 0 };
    char rows[OLED_ROWS][OLED_ROW_BYTES];
    bool dashed = false, tooLong = false;
    auto shown = [&](int row) {
        if (std::strstr(rows[row], "--") != nullptr) dashed = true;
        if (std::strlen(rows[row]) > OLED_COLS) tooLong = true;
    };
    // the BME280's range: -40 to 85 degC, 0 to 100 % and 300 to 1100 hPa
    for (int k = 0; k <= 12500; k++) {
        bme = { -40.0f + (float)k / 100.0f, (float)(k % 1001) / 10.0f, 300.0f + (float)(k % 8001) / 10.0f };
        oledBuildRows(rows, bme, mpu, ina, 312, false, false, "NORMAL");
        shown(0);
    }
    // every raw count of the MPU6050 at the 8 g range the driver sets: the library divides by 4096 and
    // multiplies by standard gravity, then the driver divides by it again (sensors/mpu6050.cpp)
    for (int32_t raw = -32768; raw <= 32767; raw++) {
        float g = ((float)raw / 4096.0f) * 9.80665f / 9.80665f;
        mpu.accel_x = mpu.accel_y = mpu.accel_z = g;
        oledBuildRows(rows, bme, mpu, ina, 312, false, false, "NORMAL");
        shown(1);
    }
    // the INA219 bus voltage in its 4 mV steps up to 32.76 V, then every current count at the default
    // calibration (0.1 mA a count either way)
    for (int32_t raw = 0; raw <= 8191; raw++) {
        ina.bus_voltage = (float)raw * 0.004f;
        oledBuildRows(rows, bme, mpu, ina, 312, false, false, "NORMAL");
        shown(2);
    }
    for (int32_t raw = -32768; raw <= 32767; raw++) {
        ina.current_ma = (float)raw / 10.0f;
        oledBuildRows(rows, bme, mpu, ina, 312, false, false, "NORMAL");
        shown(2);
    }
    CHECK(!dashed);
    CHECK(!tooLong);
    // a reading at the 16 g scale, which the library uses when the range register reads back wrong,
    // needs five characters at the top of its range. it shows as dashes and the row still fits
    mpu.accel_x = -32768.0f / 2048.0f;
    oledBuildRows(rows, bme, mpu, ina, 312, false, false, "NORMAL");
    CHECK(std::strncmp(rows[1], "X:-- ", 5) == 0);
    CHECK(std::strlen(rows[1]) <= OLED_COLS);
}

static void testOledStatusRow() {
    // every status the panel can show is drawn whole on the last row: each combination of the fault
    // inputs with and without a warning, the critical word and the boot text
    BME280Reading bme;
    MPU6050Reading mpu;
    INA219Reading ina;
    readings(&bme, &mpu, &ina);
    char rows[OLED_ROWS][OLED_ROW_BYTES];
    bool whole = true;
    size_t longest = 0;
    for (int m = 0; m < 2048 * 4; m++) {
        StatusInput i = {};
        i.resetLoop = m & 1;  i.noTemp = m & 2;  i.gasFault = m & 4;  i.gasWarm = m & 8;
        i.tempFault = m & 16; i.probeFault = m & 32; i.boardFault = m & 64; i.plainHttp = m & 128;
        i.counterRejected = m & 256; i.postFault = m & 512; i.otherFault = m & 1024;
        i.warnActive = m & 2048;
        i.critActive = m & 4096;
        for (int alt = 0; alt < 2; alt++) {
            StatusResult r = decideStatus(i, alt != 0);
            oledBuildRows(rows, bme, mpu, ina, 312, false, false, r.text);
            if (std::strcmp(rows[4], r.text) != 0) whole = false;
            if (std::strlen(rows[4]) > longest) longest = std::strlen(rows[4]);
        }
    }
    CHECK(whole);
    CHECK(longest == 17);
    CHECK(longest <= OLED_COLS);
    oledBuildRows(rows, bme, mpu, ina, 312, false, false, "STARTING");
    CHECK(std::strcmp(rows[4], "STARTING") == 0);
    // a lost temperature source and a gas fault: both codes show. under the old "STATUS: " prefix the
    // row was 25 characters and MQ-2 fell below the screen
    StatusInput two = {};
    two.noTemp = true;
    two.gasFault = true;
    oledBuildRows(rows, bme, mpu, ina, 312, false, false, decideStatus(two, false).text);
    CHECK(std::strcmp(rows[4], "FAULT: NOTMP MQ-2") == 0);
}

static void testOledCache() {
    BME280Reading bme;
    MPU6050Reading mpu;
    INA219Reading ina;
    readings(&bme, &mpu, &ina);
    char rows[OLED_ROWS][OLED_ROW_BYTES];
    OledRowCache cache = {};

    // the first frame is always drawn, even when every row is empty
    char blank[OLED_ROWS][OLED_ROW_BYTES] = {};
    CHECK(oledRowsChanged(&cache, blank));
    CHECK(!oledRowsChanged(&cache, blank));

    oledBuildRows(rows, bme, mpu, ina, 312, false, false, "NORMAL");
    CHECK(oledRowsChanged(&cache, rows));
    CHECK(!oledRowsChanged(&cache, rows));
    // the same text built again is not redrawn
    char again[OLED_ROWS][OLED_ROW_BYTES];
    oledBuildRows(again, bme, mpu, ina, 312, false, false, "NORMAL");
    CHECK(!oledRowsChanged(&cache, again));
    // the bytes after a terminator are not part of the text
    std::memset(again[3] + std::strlen(again[3]) + 1, 'Q', OLED_ROW_BYTES - std::strlen(again[3]) - 1);
    CHECK(!oledRowsChanged(&cache, again));
    // a change in any one row, the last included, is drawn once
    for (int r = 0; r < OLED_ROWS; r++) {
        char changed[OLED_ROWS][OLED_ROW_BYTES];
        std::memcpy(changed, rows, sizeof rows);
        changed[r][0] = '#';
        CHECK(oledRowsChanged(&cache, changed));
        CHECK(!oledRowsChanged(&cache, changed));
        CHECK(oledRowsChanged(&cache, rows));
    }
    // a reading moving under the shown precision is not a change
    bme.temperature = 24.31f;
    oledBuildRows(again, bme, mpu, ina, 312, false, false, "NORMAL");
    CHECK(!oledRowsChanged(&cache, again));
    bme.temperature = 24.4f;
    oledBuildRows(again, bme, mpu, ina, 312, false, false, "NORMAL");
    CHECK(oledRowsChanged(&cache, again));
}

int main() {
    testStripNamedColours();
    testStripFullWhite();
    testStripEdges();
    testStripSweep();
    testBuzzerPatterns();
    testBuzzerStepBoundary();
    testBuzzerCutIn();
    testBuzzerRollover();
    testBuzzerLateUpdate();
    testBuzzerTables();
    testRelayPins();
    testOledFormat();
    testOledRows();
    testOledRowsBounded();
    testOledRowsFitTheScreen();
    testOledRealReadingsShown();
    testOledStatusRow();
    testOledCache();
    std::printf("%d checks, %d failed\n", g_checks, g_failed);
    return g_failed ? 1 : 0;
}
