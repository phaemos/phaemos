"""Host tests for tools/provision.py with a scripted serial port in place of pyserial.

Run from this folder: python -m unittest discover -v

The scripted port stands in for a hub that runs comms/provision.cpp. It answers each command the
way the console does, answers SHOW in the console's format and mixes in the hub's own log lines.
Like the console it drops an error reply that comes less than a second after the last one it
wrote. A real hub handles a line on its next loop pass, which can come seconds after the line
arrives, so the port takes the worst case: the last error reply was written just before the
script read it and the next line is handled the moment it is written. A fake clock moves with
the script's pauses and with every read that times out. Nothing here talks to a hub.
"""

import getpass
import io
import sys
import types
import unittest
from contextlib import redirect_stdout
from unittest import mock

import provision

SSID_PROMPT = "Wi-Fi network name: "
PASS_PROMPT = "Wi-Fi password (blank for an open network): "
URL_PROMPT = "API address (https://host/api/v1/telemetry, no slash at the end): "
ID_PROMPT = "Device id: "
KEY_PROMPT = "Device key: "

# what a hub prints when it restarts: the boot ROM's first lines
RESTART = [
    b"ets Jul 29 2019 12:21:46\r\n",
    b"rst:0xc (SW_CPU_RESET),boot:0x13 (SPI_FAST_FLASH_BOOT)\r\n",
]
# what esp32.ino prints after "OK saving and restarting" when the store fails
STORE_FAILED = (
    b"ERR the credentials could not be stored (this build may use compiled secrets)\r\n"
)
NOT_ASCII = "Use printable ASCII only."
WAITING = "Waiting for a hub on /dev/fake0. With no hub there this takes about three minutes.\n"
# escape sequences that clear the screen and set the clipboard, with a bell
HOSTILE = b"\x1b]52;c;aGk=\x07\x1b[2J"


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def sleep(self, seconds):
        self.now += seconds


class ScriptedPort:
    """A pyserial Serial with the calls provision.py makes. read_until returns one queued line.
    With nothing queued it returns b"" once the read timeout has passed on the fake clock, the
    way pyserial does. A port opened with no timeout would wait for ever there, so such a read
    fails the test."""

    instances = []
    clock = None
    prompts = []

    def __init__(self, path, baud, timeout=None):
        self.path = path
        self.baud = baud
        self.timeout = timeout
        self.written = []
        self.queue = []
        self.reads = 0
        self.flushed = False
        self.values = {}
        self.refuse = {}
        self.after_save = list(RESTART)
        self.last_error = None
        self.reply = self.default_reply
        ScriptedPort.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def reset_input_buffer(self):
        self.flushed = True

    def now(self):
        return self.clock.now if self.clock is not None else 0.0

    def default_reply(self, line):
        cmd, _, value = line.partition(" ")
        if cmd == "SHOW":
            shown = {
                name: self.values.get(name, "not set") for name in ("SSID", "URL", "ID")
            }
            hidden = {
                name: "set" if name in self.values else "not set"
                for name in ("PASS", "KEY")
            }
            text = (
                f"SSID {shown['SSID']} | PASS {hidden['PASS']} | ID {shown['ID']}"
                f" | KEY {hidden['KEY']} | URL {shown['URL']}"
            )
            return [b"[WiFi] still connecting\r\n", text.encode() + b"\r\n"]
        if cmd in self.refuse:
            return [self.refuse[cmd].encode() + b"\r\n"]
        if cmd == "SAVE":
            return [b"OK saving and restarting\r\n"] + self.after_save
        if cmd in ("SSID", "PASS", "URL", "ID", "KEY"):
            self.values[cmd] = value
            return [b"[POST] queue empty\r\n", f"OK {cmd} set\r\n".encode()]
        return [b"ERR unknown command. send HELP\r\n"]

    def write(self, data):
        self.written.append(data)
        replied = False
        for out in self.reply(data.decode("ascii").rstrip("\n")):
            if not replied and out.startswith((b"OK", b"ERR", b"SSID ")):
                # the console's own reply. a later line is printed by the sketch itself
                replied = True
                if out.startswith(b"ERR"):
                    if (
                        self.last_error is not None
                        and self.now() - self.last_error < 1.0
                    ):
                        continue
                    # the error reply's time is set when the script reads it
                    self.queue.append((out, "console error"))
                    continue
            self.queue.append(out)
        return len(data)

    def read_until(self, terminator=b"\n"):
        self.reads += 1
        if self.queue:
            out = self.queue.pop(0)
            if isinstance(out, tuple):
                out = out[0]
                self.last_error = self.now()
            return out
        if self.timeout is None:
            raise AssertionError(
                "a read with no timeout waits for ever on a quiet port"
            )
        if self.clock is not None:
            self.clock.now += self.timeout
        return b""


