import base64
import os
import sys
import tempfile
import textwrap
import types
import unittest
from unittest import mock

from tests import fakes

fakes.install()

import config  # noqa: E402
import node  # noqa: E402
import readings  # noqa: E402

UNIX_2000 = 946684800   # 1 January 2000, where MicroPython's rp2 clock starts


def certificate_pem(length, fill):
    """One PEM block in the shape of a real root_ca.pem: a DER SEQUENCE header
    with a long-form length, then filler, as base64 wrapped at 64 characters a
    line. It only has to look like a certificate to node.pem_to_ders."""
    der = bytes([0x30, 0x82, length >> 8, length & 0xFF]) + bytes([fill]) * length
    body = "\n".join(textwrap.wrap(base64.b64encode(der).decode(), 64))
    return der, "-----BEGIN CERTIFICATE-----\n" + body + "\n-----END CERTIFICATE-----\n"


def load_main():
    """Load main.py without starting the node.

    main.py ends with a bare main() call, which on a desktop would halt in a
    loop over the placeholder settings. The source is run with that last line
    left off. The check below fails if the last line ever changes, so the
    loader cannot silently start running something else.
    """
    path = os.path.join(fakes.PICO_DIR, "main.py")
    with open(path) as f:
        lines = f.read().rstrip("\n").split("\n")
    if lines[-1] != "main()":
        raise AssertionError("main.py no longer ends with main(): update load_main")
    module = types.ModuleType("pico_main")
    module.__file__ = path
    exec(compile("\n".join(lines[:-1]) + "\n", path, "exec"), module.__dict__)
    return module


main = load_main()


class FakeWDT:
    def __init__(self):
        self.feeds = 0

    def feed(self):
        self.feeds += 1


class FakeClock:
    """time stand-in: time() and gmtime(0) as the board would answer them."""

    def __init__(self, unix, epoch_year=1970):
        self.unix = unix
        self.epoch_year = epoch_year

    def time(self):
        if self.epoch_year == 2000:
            return self.unix - UNIX_2000
        return self.unix

    def gmtime(self, secs):
        return (self.epoch_year, 1, 1, 0, 0, 0, 0, 1)


class FakeNtp:
    """ntptime stand-in. Each settime() takes the next outcome: either a unix
    time the clock is then set to or an exception to raise."""

    def __init__(self, clock, outcomes):
        self.clock = clock
        self.outcomes = list(outcomes)
        self.calls = 0
        self.timeout = None

    def settime(self):
        self.calls += 1
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        self.clock.unix = outcome


def bare_hardware():
    """A Hardware with only what the clock and reset code use, so no machine
    peripherals are created."""
    hw = object.__new__(main.Hardware)
    hw.wdt = FakeWDT()
    hw.floor = config.CLOCK_FLOOR_UNIX
    return hw


GOOD = config.CLOCK_FLOOR_UNIX + 86400          # a day after the build date
TOO_EARLY = config.CLOCK_FLOOR_UNIX - 1
TOO_LATE = config.CLOCK_CEILING_UNIX + 1


class SyncClockTests(unittest.TestCase):
    def sync(self, outcomes, epoch_year=1970):
        clock = FakeClock(0, epoch_year)
        ntp = FakeNtp(clock, outcomes)
        hw = bare_hardware()
        with mock.patch.dict(sys.modules, {"ntptime": ntp}), \
                mock.patch.object(main, "time", clock), \
                mock.patch("builtins.print"):
            ok = hw.sync_clock()
        return ok, ntp, hw

    def test_a_good_answer_first_time(self):
        ok, ntp, hw = self.sync([GOOD])
        self.assertTrue(ok)
        self.assertEqual(ntp.calls, 1)
        self.assertEqual(ntp.timeout, config.NTP_TIMEOUT_S)
        self.assertGreaterEqual(hw.wdt.feeds, 1)

    def test_a_failure_then_a_good_answer(self):
        ok, ntp, _ = self.sync([OSError("timed out"), GOOD])
        self.assertTrue(ok)
        self.assertEqual(ntp.calls, 2)

    def test_every_attempt_failing_gives_false(self):
        ok, ntp, hw = self.sync([OSError("no route")] * config.NTP_ATTEMPTS)
        self.assertFalse(ok)
        self.assertEqual(ntp.calls, config.NTP_ATTEMPTS)
        # fed once per attempt, so the attempts together never outlast the watchdog
        self.assertEqual(hw.wdt.feeds, config.NTP_ATTEMPTS)

    def test_an_answer_before_the_build_date_is_refused(self):
        ok, ntp, _ = self.sync([TOO_EARLY] * config.NTP_ATTEMPTS)
        self.assertFalse(ok)
        self.assertEqual(ntp.calls, config.NTP_ATTEMPTS)

    def test_an_answer_after_2100_is_refused(self):
        ok, _, _ = self.sync([TOO_LATE] * config.NTP_ATTEMPTS)
        self.assertFalse(ok)

    def test_a_wrong_answer_then_a_good_one(self):
        ok, ntp, _ = self.sync([0, GOOD])
        self.assertTrue(ok)
        self.assertEqual(ntp.calls, 2)

    def test_a_board_counting_from_2000_is_read_correctly(self):
        ok, _, _ = self.sync([GOOD], epoch_year=2000)
        self.assertTrue(ok)

    def test_a_module_that_refuses_a_timeout_still_works(self):
        clock = FakeClock(0)

        class Strict(FakeNtp):
            def __setattr__(self, name, value):
                if name == "timeout" and getattr(self, "sealed", False):
                    raise AttributeError("read-only")
                object.__setattr__(self, name, value)

        ntp = Strict(clock, [GOOD])
        ntp.sealed = True
        hw = bare_hardware()
        with mock.patch.dict(sys.modules, {"ntptime": ntp}), \
                mock.patch.object(main, "time", clock), \
                mock.patch("builtins.print"):
            self.assertTrue(hw.sync_clock())


