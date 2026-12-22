#!/usr/bin/env python3
"""Provision a PHAEMOS hub over its serial console.

usage: python3 tools/provision.py /dev/cu.usbserial-0001

It asks for the Wi-Fi network, the Wi-Fi password, the API address, the device id and the device
key. Each answer is checked as soon as it is given against the lengths and characters that
comms/provision.h sets out, so a value the hub would refuse stops the run before the port opens.
Only the hub knows whether it was built to allow http://, so it decides that one. The password
and the key are read without echo. When the terminal cannot hide them the run stops before they
are typed. The script then sends SHOW (it carries nothing secret) and sends the values only once
the reply starts the way the hub's SHOW reply does, so a port that does not answer like a hub
never receives them. The password and the key go to the hub and nowhere else.
Nothing is written to a file or printed back. SAVE is offered only when the hub has accepted all
five values. Needs pyserial (pip install pyserial) in your own environment. A terminal program
works as well: see "Provisioning a hub" in README.md.
"""

import getpass
import re
import string
import sys
import time
import warnings

# the console's limits, from comms/provision.h and comms/http_parse.cpp
SSID_MAX = 32
PASS_MIN, PASS_MAX = 8, 63
URL_MAX = 159
HOST_MAX = 63
PATH_MAX = 95
ID_MAX = 39
KEY_MIN, KEY_MAX = 16, 96

DIGITS = frozenset(string.digits)
LETTERS_AND_DIGITS = frozenset(string.ascii_letters + string.digits)
HOST_CHARS = LETTERS_AND_DIGITS | frozenset("._-")
ID_CHARS = LETTERS_AND_DIGITS | frozenset("-_")
KEY_CHARS = LETTERS_AND_DIGITS | frozenset("-_.~+/=")

# the hub writes an error reply at most once a second and drops the rest without a word
# (PROV_ERROR_REPLY_GAP_MS in comms/provision.h). it handles a line on its next loop pass, which
# can be seconds after the line arrives, so the gap is counted from the moment the error reply is
# read. waiting a little longer than a second from then means the next line's reply cannot be the
# one dropped
ERROR_REPLY_GAP_S = 1.1

REPLY_PREFIXES = ("OK", "ERR", "SSID ")
# a value or SAVE is answered with OK or ERR and never with a line that starts "SSID "
VALUE_REPLY = ("OK", "ERR")
NO_REPLY = "no reply from the hub"

# the start of the hub's SHOW reply (comms/provision.cpp): the network name, whether the password
# is set and the id label. a log line that merely starts with "SSID " does not match. the match
# ends within the first 58 characters, well inside the 127 the hub prints
SHOW_REPLY = re.compile(r"SSID .{1,32} \| PASS (set|not set) \| ID ")


def is_show_reply(text: str) -> bool:
    return SHOW_REPLY.match(text) is not None


def shown(raw: bytes) -> str:
    """A line from the port as it may be printed. Anything outside printable ASCII becomes "?",
    so a device on the wrong port cannot move the cursor, clear the screen or set the clipboard
    with escape sequences."""
    text = raw.decode("ascii", errors="replace").strip()
    return "".join(ch if " " <= ch <= "~" else "?" for ch in text)


def reply_line(port, wanted=REPLY_PREFIXES) -> str:
    """The hub also prints its own log lines. Skip them and return the reply to our command.
    wanted is a tuple of prefixes or a test that takes the line."""
    for _ in range(40):
        text = shown(port.read_until(b"\n"))
        if wanted(text) if callable(wanted) else text.startswith(wanted):
            return text
    return NO_REPLY


def printable_ascii(value: str) -> bool:
    """True when every character is printable ASCII (0x20 to 0x7E). The console protocol is ASCII.
    The hub refuses anything else in every field but the address, whose path check lets bytes
    above 0x7F through. Such bytes do not belong in a request path either, so the script refuses
    them in every field before the port is opened."""
    return all(" " <= ch <= "~" for ch in value)


def ssid_problem(value: str):
    if not 1 <= len(value) <= SSID_MAX:
        return "The network name must be 1 to 32 characters long."
    return None


def password_problem(value: str):
    if value and not PASS_MIN <= len(value) <= PASS_MAX:
        return (
            "The password must be blank for an open network or 8 to 63 characters long."
        )
    return None


def is_ip_address(host: str) -> bool:
    """The same test as httpHostIsIp: four groups of one to three digits."""
    groups = host.split(".")
    return len(groups) == 4 and all(
        1 <= len(g) <= 3 and set(g) <= DIGITS for g in groups
    )


def address_problem(value: str):
    if value.endswith("/"):
        return (
            "The address must not end in a slash: the server answers 404 for it. "
            "Leave the slash off."
        )
    # the whole address has to fit the hub's 159-character field, whatever the host and path limits allow
    if len(value) > URL_MAX:
        return "The API address must be at most 159 characters long."
    scheme, sep, rest = value.partition("://")
    if not sep or scheme not in ("https", "http"):
        return "The API address must start with https:// (http:// works only on a bench build)."
    authority, slash, path = rest.partition("/")
    host, colon, port = authority.partition(":")
    if not host or len(host) > HOST_MAX or not set(host) <= HOST_CHARS:
        return (
            "The host name in the API address must be 1 to 63 letters, digits, dots, "
            "hyphens or underscores."
        )
    if colon and (not port or not set(port) <= DIGITS or not 1 <= int(port) <= 65535):
        return "The port in the API address must be a number from 1 to 65535."
    if len(slash + path) > PATH_MAX or " " in path:
        return "The path in the API address must be at most 95 characters long with no spaces."
    if scheme == "https" and is_ip_address(host):
        return "An https:// address needs a host name. The hub refuses an IP address there."
    return None