def fake_serial_module(setup=None):
    def open_port(path, baud, timeout=None):
        port = ScriptedPort(path, baud, timeout=timeout)
        if setup is not None:
            setup(port)
        return port

    module = types.ModuleType("serial")
    module.Serial = open_port
    return module


VALUES = {
    SSID_PROMPT: "plant-net",
    URL_PROMPT: "https://api.example.test/api/v1/telemetry",
    ID_PROMPT: "hub-01",
}
SECRETS = {
    PASS_PROMPT: "fake-pass-123",
    KEY_PROMPT: "fake-key-0123456789abcdef",
}


def run_main(
    values=None,
    secrets=None,
    save="y",
    argv=("provision.py", "/dev/fake0"),
    setup=None,
    hidden=None,
):
    """Runs main() with scripted answers and returns (exit code, printed text, the port or None).
    setup is called with the port when it opens. hidden stands in for getpass.getpass."""
    answers = {**VALUES, **SECRETS, **(values or {}), **(secrets or {})}
    ScriptedPort.instances = []
    clock = FakeClock()
    ScriptedPort.clock = clock
    prompts = []
    ScriptedPort.prompts = prompts

    def fake_input(prompt):
        prompts.append(prompt)
        if prompt.startswith("Save these"):
            return save
        return answers[prompt]

    def fake_getpass(prompt):
        prompts.append(prompt)
        return answers[prompt]

    out = io.StringIO()
    with (
        mock.patch.dict(sys.modules, {"serial": fake_serial_module(setup)}),
        mock.patch.object(sys, "argv", list(argv)),
        mock.patch("builtins.input", side_effect=fake_input),
        mock.patch("getpass.getpass", side_effect=hidden or fake_getpass),
        mock.patch("time.sleep", side_effect=clock.sleep),
        redirect_stdout(out),
    ):
        code = provision.main()
    port = ScriptedPort.instances[0] if ScriptedPort.instances else None
    return code, out.getvalue(), port


def problem(cmd, value):
    """The script's verdict on one value, found the way main() finds it."""
    for _, name, _, field_cmd, rule in provision.FIELDS:
        if field_cmd == cmd:
            return provision.value_problem(name, value, rule)
    raise KeyError(cmd)