class UnixTimeTests(unittest.TestCase):
    def unix_time(self, unix, epoch_year=1970):
        hw = bare_hardware()
        with mock.patch.object(main, "time", FakeClock(unix, epoch_year)):
            return hw.unix_time()

    def test_a_plausible_time_is_returned(self):
        self.assertEqual(self.unix_time(GOOD), GOOD)

    def test_a_2000_epoch_is_moved_to_1970(self):
        self.assertEqual(self.unix_time(GOOD, epoch_year=2000), GOOD)

    def test_an_unset_clock_gives_none(self):
        # a board that has never been set counts from its epoch
        self.assertIsNone(self.unix_time(UNIX_2000, epoch_year=2000))
        self.assertIsNone(self.unix_time(TOO_EARLY))
        self.assertIsNone(self.unix_time(TOO_LATE))


class ResetReasonTests(unittest.TestCase):
    def reason(self, cause, **constants):
        machine = types.ModuleType("machine")
        for name, value in constants.items():
            setattr(machine, name, value)
        machine.reset_cause = lambda: cause
        with mock.patch.dict(sys.modules, {"machine": machine}):
            return bare_hardware().reset_reason()

    def test_watchdog(self):
        self.assertEqual(self.reason(3, PWRON_RESET=1, WDT_RESET=3), "watchdog")

    def test_power_on(self):
        self.assertEqual(self.reason(1, PWRON_RESET=1, WDT_RESET=3), "poweron")

    def test_anything_else(self):
        self.assertEqual(self.reason(5, PWRON_RESET=1, WDT_RESET=3), "other")

    def test_a_port_without_the_constants_says_other(self):
        self.assertEqual(self.reason(3), "other")


class FileTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.dir.name, "boot_count.txt")

    def tearDown(self):
        self.dir.cleanup()

    def test_read_text_returns_the_whole_file(self):
        with open(self.path, "w") as f:
            f.write("41\n")
        self.assertEqual(main._read_text(self.path), "41\n")

    def test_read_text_returns_every_line_of_a_certificate_file(self):
        # main() reads root_ca.pem through _read_text. A PEM file is many lines
        # and may hold two roots, so every line has to come back
        first_der, first = certificate_pem(300, 0x11)
        second_der, second = certificate_pem(500, 0x22)
        text = first + "\n" + second
        path = os.path.join(self.dir.name, "root_ca.pem")
        with open(path, "w") as f:
            f.write(text)
        self.assertGreater(text.count("\n"), 20)
        self.assertEqual(main._read_text(path), text)
        self.assertEqual(node.pem_to_ders(main._read_text(path)), [first_der, second_der])

    def test_read_text_of_a_missing_file_raises(self):
        # node.next_boot and the start-up checks rely on the error to tell a
        # first boot from a file that is there
        with self.assertRaises(OSError):
            main._read_text(self.path)

    def test_write_then_read_round_trips_and_leaves_no_temporary_file(self):
        main._write_text(self.path, "7")
        main._write_text(self.path, "8")
        self.assertEqual(main._read_text(self.path), "8")
        self.assertEqual(os.listdir(self.dir.name), ["boot_count.txt"])

    def test_a_failed_write_leaves_the_old_value(self):
        main._write_text(self.path, "7")
        with mock.patch.object(main.os, "rename", side_effect=OSError("flash full")):
            with self.assertRaises(OSError):
                main._write_text(self.path, "8")
        self.assertEqual(main._read_text(self.path), "7")

    def test_save_boot_reports_failure_instead_of_raising(self):
        hw = bare_hardware()
        with mock.patch.object(main, "_write_text", side_effect=OSError("flash full")):
            self.assertFalse(hw.save_boot(9))
        with mock.patch.object(main, "_write_text"):
            self.assertTrue(hw.save_boot(9))


