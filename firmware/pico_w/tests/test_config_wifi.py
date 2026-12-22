import importlib.util
import os
import sys
import sysconfig
import types
import unittest
from unittest import mock

from tests import fakes

fakes.install()

import config  # noqa: E402
import wifi_connect  # noqa: E402


def stdlib_secrets():
    """CPython's own secrets module, loaded from the standard library by path.

    a plain import finds a node secrets.py first when one sits beside the
    firmware, as it does after the README's deploy step. Loading by path keeps
    these tests the same with or without it and never reads its values."""
    path = os.path.join(sysconfig.get_paths()["stdlib"], "secrets.py")
    spec = importlib.util.spec_from_file_location("stdlib_secrets", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def fresh_config(secrets_module):
    """config.py run again with its `import secrets` answered by secrets_module.

    None makes the import fail, as on a board with no secrets.py."""
    path = os.path.join(fakes.PICO_DIR, "config.py")
    spec = importlib.util.spec_from_file_location("config_under_test", path)
    module = importlib.util.module_from_spec(spec)
    with mock.patch.dict(sys.modules, {"secrets": secrets_module}):
        spec.loader.exec_module(module)
    return module


class SettingTests(unittest.TestCase):
    """config._setting reads secrets.py when it exists and falls back otherwise.

    every test here sets the secrets module itself, so a real secrets.py on
    the desktop neither changes a result nor shows up in a failure message."""

    def setUp(self):
        self._saved = config._secrets

    def tearDown(self):
        config._secrets = self._saved

    def test_no_secrets_module_gives_the_default(self):
        config._secrets = None
        self.assertEqual(config._setting("WIFI_SSID", "fallback"), "fallback")

    def test_a_defined_name_comes_from_secrets(self):
        config._secrets = types.SimpleNamespace(WIFI_SSID="bench-network")
        self.assertEqual(config._setting("WIFI_SSID", "fallback"), "bench-network")

    def test_a_missing_name_gives_the_default(self):
        config._secrets = types.SimpleNamespace(WIFI_SSID="bench-network")
        self.assertEqual(config._setting("API_KEY", config.PLACEHOLDER), config.PLACEHOLDER)

    def test_a_false_value_is_kept_and_not_replaced_by_the_default(self):
        # ALLOW_PLAIN_HTTP = False in secrets.py must stay False. An empty
        # string must stay empty so the start-up check can refuse it
        config._secrets = types.SimpleNamespace(ALLOW_PLAIN_HTTP=False, WIFI_PASS="")
        self.assertIs(config._setting("ALLOW_PLAIN_HTTP", True), False)
        self.assertEqual(config._setting("WIFI_PASS", config.PLACEHOLDER), "")

    def test_the_standard_library_secrets_module_gives_every_default(self):
        # on a desktop with no secrets.py the import finds CPython's own
        # secrets module, which defines none of the node's names
        config._secrets = stdlib_secrets()
        for name in ("WIFI_SSID", "WIFI_PASS", "API_BASE_URL", "DEVICE_ID", "API_KEY", "ALLOW_PLAIN_HTTP"):
            self.assertEqual(config._setting(name, "default"), "default", name)

    def assert_all_placeholders(self, cfg):
        for name in ("WIFI_SSID", "WIFI_PASS", "DEVICE_ID", "API_KEY"):
            self.assertTrue(getattr(cfg, name).startswith(cfg.PLACEHOLDER), name)
        self.assertTrue(cfg.API_BASE_URL.startswith("https://" + cfg.PLACEHOLDER))
        self.assertIs(cfg.ALLOW_PLAIN_HTTP, False)

    def test_module_values_with_no_secrets_module_are_placeholders(self):
        self.assert_all_placeholders(fresh_config(None))

    def test_module_values_with_the_standard_library_module_are_placeholders(self):
        self.assert_all_placeholders(fresh_config(stdlib_secrets()))


class ScriptedWLAN:
    """network.WLAN stand-in that reports connected after a set number of polls."""

    instances = []

    def __init__(self, interface, connected_at=None, already=False):
        self.interface = interface
        self.connected_at = connected_at   # poll count at which it joins, None for never
        self.already = already
        self.calls = []
        self.polls = 0
        self.joined = False
        ScriptedWLAN.instances.append(self)

    def active(self, state=None):
        self.calls.append(("active", state))
        return True

    def isconnected(self):
        if self.already:
            return True
        if not self.joined:
            return False
        self.polls += 1
        return self.connected_at is not None and self.polls > self.connected_at

    def disconnect(self):
        self.calls.append(("disconnect",))
        self.already = False

    def connect(self, ssid, password):
        self.calls.append(("connect", ssid, password))
        self.joined = True

    def ifconfig(self):
        return ("192.0.2.10", "255.255.255.0", "192.0.2.1", "192.0.2.1")


class ConnectWifiTests(unittest.TestCase):
    """The join is polled every half second. The tests check each sleep's
    length as well as the count, because the count alone would pass a poll long
    enough to outlast the watchdog."""

    def run_connect(self, timeout_s=30, feed=None, **wlan_args):
        ScriptedWLAN.instances = []
        sleeps = []
        # sleeps and feeds in the order they happen
        self.events = []

        def make(interface):
            return ScriptedWLAN(interface, **wlan_args)

        def sleep(seconds):
            sleeps.append(seconds)
            self.events.append(seconds)

        def fed():
            self.events.append("feed")
            feed()

        with mock.patch.object(wifi_connect.network, "WLAN", make), \
                mock.patch.object(wifi_connect.time, "sleep", sleep), \
                mock.patch("builtins.print"):
            try:
                result = wifi_connect.connect_wifi("bench-network", "not-a-real-pass", timeout_s,
                                                   None if feed is None else fed)
                error = None
            except RuntimeError as e:
                result, error = None, e
        return result, error, ScriptedWLAN.instances[0], sleeps

    def test_a_quick_join_returns_the_interface(self):
        wlan, error, fake, sleeps = self.run_connect(connected_at=0)
        self.assertIsNone(error)
        self.assertIs(wlan, fake)
        self.assertEqual(fake.interface, wifi_connect.network.STA_IF)
        self.assertEqual(fake.calls[0], ("active", True))
        self.assertIn(("connect", "bench-network", "not-a-real-pass"), fake.calls)
        self.assertEqual(sleeps, [])

    def test_the_interface_is_activated_before_connect(self):
        _, _, fake, _ = self.run_connect(connected_at=0)
        names = [c[0] for c in fake.calls]
        self.assertLess(names.index("active"), names.index("connect"))

    def test_an_existing_connection_is_dropped_first(self):
        _, error, fake, sleeps = self.run_connect(connected_at=0, already=True)
        self.assertIsNone(error)
        names = [c[0] for c in fake.calls]
        self.assertLess(names.index("disconnect"), names.index("connect"))
        self.assertEqual(sleeps, [0.5])

    def test_the_watchdog_is_fed_on_every_poll(self):
        feeds = []
        _, error, _, sleeps = self.run_connect(connected_at=6, feed=lambda: feeds.append(1))
        self.assertIsNone(error)
        self.assertEqual(sleeps, [0.5] * 6)
        self.assertEqual(len(feeds), 6)

    def test_no_feed_function_is_allowed(self):
        _, error, _, sleeps = self.run_connect(connected_at=3, feed=None)
        self.assertIsNone(error)
        self.assertEqual(sleeps, [0.5] * 3)

    def test_a_timeout_raises_and_switches_the_interface_off(self):
        feeds = []
        wlan, error, fake, sleeps = self.run_connect(timeout_s=20, connected_at=None,
                                                    feed=lambda: feeds.append(1))
        self.assertIsNone(wlan)
        self.assertIsInstance(error, RuntimeError)
        self.assertIn("20s", str(error))
        # 20 s in half-second polls is 40 sleeps of 0.5 s, each with a feed
        self.assertEqual(sleeps, [0.5] * 40)
        self.assertEqual(sum(sleeps), 20)
        self.assertEqual(len(feeds), 40)
        self.assertEqual(fake.calls[-1], ("active", False))

    def test_no_wait_between_feeds_comes_near_the_watchdog(self):
        # the longest stretch of sleeping with no feed is one half-second
        # poll, so a join of any length never lets the watchdog run out
        _, error, _, _ = self.run_connect(timeout_s=config.WIFI_CONNECT_TIMEOUT_S, connected_at=None,
                                          feed=lambda: None)
        self.assertIsInstance(error, RuntimeError)
        longest = stretch = 0.0
        for event in self.events:
            if event == "feed":
                stretch = 0.0
            else:
                stretch += event
                longest = max(longest, stretch)
        self.assertEqual(longest, 0.5)
        self.assertLess(longest * 1000, config.WDT_TIMEOUT_MS)

    def test_the_password_is_never_in_the_error(self):
        _, error, _, _ = self.run_connect(timeout_s=1, connected_at=None)
        self.assertNotIn("not-a-real-pass", str(error))

    def test_a_join_on_the_last_poll_still_counts(self):
        # joins after 39 sleeps (19.5 s), just inside a 20 s limit
        _, error, _, sleeps = self.run_connect(timeout_s=20, connected_at=39)
        self.assertIsNone(error)
        self.assertEqual(sleeps, [0.5] * 39)

    def test_a_join_after_the_limit_is_too_late(self):
        _, error, _, sleeps = self.run_connect(timeout_s=20, connected_at=40)
        self.assertIsInstance(error, RuntimeError)
        self.assertEqual(sleeps, [0.5] * 40)


if __name__ == "__main__":
    unittest.main()
