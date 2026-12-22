"""
Say which outside services this API is set up to use, before a launch or after a change to backend/.env.

Run it inside the API container or any shell with the same environment:

    python -m app.scripts.check_services
    python -m app.scripts.check_services --require resend --require brevo
    python -m app.scripts.check_services --send-test-email ops@example.com
    python -m app.scripts.check_services --send-test-sms +447700900123

Each line names a service and whether it is configured. For Resend, Brevo and the sign-in providers the answer comes
from the checks the app makes when it decides whether to send an email, a text or show a sign-in button, imported here
and not repeated. Turnstile has no function to import (the contact route tests its setting inline), so its rule is
repeated here and a test posts to the contact route in each state to keep the two in step. The database and Redis lines
are the ones /status reports: whether each answers now.

It never prints a key, secret, password or connection string, only whether one is set. Nothing is sent unless a
--send-test flag asks for it. Then exactly one message goes through the real sending code.

The exit code is 0 when every service named with --require is configured and every test message asked for was accepted,
1 when one is not or the app's settings will not load and 2 for a usage error.
"""

import argparse
import inspect
import sys
from dataclasses import dataclass

from pydantic import EmailStr, TypeAdapter, ValidationError

# the app's modules are imported by _load_app inside main. Importing them builds the database engine and the rate
# limiter from DATABASE_URL and REDIS_URL. A malformed address there raises an error whose text and traceback hold
# the whole address with its password. main catches that and prints only the error's type
settings = auth = health = email_service = sms_service = None

SERVICES = ("turnstile", "resend", "brevo", "google", "github", "microsoft", "database", "redis")


@dataclass
class Result:
    name: str
    ok: bool
    note: str


def _load_app() -> None:
    global settings, auth, health, email_service, sms_service
    from app.config import settings
    from app.routes import auth, health
    from app.services import email_service, sms_service


def _providers() -> set[str]:
    # the sign-in page asks GET /auth/providers which buttons to show. The route's own function is called without its
    # rate limit wrapper (it does not read the request), so the rule for a configured provider is the route's rule
    return set(inspect.unwrap(auth.configured_providers)(None)["providers"])


def _turnstile() -> Result:
    # the contact route checks the secret itself (routes/contact.py): set means every message is verified. Unset is
    # allowed only in development and anywhere else the form answers 503
    if settings.turnstile_secret_key:
        return Result("turnstile", True, "secret set: contact messages are verified")
    if settings.is_development:
        return Result("turnstile", False, "secret not set: the contact form skips the check (development only)")
    return Result("turnstile", False, "secret not set: the contact form refuses every message outside development")


def _resend() -> Result:
    if email_service.is_configured():
        note = f"key set: email goes out from {settings.from_email}"
        # the key is all the app needs to send, but alert emails also need somewhere to go
        if not email_service.parse_recipients(settings.alert_email_to):
            note += " (ALERT_EMAIL_TO is empty, so no alert email goes out)"
        return Result("resend", True, note)
    return Result("resend", False, "key not set or placeholder: no email is sent")


def _brevo() -> Result:
    if not sms_service.is_configured():
        return Result("brevo", False, "key not set or placeholder: no text is sent")
    # the key alone is not enough: send_sms refuses every text while the sender name is not one Brevo takes
    if not sms_service._sender_is_valid(settings.brevo_sms_sender.strip()):
        return Result("brevo", False, "key set but BREVO_SMS_SENDER is missing or invalid: no text is sent")
    return Result("brevo", True, "key and sender set: critical alerts text confirmed numbers")


def _provider(name: str, configured: set[str]) -> Result:
    if name in configured:
        # the route shows the button on the client id alone, so that is the answer here. The callback also needs the
        # secret, which is worth saying before a launch
        if not getattr(settings, f"{name}_client_secret", "").strip():
            return Result(name, True, "client id set: the sign-in button shows, but the client secret is not set so sign-in fails")
        return Result(name, True, "client id set: the sign-in button shows")
    return Result(name, False, "client id not set: no sign-in button")