class SleepTests(unittest.TestCase):
    """sleep_ms sleeps in slices of at most 250 ms and feeds after each, so a
    wait of any length never lets the watchdog run out."""

    def sleep(self, ms):
        slices = []
        hw = bare_hardware()
        with mock.patch.object(main, "time", types.SimpleNamespace(sleep_ms=slices.append)):
            hw.sleep_ms(ms)
        return slices, hw.wdt.feeds

    def test_a_second_is_four_fed_slices(self):
        # the main loop's pause between passes
        self.assertEqual(self.sleep(1000), ([250, 250, 250, 250], 4))

    def test_a_remainder_is_its_own_slice(self):
        self.assertEqual(self.sleep(600), ([250, 250, 100], 3))

    def test_a_short_sleep_is_one_slice(self):
        self.assertEqual(self.sleep(1), ([1], 1))

    def test_nothing_to_sleep_does_nothing(self):
        self.assertEqual(self.sleep(0), ([], 0))

    def test_a_long_wait_is_fed_throughout(self):
        slices, feeds = self.sleep(config.BACKOFF_CAP_S * 1000)
        self.assertEqual(sum(slices), config.BACKOFF_CAP_S * 1000)
        self.assertEqual(feeds, len(slices))
        self.assertEqual(max(slices), 250)
        self.assertLess(max(slices), config.WDT_TIMEOUT_MS)


class WifiAdapterTests(unittest.TestCase):
    """Hardware.wifi_connect turns a failed join into False for node.Node."""

    def connect(self, outcome):
        calls = []

        def connect_wifi(ssid, password, timeout_s, feed):
            calls.append((ssid, password, timeout_s, feed))
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        module = types.ModuleType("wifi_connect")
        module.connect_wifi = connect_wifi
        hw = bare_hardware()
        hw.wlan = None
        # obviously fake settings, so a failure message can never show a real one
        with mock.patch.dict(sys.modules, {"wifi_connect": module}), \
                mock.patch.multiple(config, WIFI_SSID="bench-network", WIFI_PASS="not-a-real-pass",
                                    WIFI_CONNECT_TIMEOUT_S=20), \
                mock.patch("builtins.print"):
            ok = hw.wifi_connect()
        return ok, hw, calls

    def test_a_join_keeps_the_interface_and_passes_the_settings(self):
        wlan = object()
        ok, hw, calls = self.connect(wlan)
        self.assertTrue(ok)
        self.assertIs(hw.wlan, wlan)
        self.assertEqual(len(calls), 1)
        ssid, password, timeout_s, feed = calls[0]
        self.assertEqual((ssid, password, timeout_s), ("bench-network", "not-a-real-pass", 20))
        # the join is handed the board's own feed, so a long join keeps the watchdog fed
        feed()
        self.assertEqual(hw.wdt.feeds, 1)

    def test_a_join_that_times_out_gives_false(self):
        ok, hw, calls = self.connect(RuntimeError("Wi-Fi connection timeout after 20s"))
        self.assertFalse(ok)
        self.assertIsNone(hw.wlan)
        self.assertEqual(len(calls), 1)


class ResetMarkerTests(unittest.TestCase):
    def test_the_marker_is_set_back_to_zero(self):
        writes = []
        with mock.patch.object(main, "_write_text", lambda path, text: writes.append((path, text))):
            bare_hardware().clear_reset_marker()
        self.assertEqual(writes, [(config.RESET_COUNT_FILE, "0")])

    def test_a_failed_write_is_not_raised(self):
        # worn or full flash must not stop the node from running
        with mock.patch.object(main, "_write_text", side_effect=OSError("flash full")):
            self.assertIsNone(bare_hardware().clear_reset_marker())