def device_id_problem(value: str):
    if not 1 <= len(value) <= ID_MAX or not set(value) <= ID_CHARS:
        return "The device id must be 1 to 39 letters, digits, hyphens or underscores."
    return None


def device_key_problem(value: str):
    if not KEY_MIN <= len(value) <= KEY_MAX or not set(value) <= KEY_CHARS:
        return (
            "The device key must be 16 to 96 characters long, using letters, digits "
            "and - _ . ~ + / = only."
        )
    return None


# prompt, the name used in messages, read without echo, the hub's command and its rule
FIELDS = (
    ("Wi-Fi network name: ", "network name", False, "SSID", ssid_problem),
    (
        "Wi-Fi password (blank for an open network): ",
        "password",
        True,
        "PASS",
        password_problem,
    ),
    (
        "API address (https://host/api/v1/telemetry, no slash at the end): ",
        "API address",
        False,
        "URL",
        address_problem,
    ),
    ("Device id: ", "device id", False, "ID", device_id_problem),
    ("Device key: ", "device key", True, "KEY", device_key_problem),
)


def value_problem(name: str, value: str, rule):
    """What is wrong with a value, in words that never repeat it. None when nothing is."""
    if not printable_ascii(value):
        # the value itself is never printed: it may be the password or the key
        return f"The {name} holds a character outside printable ASCII. Use printable ASCII only."
    return rule(value)


def read_hidden(prompt: str):
    """Reads an answer without echo. Returns None when the terminal cannot hide it: getpass then
    warns and reads with echo on (an IDE's run console, for example). It warns before it reads,
    so turning the warning into an error stops the run before anything is typed in the open."""
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            return getpass.getpass(prompt)
        except getpass.GetPassWarning:
            return None


def command(port, line: str, wanted=REPLY_PREFIXES) -> str:
    """Sends one console line and returns the hub's reply."""
    port.write((line + "\n").encode("ascii", errors="strict"))
    time.sleep(0.2)
    reply = reply_line(port, wanted)
    if reply.startswith("ERR"):
        time.sleep(ERROR_REPLY_GAP_S)
    return reply


def store_error(port) -> str:
    """The hub answers SAVE before it stores the values. When the store fails it says so on a
    line of its own that starts with ERR (esp32.ino). When it works the hub restarts and prints
    its boot lines instead. Returns the ERR line. Returns "" when none came."""
    for _ in range(10):
        raw = port.read_until(b"\n")
        if not raw:
            return ""
        text = shown(raw)
        if text.startswith("ERR"):
            return text
    return ""


def main() -> int:
    if len(sys.argv) != 2:
        print(__doc__)
        return 2
    try:
        import serial  # type: ignore
    except ImportError:
        print(
            "pyserial is not installed. Use a terminal program instead (see README.md)."
        )
        return 2

    lines = []
    for prompt, name, hidden, cmd, rule in FIELDS:
        value = read_hidden(prompt) if hidden else input(prompt)
        if value is None:
            print(
                f"This terminal cannot hide the {name}, so the run stops before it is typed. "
                "Run the script from a terminal window."
            )
            return 2
        problem = value_problem(name, value, rule)
        if problem:
            print(problem)
            return 2
        lines.append(f"{cmd} {value}")

    with serial.Serial(sys.argv[1], 115200, timeout=2) as port:
        port.reset_input_buffer()
        print(
            f"Waiting for a hub on {sys.argv[1]}. With no hub there this takes about three minutes."
        )
        # SHOW carries nothing secret. a wrong port, another board or a hub without this
        # firmware never answers it in the hub's format, so the password and the key are not
        # sent. it goes a second time when the first gets no answer: a hub that restarts as the
        # port opens loses what was sent while it starts
        for _ in range(2):
            if is_show_reply(command(port, "SHOW", is_show_reply)):
                break
        else:
            print(
                f"No hub answered on {sys.argv[1]}, so nothing was sent. Check the port."
            )
            return 1
        accepted = True
        for line in lines:
            reply = command(port, line, VALUE_REPLY)
            # the hub's reply never repeats the password or the key
            print(reply)
            accepted = accepted and reply.startswith("OK")
        print(command(port, "SHOW", is_show_reply))
        if not accepted:
            print("Not saved: the hub did not accept every value.")
            return 1
        if input("Save these and restart the hub? [y/N] ").strip().lower() != "y":
            print("Not saved.")
            return 0
        reply = command(port, "SAVE", VALUE_REPLY)
        print(reply)
        if not reply.startswith("OK"):
            return 1
        failure = store_error(port)
        if failure:
            print(failure)
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