class ReplyLineTest(unittest.TestCase):
    def port_with(self, lines):
        port = ScriptedPort("/dev/fake0", 115200, timeout=2)
        port.queue = list(lines)
        return port

    def test_skips_log_lines(self):
        port = self.port_with(
            [b"[MQ2] warm-up finished\r\n", b"[POST] 201\r\n", b"OK SSID set\r\n"]
        )
        self.assertEqual(provision.reply_line(port), "OK SSID set")

    def test_error_and_show_replies(self):
        self.assertEqual(
            provision.reply_line(
                self.port_with([b"ERR unknown command. send HELP\r\n"])
            ),
            "ERR unknown command. send HELP",
        )
        show = b"SSID plant-net | PASS not set | ID not set | KEY not set | URL not set\r\n"
        self.assertEqual(
            provision.reply_line(self.port_with([show])),
            "SSID plant-net | PASS not set | ID not set | KEY not set | URL not set",
        )

    def test_gives_up_after_forty_reads(self):
        port = self.port_with([b"[log] line\r\n"] * 50 + [b"OK late\r\n"])
        self.assertEqual(provision.reply_line(port), "no reply from the hub")
        self.assertEqual(port.reads, 40)

    def test_reply_on_the_fortieth_read_is_taken(self):
        port = self.port_with([b"[log] line\r\n"] * 39 + [b"OK SSID set\r\n"])
        self.assertEqual(provision.reply_line(port), "OK SSID set")

    def test_silent_hub(self):
        self.assertEqual(
            provision.reply_line(self.port_with([])), "no reply from the hub"
        )

    def test_bytes_that_are_not_ascii_do_not_crash(self):
        port = self.port_with([b"\xff\xfe noise\r\n", b"OK URL set\r\n"])
        self.assertEqual(provision.reply_line(port), "OK URL set")

    def test_a_log_line_that_contains_ok_is_still_skipped(self):
        port = self.port_with([b"[WiFi] link OK\r\n", b"OK ID set\r\n"])
        self.assertEqual(provision.reply_line(port), "OK ID set")

    def test_control_characters_reach_the_terminal_as_question_marks(self):
        # a device on the wrong port could otherwise clear the screen or set the clipboard
        port = self.port_with([b"OK \x1b]52;c;aGk=\x07\x1b[2J done\r\n"])
        self.assertEqual(provision.reply_line(port), "OK ?]52;c;aGk=??[2J done")
        port = self.port_with([b"\x1b[2KOK ID set\r\n", b"OK KEY set\x9b\r\n"])
        self.assertEqual(provision.reply_line(port), "OK KEY set?")

    def test_only_the_reply_asked_for_is_taken(self):
        show = (
            b"SSID not set | PASS not set | ID not set | KEY not set | URL not set\r\n"
        )
        port = self.port_with(
            [b"ERR unknown command. send HELP\r\n", b"OK SSID set\r\n", show]
        )
        self.assertEqual(
            provision.reply_line(port, ("SSID ",)),
            "SSID not set | PASS not set | ID not set | KEY not set | URL not set",
        )


class ShowReplyTest(unittest.TestCase):
    def test_network_name_length_is_the_hubs(self):
        tail = " | PASS not set | ID not set | KEY not set | URL not set"
        for length, hub in ((1, True), (32, True), (33, False)):
            with self.subTest(length=length):
                text = "SSID " + "n" * length + tail
                self.assertEqual(provision.is_show_reply(text), hub)


class PrintableTest(unittest.TestCase):
    def test_range(self):
        self.assertTrue(provision.printable_ascii(""))
        self.assertTrue(provision.printable_ascii(" ~azAZ09-_./"))
        for bad in ("caf\u00e9", "tab\there", "new\nline", "\x7f", "\x1f", "\u2014"):
            self.assertFalse(provision.printable_ascii(bad), repr(bad))