class SensorAndDisplayTests(unittest.TestCase):
    """read_bme and show make their driver on first use and drop it after a
    failure, so a loose wire at boot or later is retried with a fresh driver."""

    def setUp(self):
        self.hw = bare_hardware()
        self.hw.i2c = object()
        self.hw._bme = None
        self.hw._oled = None

    def bme_module(self, outcomes):
        """bme280 stand-in. Each BME280 made records its bus and each read takes
        the next outcome: a raw (t, p, h) tuple or an exception to raise. An
        exception marked at_creation is raised by the constructor instead, as
        when the sensor does not answer at all."""
        made = []

        class BME280:
            def __init__(self, i2c):
                outcome = outcomes[0]
                if isinstance(outcome, Exception) and getattr(outcome, "at_creation", False):
                    outcomes.pop(0)
                    raise outcome
                made.append(i2c)

            def read_compensated_data(self):
                outcome = outcomes.pop(0)
                if isinstance(outcome, Exception):
                    raise outcome
                return outcome

        module = types.ModuleType("bme280")
        module.BME280 = BME280
        return module, made

    def read(self, module):
        with mock.patch.dict(sys.modules, {"bme280": module}):
            return self.hw.read_bme()

    def test_the_sensor_is_made_once_and_kept(self):
        raw = (2508, 25767233, 48000)
        module, made = self.bme_module([raw, raw])
        self.assertEqual(self.read(module), readings.convert_reading(*raw))
        self.assertEqual(self.read(module), readings.convert_reading(*raw))
        self.assertEqual(made, [self.hw.i2c])

    def test_a_failed_read_drops_the_sensor_and_the_next_read_makes_a_new_one(self):
        # today's driver raises OSError from the bus. A failure of any other
        # kind must drop the sensor as well, so a driver left in a bad state
        # is never kept
        for failure in (OSError("bus error"), ValueError("implausible reading")):
            with self.subTest(failure=type(failure).__name__):
                self.hw._bme = None
                raw = (2508, 25767233, None)
                module, made = self.bme_module([raw, failure, raw])
                self.read(module)
                with self.assertRaises(type(failure)):
                    self.read(module)
                self.assertIsNone(self.hw._bme)
                self.assertEqual(self.read(module), readings.convert_reading(*raw))
                self.assertEqual(len(made), 2)

    def test_a_sensor_that_cannot_be_made_is_tried_again(self):
        missing = OSError("no answer at 0x76")
        missing.at_creation = True
        raw = (2508, 25767233, 48000)
        module, made = self.bme_module([missing, raw])
        with self.assertRaises(OSError):
            self.read(module)
        self.assertIsNone(self.hw._bme)
        self.assertEqual(self.read(module), readings.convert_reading(*raw))
        self.assertEqual(made, [self.hw.i2c])

    def display_module(self, fail_on_show):
        """ssd1306 stand-in that logs what is drawn and fails on chosen show() calls."""
        log = []
        shows = []

        class SSD1306_I2C:
            def __init__(self, width, height, i2c, addr):
                log.append(("made", width, height, i2c, addr))

            def fill(self, colour):
                log.append(("fill", colour))

            def text(self, string, x, y):
                log.append(("text", string, x, y))

            def show(self):
                shows.append(1)
                if len(shows) in fail_on_show:
                    raise OSError("display not answering")
                log.append(("show",))

        module = types.ModuleType("ssd1306")
        module.SSD1306_I2C = SSD1306_I2C
        return module, log

    def show(self, module, lines):
        with mock.patch.dict(sys.modules, {"ssd1306": module}):
            self.hw.show(lines)

    def test_the_header_and_each_line_are_drawn_in_order(self):
        # node.Node passes the three reading lines and its status line, then
        # in plain HTTP mode a warning: five lines, built here the same way
        shown = readings.display_lines(25.08, 44.87, 1006.56, 1234)
        lines = shown + (node.status_text(201), "PLAIN HTTP!")
        self.assertEqual(len(lines), 5)
        module, log = self.display_module(fail_on_show=())
        self.show(module, lines)
        self.assertEqual(log, [
            ("made", 128, 64, self.hw.i2c, 0x3C),
            ("fill", 0),
            ("text", "PHAEMOS", 0, 0),
            ("text", lines[0], 0, 10),
            ("text", lines[1], 0, 20),
            ("text", lines[2], 0, 30),
            ("text", "POST OK", 0, 40),
            ("text", "PLAIN HTTP!", 0, 50),
            ("show",),
        ])

    def test_a_failed_show_drops_the_display_and_the_next_call_makes_a_new_one(self):
        module, log = self.display_module(fail_on_show=(2,))
        self.show(module, ("one",))
        with self.assertRaises(OSError):
            self.show(module, ("two",))
        self.assertIsNone(self.hw._oled)
        self.show(module, ("three",))
        self.assertEqual([entry for entry in log if entry[0] == "made"],
                         [("made", 128, 64, self.hw.i2c, 0x3C)] * 2)
        self.assertEqual(log[-1], ("show",))


class LoaderTests(unittest.TestCase):
    def test_loading_main_starts_nothing(self):
        # the loader ran at import: no watchdog, no network and no loop
        self.assertTrue(callable(main.main))
        self.assertTrue(hasattr(main, "Hardware"))


if __name__ == "__main__":
    unittest.main()