def _answers(name: str, check) -> Result:
    state = check()
    return Result(name, state == "ok", "answering" if state == "ok" else "not answering")


def collect() -> list[Result]:
    configured = _providers()
    return [
        _turnstile(),
        _resend(),
        _brevo(),
        _provider("google", configured),
        _provider("github", configured),
        _provider("microsoft", configured),
        _answers("database", health._check_db),
        _answers("redis", health._check_redis),
    ]


def send_test_email(address: str) -> tuple[bool, str]:
    if not email_service.is_configured():
        return False, "not sent: Resend is not configured"
    sent = email_service.send_email(
        [address],
        "PHAEMOS test message",
        "This is a test message from the PHAEMOS API, sent by app.scripts.check_services. No action is needed.",
        reply_to="support@phaemos.com",
    )
    return sent, "accepted by Resend" if sent else "refused or failed (the warning logged above gives the reason)"


def send_test_sms(number: str) -> tuple[bool, str]:
    if not sms_service.is_configured():
        return False, "not sent: Brevo is not configured"
    sent = sms_service.send_sms(number, "PHAEMOS test message. No action is needed.")
    return sent, "accepted by Brevo" if sent else "refused or failed (the warning logged above gives the reason)"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.scripts.check_services",
        description="Say which outside services are configured. Never prints a secret.",
    )
    parser.add_argument(
        "--require", action="append", default=[], metavar="SERVICE",
        help=f"exit 1 unless this service is configured (repeat or separate with commas): {', '.join(SERVICES)}",
    )
    parser.add_argument("--send-test-email", metavar="ADDRESS", help="send one real test email through Resend")
    parser.add_argument("--send-test-sms", metavar="NUMBER", help="send one real test text through Brevo (E.164, +44...)")
    return parser


def _test_address(parser: argparse.ArgumentParser, value: str) -> str:
    # one plain address only. A list would be sent as one broken recipient and printed with all but the first unmasked
    try:
        address = TypeAdapter(EmailStr).validate_python(value)
    except ValidationError:
        address = ""
    if not address or "," in value:
        # the value is not repeated: it may be an unset variable or something personal
        parser.error("--send-test-email needs one email address")
    return address


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if any(not value.replace(",", "").strip() for value in args.require):
        # an empty value is usually an unset variable in a deploy script. It must not pass as nothing required
        parser.error("--require needs a service name")
    required = [name.strip().lower() for value in args.require for name in value.split(",") if name.strip()]
    unknown = sorted(set(required) - set(SERVICES))
    if unknown:
        parser.error(f"unknown service: {', '.join(unknown)}. Known: {', '.join(SERVICES)}")
    address = _test_address(parser, args.send_test_email) if args.send_test_email is not None else None

    try:
        _load_app()
    except Exception as exc:
        print(
            f"could not load the app's settings ({type(exc).__name__}). Check DATABASE_URL, REDIS_URL and the other "
            "values in backend/.env. The error text is not shown because it can hold a password.",
            file=sys.stderr,
        )
        return 1

    number = args.send_test_sms
    if number is not None and not sms_service._E164.fullmatch(number):
        parser.error("--send-test-sms needs one phone number in E.164 form: a plus sign then 8 to 15 digits")

    results = collect()
    width = max(len(name) for name in SERVICES)
    for result in results:
        print(f"{result.name:<{width}}  {'yes' if result.ok else 'no ':<3}  {result.note}")

    failed = [r.name for r in results if r.name in required and not r.ok]
    if address is not None:
        ok, note = send_test_email(address)
        print(f"test email to {email_service.mask_address(address)}: {note}")
        if not ok:
            failed.append("test email")
    if number is not None:
        ok, note = send_test_sms(number)
        # a phone number is personal data, so only its last three digits are shown
        print(f"test text to ...{number[-3:]}: {note}")
        if not ok:
            failed.append("test text")

    if failed:
        print(f"not ready: {', '.join(failed)}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