# one value either side of every limit in comms/provision.h and comms/http_parse.cpp
LONGEST_ADDRESS = "https://" + "a" * 63 + ":65535/" + "p" * 81
RULES = {
    "SSID": (
        ["a", "x" * 32, "plant net", " ~!#"],
        ["", "x" * 33],
    ),
    "PASS": (
        ["", "x" * 8, "x" * 63, "pass word 123"],
        ["x", "x" * 7, "x" * 64],
    ),
    "URL": (
        [
            "https://api.example.test/api/v1/telemetry",
            "https://h",
            "https://h:1/x",
            "https://h:65535/x",
            "https://h:0443/x",
            "https://a_b-c.d/x",
            "https://" + "a" * 63 + "/x",
            "https://h/" + "p" * 94,
            "https://h/p?q=1&r=%20#f",
            LONGEST_ADDRESS,
            # only the hub knows whether it was built to allow http://
            "http://api.example.test/api/v1/telemetry",
            "http://192.168.1.10:8000/api/v1/telemetry",
            # not an IP address by the hub's own test
            "https://192.168.1/x",
            "https://1234.1.1.1/x",
            "https://1.2.3.4a/x",
        ],
        [
            "https://api.example.test/api/v1/telemetry/",
            "ftp://h/x",
            "HTTPS://h/x",
            "h/x",
            "https:/h/x",
            "https://",
            "https:///x",
            "https://:443/x",
            "https://h:/x",
            "https://h:0/x",
            "https://h:65536/x",
            "https://h:44a/x",
            "https://h:443:1/x",
            "https://" + "a" * 64 + "/x",
            "https://user@h/x",
            "https://[::1]/x",
            "https://h/a b",
            "https://h/" + "p" * 95,
            "https://192.168.1.10/x",
            "https://192.168.1.10:8443/x",
            LONGEST_ADDRESS + "p",
        ],
    ),
    "ID": (
        ["a", "x" * 39, "hub-01_A"],
        ["", "x" * 40, "hub.01", "hub 01", "hub/01", "hub:01"],
    ),
    "KEY": (
        ["x" * 16, "x" * 96, "AZaz09-_.~+/=xyz"],
        [
            "x" * 15,
            "x" * 97,
            "fake-key-0123456789!",
            "fake key 0123456789",
            "fake-key:0123456789",
        ],
    ),
}


class ValueRuleTest(unittest.TestCase):
    def test_limits(self):
        self.assertEqual(len(LONGEST_ADDRESS), 159)
        for cmd, (accepted, refused) in RULES.items():
            for value in accepted:
                self.assertIsNone(problem(cmd, value), f"{cmd} {value!r}")
            for value in refused:
                self.assertIsNotNone(problem(cmd, value), f"{cmd} {value!r}")

    def test_ascii_comes_first(self):
        for cmd in ("SSID", "PASS", "URL", "ID", "KEY"):
            self.assertIn(NOT_ASCII, problem(cmd, "caf\u00e9"))


class MainTest(unittest.TestCase):
    def test_usage_without_a_port(self):
        code, out, port = run_main(argv=("provision.py",))
        self.assertEqual(code, 2)
        self.assertIn("usage", out)
        self.assertIsNone(port)

    def test_usage_with_more_than_one_port(self):
        code, out, port = run_main(argv=("provision.py", "/dev/fake0", "/dev/fake1"))
        self.assertEqual(code, 2)
        self.assertIn("usage", out)
        self.assertIsNone(port)

    def test_without_pyserial(self):
        out = io.StringIO()
        with (
            mock.patch.dict(sys.modules, {"serial": None}),
            mock.patch.object(sys, "argv", ["provision.py", "/dev/fake0"]),
            redirect_stdout(out),
        ):
            self.assertEqual(provision.main(), 2)
        self.assertIn("pyserial is not installed", out.getvalue())

    def test_sends_every_value_then_saves(self):
        code, out, port = run_main()
        self.assertEqual(code, 0)
        self.assertEqual(port.path, "/dev/fake0")
        self.assertEqual(port.baud, 115200)
        # with no timeout a read would wait for ever on a quiet hub
        self.assertEqual(port.timeout, 2)
        self.assertTrue(port.flushed)
        self.assertEqual(
            port.written,
            [
                b"SHOW\n",
                b"SSID plant-net\n",
                b"PASS fake-pass-123\n",
                b"URL https://api.example.test/api/v1/telemetry\n",
                b"ID hub-01\n",
                b"KEY fake-key-0123456789abcdef\n",
                b"SHOW\n",
                b"SAVE\n",
            ],
        )
        self.assertIn(
            "SSID plant-net | PASS set | ID hub-01 | KEY set"
            " | URL https://api.example.test/api/v1/telemetry",
            out,
        )
        self.assertIn("OK saving and restarting", out)

    def test_not_saved_unless_asked(self):
        for answer in ("", "n", "no", "yes please"):
            code, out, port = run_main(save=answer)
            self.assertEqual(code, 0)
            self.assertNotIn(b"SAVE\n", port.written)
            self.assertIn("Not saved.", out)
        code, out, port = run_main(save=" Y ")
        self.assertIn(b"SAVE\n", port.written)

    def test_secrets_never_printed(self):
        code, out, port = run_main()
        self.assertNotIn("fake-pass-123", out)
        self.assertNotIn("fake-key-0123456789abcdef", out)

    def test_open_network_sends_an_empty_password(self):
        code, out, port = run_main(secrets={PASS_PROMPT: ""})
        self.assertEqual(code, 0)
        self.assertIn(b"PASS \n", port.written)

    def test_trailing_slash_refused_before_the_port_opens(self):
        code, out, port = run_main(
            values={URL_PROMPT: "https://api.example.test/api/v1/telemetry/"}
        )
        self.assertEqual(code, 2)
        self.assertIn("must not end in a slash", out)
        self.assertIsNone(port)

    def test_value_the_hub_cannot_take_is_refused_before_anything_is_sent(self):
        # a non-ASCII network name used to raise UnicodeEncodeError on the first write, a traceback
        # with the port open. now nothing is sent and the value is not echoed
        code, out, port = run_main(values={SSID_PROMPT: "caf\u00e9-net"})
        self.assertEqual(code, 2)
        self.assertIsNone(port)
        self.assertEqual(
            out,
            f"The network name holds a character outside printable ASCII. {NOT_ASCII}\n",
        )
        self.assertNotIn("\u00e9", out)

    def test_bad_secret_is_refused_without_echo(self):
        code, out, port = run_main(
            secrets={KEY_PROMPT: "fake-key-\u00a3\u00a3\u00a3-0123456789"}
        )
        self.assertEqual(code, 2)
        self.assertIsNone(port)
        self.assertEqual(
            out,
            f"The device key holds a character outside printable ASCII. {NOT_ASCII}\n",
        )
        self.assertNotIn("\u00a3", out)

    def test_every_answer_is_checked_before_the_port_opens(self):
        # before the check such a character raised UnicodeEncodeError on the write of that
        # answer, with the port open and every answer before it already sent
        bad = [
            (SSID_PROMPT, "network name", "caf\u00e9-net"),
            (PASS_PROMPT, "password", "fake-pass-\u00a3\u00a3\u00a3"),
            (URL_PROMPT, "API address", "https://api.example.test/caf\u00e9"),
            (ID_PROMPT, "device id", "hub-\u00e9"),
            (KEY_PROMPT, "device key", "fake-key-\u00a3\u00a3\u00a3-0123456789"),
        ]
        for prompt, name, value in bad:
            with self.subTest(name):
                code, out, port = run_main(values={prompt: value})
                self.assertEqual(code, 2)
                self.assertIsNone(port)
                self.assertEqual(
                    out,
                    f"The {name} holds a character outside printable ASCII. {NOT_ASCII}\n",
                )
                self.assertNotIn("\u00e9", out)
                self.assertNotIn("\u00a3", out)

    def test_a_value_the_hub_would_refuse_stops_before_the_port_opens(self):
        bad = [
            (
                SSID_PROMPT,
                "x" * 33,
                "The network name must be 1 to 32 characters long.",
            ),
            (
                PASS_PROMPT,
                "seven77",
                "The password must be blank for an open network or 8 to 63 characters long.",
            ),
            (
                URL_PROMPT,
                "https://192.168.1.10/api/v1/telemetry",
                "An https:// address needs a host name. The hub refuses an IP address there.",
            ),
            (
                ID_PROMPT,
                "hub.01",
                "The device id must be 1 to 39 letters, digits, hyphens or underscores.",
            ),
            (
                KEY_PROMPT,
                "fake key 0123456789",
                "The device key must be 16 to 96 characters long, using letters, digits"
                " and - _ . ~ + / = only.",
            ),
        ]
        for prompt, value, message in bad:
            with self.subTest(prompt):
                code, out, port = run_main(values={prompt: value})
                self.assertEqual(code, 2)
                self.assertIsNone(port)
                self.assertEqual(out, message + "\n")

    def test_nothing_secret_goes_to_a_port_without_a_hub(self):
        # SHOW goes first and twice at most. nothing else is sent unless the hub's SHOW reply
        # comes back
        devices = {
            "silent": lambda line: [],
            "echoes what it reads": lambda line: [line.encode() + b"\r\n"],
            "a modem that answers OK": lambda line: [b"OK\r\n"],
            "other firmware": lambda line: [
                b"ERR unknown command\r\n",
                b"[log] tick\r\n",
            ],
            # a sketch that logs its Wi-Fi join on a line that starts the way SHOW's reply does
            "a log line that starts with SSID": lambda line: [
                b"SSID homenet connected, RSSI -61\r\n"
            ],
            "the old order of SHOW": lambda line: [
                b"SSID homenet | PASS set | URL https://h/x | ID hub-01 | KEY set\r\n"
            ],
        }
        for kind, reply in devices.items():
            with self.subTest(kind):
                code, out, port = run_main(
                    setup=lambda port, r=reply: setattr(port, "reply", r)
                )
                self.assertEqual(code, 1)
                self.assertEqual(port.written, [b"SHOW\n", b"SHOW\n"])
                self.assertEqual(
                    out,
                    WAITING
                    + "No hub answered on /dev/fake0, so nothing was sent. Check the port.\n",
                )

    def test_a_hub_log_line_that_starts_with_ssid_is_skipped(self):
        def logs_its_join(port):
            answer = port.reply

            def reply(line):
                return [b"SSID plant-net joined, RSSI -61\r\n"] + answer(line)

            port.reply = reply

        code, out, port = run_main(setup=logs_its_join)
        self.assertEqual(code, 0)
        self.assertEqual(port.written[:2], [b"SHOW\n", b"SSID plant-net\n"])
        # the SHOW printed after the values is the hub's reply and not the log line
        self.assertIn(
            "SSID plant-net | PASS set | ID hub-01 | KEY set | URL https://", out
        )
        self.assertNotIn("joined", out)

    def test_a_hub_with_a_network_name_at_either_limit_is_provisioned_again(self):
        # the hub takes a network name of 1 to 32 characters (PROV_SSID_MAX), so its SHOW
        # reply is a hub's whichever of those it has stored
        for stored in ("n", "n" * 32):
            with self.subTest(length=len(stored)):

                def already_provisioned(port, stored=stored):
                    port.values.update(
                        {"SSID": stored, "PASS": "old", "ID": "hub-00", "KEY": "old"}
                    )

                code, out, port = run_main(setup=already_provisioned)
                self.assertEqual(code, 0)
                self.assertEqual(port.written[:2], [b"SHOW\n", b"SSID plant-net\n"])
                self.assertIn(b"SAVE\n", port.written)

    def test_a_hub_that_restarts_as_the_port_opens_answers_the_second_show(self):
        def restarting(port):
            answer = port.reply
            lost = []

            def reply(line):
                if not lost:
                    lost.append(line)
                    return list(RESTART)
                return answer(line)

            port.reply = reply

        code, out, port = run_main(setup=restarting)
        self.assertEqual(code, 0)
        self.assertEqual(port.written[:3], [b"SHOW\n", b"SHOW\n", b"SSID plant-net\n"])
        self.assertIn(b"SAVE\n", port.written)

    def test_error_reply_is_shown(self):
        original = ScriptedPort.default_reply

        def reply(port, line):
            if line.startswith("ID "):
                return [b"ERR ID must be 1 to 39 letters, digits, - or _\r\n"]
            return original(port, line)

        with mock.patch.object(ScriptedPort, "default_reply", reply):
            code, out, port = run_main(save="n")
        self.assertIn("ERR ID must be", out)
        # a refused value is never saved and SAVE is not offered
        self.assertEqual(code, 1)
        self.assertIn("Not saved: the hub did not accept every value.", out)
        self.assertNotIn(b"SAVE\n", port.written)

    def test_a_refusal_is_never_dropped(self):
        # the console drops an error reply that comes within a second of the last one. two
        # refusals in a row (here from a hub that refuses http:// and has a stricter id rule
        # than the script) used to leave the second one unanswered: 80 s of reads, then
        # "no reply from the hub"
        def refuse_two(port):
            port.refuse = {
                "URL": "ERR URL must be an https:// address with a host name",
                "ID": "ERR ID must be 1 to 39 letters, digits, - or _",
            }

        code, out, port = run_main(
            values={URL_PROMPT: "http://api.example.test/api/v1/telemetry"},
            setup=refuse_two,
        )
        self.assertEqual(code, 1)
        self.assertIn("ERR URL must be an https:// address with a host name", out)
        self.assertIn("ERR ID must be 1 to 39 letters, digits, - or _", out)
        self.assertNotIn("no reply from the hub", out)
        self.assertIn("Not saved: the hub did not accept every value.", out)
        self.assertNotIn(b"SAVE\n", port.written)
        self.assertLess(port.clock.now, 10)

    def test_a_refusal_after_a_slow_loop_pass_is_never_dropped(self):
        # the hub handles a line on its next loop pass. here the URL line waits half a second
        # behind a reading pass, so its refusal is written 0.5 s after the line and read just
        # after that. the ID refusal must still come a second or more later
        def slow_url(port):
            port.refuse = {
                "URL": "ERR URL must be an https:// address with a host name",
                "ID": "ERR ID must be 1 to 39 letters, digits, - or _",
            }
            answer = port.reply

            def reply(line):
                if line.startswith("URL "):
                    port.clock.now += 0.5
                return answer(line)

            port.reply = reply

        code, out, port = run_main(
            values={URL_PROMPT: "http://api.example.test/api/v1/telemetry"},
            setup=slow_url,
        )
        self.assertEqual(code, 1)
        self.assertIn("ERR URL must be an https:// address with a host name", out)
        self.assertIn("ERR ID must be 1 to 39 letters, digits, - or _", out)
        self.assertNotIn("no reply from the hub", out)

    def test_a_value_answered_by_silence_is_not_accepted(self):
        # a hub that says nothing to a value has not confirmed it. if it still holds an earlier
        # value that was never saved, SAVE would store that one
        for cmd in ("SSID", "PASS", "URL", "ID", "KEY"):
            with self.subTest(cmd):

                def silent_on(port, cmd=cmd):
                    answer = port.reply

                    def reply(line):
                        if line.startswith(cmd + " "):
                            return [b"[POST] queue empty\r\n"]
                        return answer(line)

                    port.reply = reply

                code, out, port = run_main(setup=silent_on)
                self.assertEqual(code, 1)
                self.assertIn("no reply from the hub", out)
                self.assertIn("Not saved: the hub did not accept every value.", out)
                self.assertNotIn(b"SAVE\n", port.written)
                self.assertNotIn("Save these", "".join(ScriptedPort.prompts))

    def test_a_save_answered_by_silence_is_a_failure(self):
        def silent_save(port):
            answer = port.reply

            def reply(line):
                return [] if line == "SAVE" else answer(line)

            port.reply = reply

        code, out, port = run_main(setup=silent_save)
        self.assertEqual(code, 1)
        self.assertIn(b"SAVE\n", port.written)
        self.assertTrue(out.endswith("no reply from the hub\n"), out)

    def test_each_answer_is_checked_before_the_next_is_asked(self):
        order = [SSID_PROMPT, PASS_PROMPT, URL_PROMPT, ID_PROMPT, KEY_PROMPT]
        bad = {
            SSID_PROMPT: "x" * 33,
            PASS_PROMPT: "seven77",
            URL_PROMPT: "https://192.168.1.10/api/v1/telemetry",
            ID_PROMPT: "hub.01",
            KEY_PROMPT: "fake key 0123456789",
        }
        for n, prompt in enumerate(order):
            with self.subTest(prompt):
                code, out, port = run_main(values={prompt: bad[prompt]})
                self.assertEqual(code, 2)
                self.assertIsNone(port)
                self.assertEqual(ScriptedPort.prompts, order[: n + 1])

    def test_waiting_for_the_hub_is_said_before_the_handshake(self):
        code, out, port = run_main()
        self.assertEqual(code, 0)
        self.assertTrue(out.startswith(WAITING), out)

    def test_a_terminal_that_cannot_hide_the_answer_stops_the_run(self):
        # getpass warns and then reads with echo on when it cannot hide the answer. the run must
        # stop before that read
        for prompt, name in ((PASS_PROMPT, "password"), (KEY_PROMPT, "device key")):
            with self.subTest(name):
                stdin = io.StringIO("typed-in-the-open\n")
                stream = io.StringIO()

                def echoing(asked, prompt=prompt, stream=stream):
                    if asked == prompt:
                        return getpass.fallback_getpass(asked, stream)
                    return SECRETS[asked]

                with mock.patch.object(sys, "stdin", stdin):
                    code, out, port = run_main(hidden=echoing)
                self.assertEqual(code, 2)
                self.assertIsNone(port)
                self.assertEqual(stdin.tell(), 0)
                self.assertEqual(stream.getvalue(), "")
                self.assertEqual(
                    out,
                    f"This terminal cannot hide the {name}, so the run stops before it is"
                    " typed. Run the script from a terminal window.\n",
                )

    def test_a_failed_store_is_reported(self):
        def store_fails(port):
            port.after_save = [b"[POST] queue empty\r\n", STORE_FAILED]

        code, out, port = run_main(setup=store_fails)
        self.assertEqual(code, 1)
        self.assertIn("OK saving and restarting", out)
        self.assertIn("ERR the credentials could not be stored", out)

    def test_a_refused_save_is_reported(self):
        def save_refused(port):
            port.refuse = {"SAVE": "ERR a value is not valid. send the values again"}

        code, out, port = run_main(setup=save_refused)
        self.assertEqual(code, 1)
        self.assertIn("ERR a value is not valid. send the values again", out)

    def test_control_characters_from_the_port_are_not_printed(self):
        def hostile(port):
            answer = port.reply

            # the hub's SHOW reply is left alone: the script would not take one with these in it
            def reply(line):
                return [
                    text.replace(b"set", b"set" + HOSTILE)
                    if text.startswith(b"OK")
                    else text
                    for text in answer(line)
                ]

            port.reply = reply

        code, out, port = run_main(setup=hostile)
        self.assertEqual(code, 0)
        self.assertIn("OK SSID set?]52;c;aGk=??[2J", out)
        self.assertNotIn("\x1b", out)
        self.assertNotIn("\x07", out)

    def test_control_characters_after_save_are_not_printed(self):
        # the line after SAVE is read by its own loop, apart from every other reply
        def store_fails_loudly(port):
            port.after_save = [
                b"ERR the credentials could not be stored " + HOSTILE + b"\r\n"
            ]

        code, out, port = run_main(setup=store_fails_loudly)
        self.assertEqual(code, 1)
        self.assertIn("ERR the credentials could not be stored ?]52;c;aGk=??[2J", out)
        self.assertNotIn("\x1b", out)
        self.assertNotIn("\x07", out)


if __name__ == "__main__":
    unittest.main()
