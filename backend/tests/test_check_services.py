"""
The launch helper `python -m app.scripts.check_services`: every service on and off, --require, the two test sends and
that no secret is ever printed.

No test reaches the network. Resend is replaced at its SDK call, Brevo's HTTP client is backed by an httpx.MockTransport,
Redis is stood in at the client the health check builds and the database "down" case points the health check at a port
where nothing listens.
"""

import json
import logging
import os
import secrets
import subprocess
import sys
from pathlib import Path

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.config import settings
from app.routes import contact, health
from app.scripts import check_services
from app.services import email_service, sms_service

# distinctive fake values, so a test can show none of them is ever printed
_SETTING_NAMES = (
    "turnstile_secret_key", "resend_api_key", "brevo_api_key", "google_client_id", "google_client_secret",
    "github_client_id", "github_client_secret", "microsoft_client_id", "microsoft_client_secret",
)
# made at run time, so no file holds anything that looks like a real value
SECRETS = {name: f"fake{index}-{name.replace('_', '-')}-value" for index, name in enumerate(_SETTING_NAMES)}
OFF = {name: "" for name in SECRETS}
PLANTED_DB_PASSWORD = f"fakedb{secrets.token_hex(8)}"
PLANTED_REDIS_PASSWORD = f"fakeredis{secrets.token_hex(8)}"


class _AnsweringRedis:
    def ping(self):
        return True


class _DeadRedis:
    def ping(self):
        raise ConnectionError("refused")


@pytest.fixture
def services(monkeypatch):
    """Sets each service on or off. Returns a function taking keyword switches; every service starts off."""
    import redis as redis_lib

    sent = {"email": [], "sms": []}

    def fake_send(params):
        sent["email"].append(params)
        return {"id": "email-id"}

    monkeypatch.setattr(email_service.resend.Emails, "send", staticmethod(fake_send))
    brevo_reply = {"status": 201}
    real_client = httpx.Client

    def brevo_handler(request):
        sent["sms"].append(request)
        return httpx.Response(brevo_reply["status"], json={"messageId": 1})

    monkeypatch.setattr(
        sms_service.httpx, "Client",
        lambda *a, **k: real_client(*a, **{**k, "transport": httpx.MockTransport(brevo_handler)}),
    )
    sms_service._sender_is_valid.cache_clear()
    engines = []

    def configure(redis=False, database=True, sender="PHAEMOS", environment="production", id_only=(), **on):
        for name, value in OFF.items():
            monkeypatch.setattr(settings, name, value)
        for service, enabled in on.items():
            if not enabled:
                continue
            if service == "resend":
                monkeypatch.setattr(settings, "resend_api_key", SECRETS["resend_api_key"])
            elif service == "brevo":
                monkeypatch.setattr(settings, "brevo_api_key", SECRETS["brevo_api_key"])
            elif service == "turnstile":
                monkeypatch.setattr(settings, "turnstile_secret_key", SECRETS["turnstile_secret_key"])
            else:
                monkeypatch.setattr(settings, f"{service}_client_id", SECRETS[f"{service}_client_id"])
                monkeypatch.setattr(settings, f"{service}_client_secret", SECRETS[f"{service}_client_secret"])
        for provider in id_only:
            # a provider with its client id and no secret: the route still shows its button
            monkeypatch.setattr(settings, f"{provider}_client_id", SECRETS[f"{provider}_client_id"])
        monkeypatch.setattr(settings, "brevo_sms_sender", sender)
        monkeypatch.setattr(settings, "environment", environment)
        monkeypatch.setattr(redis_lib, "from_url", lambda *a, **k: _AnsweringRedis() if redis else _DeadRedis())
        if not database:
            engine = create_engine(f"postgresql://postgres:{PLANTED_DB_PASSWORD}@127.0.0.1:1/nothing_here_test")
            engines.append(engine)
            monkeypatch.setattr(health, "SessionLocal", sessionmaker(bind=engine))
        sms_service._sender_is_valid.cache_clear()

    configure.sent = sent
    configure.brevo_reply = brevo_reply
    yield configure
    for engine in engines:
        engine.dispose()
    sms_service._sender_is_valid.cache_clear()


def _states(output: str) -> dict[str, str]:
    states = {}
    for line in output.splitlines():
        parts = line.split()
        if parts and parts[0] in check_services.SERVICES:
            states[parts[0]] = parts[1]
    return states


def _run(capsys, *argv):
    code = check_services.main(list(argv))
    out = capsys.readouterr()
    return code, out.out, out.err


def test_everything_off(services, capsys):
    services(database=False)
    code, out, _ = _run(capsys)
    assert code == 0
    assert _states(out) == {name: "no" for name in check_services.SERVICES}


def test_everything_on(services, capsys):
    services(redis=True, turnstile=True, resend=True, brevo=True, google=True, github=True, microsoft=True)
    code, out, _ = _run(capsys, "--require", ",".join(check_services.SERVICES))
    assert code == 0
    assert _states(out) == {name: "yes" for name in check_services.SERVICES}


@pytest.mark.parametrize("service", ["turnstile", "resend", "brevo", "google", "github", "microsoft"])
def test_each_service_alone(services, capsys, service):
    services(**{service: True})
    _, out, _ = _run(capsys)
    states = _states(out)
    assert states[service] == "yes"
    assert [name for name, state in states.items() if state == "yes" and name != "database"] == [service]


@pytest.mark.parametrize(("database", "redis"), [(True, True), (True, False), (False, True), (False, False)])
def test_the_database_and_redis_lines_are_the_status_checks(services, capsys, database, redis):
    # one up and one down tells the two lines apart, so neither line can be running the other's check
    services(database=database, redis=redis)
    states = _states(_run(capsys)[1])
    assert (states["database"], states["redis"]) == ("yes" if database else "no", "yes" if redis else "no")


@pytest.mark.parametrize("value", ["placeholder", "  placeholder  ", "placeholder\n", "   "])
def test_a_placeholder_key_is_off_as_the_app_treats_it(services, capsys, monkeypatch, value):
    services()
    monkeypatch.setattr(settings, "resend_api_key", value)
    monkeypatch.setattr(settings, "brevo_api_key", value)
    states = _states(_run(capsys)[1])
    assert states["resend"] == "no" and states["brevo"] == "no"
    # and the app agrees: neither sender would send
    assert not email_service.is_configured() and not sms_service.is_configured()


def test_resend_says_when_no_alert_email_can_go_out(services, capsys, monkeypatch):
    services(resend=True)
    monkeypatch.setattr(settings, "alert_email_to", "")
    out = _run(capsys)[1]
    assert _states(out)["resend"] == "yes" and "ALERT_EMAIL_TO is empty" in out
    monkeypatch.setattr(settings, "alert_email_to", "ops@example.com")
    assert "ALERT_EMAIL_TO" not in _run(capsys)[1]


@pytest.mark.parametrize("sender", ["", "PHAEMOS ALERTS", "TWELVELETTER"])
def test_brevo_without_a_usable_sender_is_off(services, capsys, sender):
    services(brevo=True, sender=sender)
    code, out, _ = _run(capsys, "--require", "brevo")
    assert _states(out)["brevo"] == "no"
    assert "BREVO_SMS_SENDER" in out
    assert code == 1


def test_turnstile_off_says_what_the_form_does_in_each_environment(services, capsys):
    services(environment="production")
    assert "refuses every message" in _run(capsys)[1]
    services(environment="development")
    assert "skips the check" in _run(capsys)[1]


# what the contact route does in each Turnstile state and the words the script uses for it. The script repeats the
# route's rule (there is no function to import), so this posts to the route itself to keep the two in step
_TURNSTILE_STATES = {
    "verified": ("contact messages are verified", True),
    "skipped": ("skips the check", False),
    "refused": ("refuses every message", False),
}


@pytest.mark.parametrize(
    ("turnstile", "environment"),
    [
        (True, "production"), (True, "staging"), (True, "development"),
        (False, "development"), (False, "production"), (False, "staging"),
    ],
)
def test_the_turnstile_line_agrees_with_the_contact_route(services, capsys, client, monkeypatch, turnstile, environment):
    services(turnstile=turnstile, environment=environment, database=True)
    checks = []
    real_client = httpx.AsyncClient

    def cloudflare(request):
        checks.append(request)
        return httpx.Response(200, json={"success": True, "action": "contact"})

    monkeypatch.setattr(
        contact.httpx, "AsyncClient", lambda *a, **k: real_client(*a, **{**k, "transport": httpx.MockTransport(cloudflare)})
    )
    monkeypatch.setattr(contact, "_send_email", lambda payload: True)
    res = client.post(
        "/api/v1/contact",
        json={"name": "Jane", "email": "jane@example.com", "subject": "Hi", "message": "Hello", "turnstile_token": secrets.token_urlsafe()},
    )
    assert len(checks) == int(turnstile)
    if res.status_code == 503:
        route = "refused"
    else:
        assert res.status_code == 204
        route = "verified" if checks else "skipped"
    out = _run(capsys)[1]
    words, configured = _TURNSTILE_STATES[route]
    assert words in out
    assert _states(out)["turnstile"] == ("yes" if configured else "no")


def test_the_provider_lines_agree_with_the_providers_route(services, capsys, client):
    services(google=True, microsoft=True)
    shown = set(client.get("/api/v1/auth/providers").json()["providers"])
    states = _states(_run(capsys)[1])
    assert {name for name in ("google", "github", "microsoft") if states[name] == "yes"} == shown == {"google", "microsoft"}


@pytest.mark.parametrize("provider", ["google", "github", "microsoft"])
def test_a_provider_with_only_its_client_id_follows_the_route(services, capsys, client, provider):
    # the route shows the button on the client id alone, so the script says yes too. Its note adds that sign-in will fail
    services(id_only=(provider,))
    assert provider in client.get("/api/v1/auth/providers").json()["providers"]
    code, out, _ = _run(capsys, "--require", provider)
    assert code == 0 and _states(out)[provider] == "yes"
    line = next(line for line in out.splitlines() if line.startswith(provider))
    assert "client secret is not set" in line


@pytest.mark.parametrize("required", ["resend", "brevo", "redis", "turnstile,google"])
def test_require_fails_when_the_service_is_off(services, capsys, required):
    services(database=False)
    code, _, err = _run(capsys, "--require", required)
    assert code == 1
    for name in required.split(","):
        assert name in err


def test_require_passes_when_the_service_is_on(services, capsys):
    services(resend=True, brevo=True)
    assert _run(capsys, "--require", "resend", "--require", "BREVO")[0] == 0


def test_an_unknown_service_is_a_usage_error(services, capsys):
    services()
    with pytest.raises(SystemExit) as stop:
        check_services.main(["--require", "sendgrid"])
    assert stop.value.code == 2
    assert "unknown service" in capsys.readouterr().err


@pytest.mark.parametrize(
    "argv",
    [
        ["--require", ""],
        ["--require", ","],
        ["--require", " , "],
        ["--send-test-email", ""],
        ["--send-test-email", "not-an-address"],
        ["--send-test-email", "ops@example.com,oncall.person@example.org"],
        ["--send-test-sms", ""],
        ["--send-test-sms", "07700900123"],
        ["--send-test-sms", "+44"],
        ["--send-test-sms", "+447700900123\n"],
        ["--send-test-sms", "+44 7700 900123"],
    ],
    ids=["require-empty", "require-comma", "require-blank", "email-empty", "email-bad", "email-list", "sms-empty",
         "sms-national", "sms-short", "sms-newline", "sms-spaces"],
)
def test_an_empty_or_malformed_value_is_a_usage_error(services, capsys, argv):
    # an unset variable in a deploy script gives an empty value, which must not pass as nothing asked for
    services(resend=True, brevo=True, redis=True)
    with pytest.raises(SystemExit) as stop:
        check_services.main(argv)
    assert stop.value.code == 2
    err = capsys.readouterr().err
    assert services.sent == {"email": [], "sms": []}
    # the usage error does not repeat the value, which may be personal
    if any(ch.isalnum() for ch in argv[1]):
        assert argv[1].strip() not in err


def test_an_address_with_a_display_name_is_sent_to_the_address_alone(services, capsys):
    services(resend=True)
    code, out, _ = _run(capsys, "--send-test-email", "Ops Team <ops@example.com>")
    assert code == 0
    assert services.sent["email"][0]["to"] == ["ops@example.com"]
    assert "test email to o***@example.com:" in out


def test_nothing_is_sent_without_a_send_flag(services, capsys):
    services(resend=True, brevo=True)
    _run(capsys)
    assert services.sent == {"email": [], "sms": []}


def test_the_test_email_goes_through_the_real_sender(services, capsys, monkeypatch):
    services(resend=True)
    monkeypatch.setattr(settings, "from_email", "no-reply@phaemos.example")
    code, out, _ = _run(capsys, "--send-test-email", "ops@example.com")
    assert code == 0
    assert len(services.sent["email"]) == 1
    mail = services.sent["email"][0]
    assert mail["to"] == ["ops@example.com"] and mail["from"] == "no-reply@phaemos.example"
    assert mail["reply_to"] == "support@phaemos.com"
    assert "accepted by Resend" in out
    # the address is masked in the output
    assert "ops@example.com" not in out and "o***@example.com" in out


def test_the_test_email_with_resend_off_is_not_sent_and_fails(services, capsys):
    services()
    code, out, err = _run(capsys, "--send-test-email", "ops@example.com")
    assert code == 1 and services.sent["email"] == []
    assert "not configured" in out and "test email" in err


def test_a_refused_test_email_fails(services, capsys, monkeypatch):
    services(resend=True)

    def refuse(params):
        raise RuntimeError("refused")

    monkeypatch.setattr(email_service.resend.Emails, "send", staticmethod(refuse))
    code, out, _ = _run(capsys, "--send-test-email", "ops@example.com")
    assert code == 1 and "refused or failed" in out


def test_the_test_text_goes_through_the_real_sender(services, capsys):
    services(brevo=True)
    code, out, _ = _run(capsys, "--send-test-sms", "+447700900123")
    assert code == 0
    assert len(services.sent["sms"]) == 1
    body = json.loads(services.sent["sms"][0].content)
    assert body["recipient"] == "447700900123" and body["sender"] == "PHAEMOS"
    assert "accepted by Brevo" in out
    assert "447700900123" not in out and "...123" in out


@pytest.mark.parametrize("status", [400, 401, 500])
def test_a_refused_test_text_fails(services, capsys, status):
    services(brevo=True)
    services.brevo_reply["status"] = status
    code, out, _ = _run(capsys, "--send-test-sms", "+447700900123")
    assert code == 1 and "refused or failed" in out


def test_the_test_text_with_brevo_off_is_not_sent_and_fails(services, capsys):
    services()
    code, out, err = _run(capsys, "--send-test-sms", "+447700900123")
    assert code == 1 and services.sent["sms"] == []
    assert "not configured" in out and "test text" in err


def test_no_secret_is_ever_printed(services, capsys):
    services(redis=True, turnstile=True, resend=True, brevo=True, google=True, github=True, microsoft=True)
    _, out, err = _run(capsys, "--send-test-email", "ops@example.com", "--send-test-sms", "+447700900123")
    printed = out + err
    for value in SECRETS.values():
        assert value not in printed
    for part in (settings.secret_key, settings.database_url, settings.redis_url):
        if part:
            assert part not in printed
    # the database password from the connection string
    assert ":password@" not in printed


def test_no_secret_is_printed_or_logged_when_everything_fails(services, capsys, caplog, monkeypatch):
    # every failure here carries a secret in its error text, the way a vendor or a driver can echo one back. The
    # senders' warnings reach the operator on stderr through logging, so the log is read as well as the output
    services(database=False, redis=False, turnstile=True, resend=True, brevo=True, google=True, github=True, microsoft=True)
    monkeypatch.setattr(settings, "database_url", f"postgresql://postgres:{PLANTED_DB_PASSWORD}@db:5432/phaemos")
    monkeypatch.setattr(settings, "redis_url", f"redis://:{PLANTED_REDIS_PASSWORD}@redis:6379/0")

    def refuse(params):
        raise RuntimeError(f"invalid key {SECRETS['resend_api_key']} for {params['to']}")

    monkeypatch.setattr(email_service.resend.Emails, "send", staticmethod(refuse))
    services.brevo_reply["status"] = 401
    caplog.set_level(logging.DEBUG)
    code, out, err = _run(capsys, "--send-test-email", "ops@example.com", "--send-test-sms", "+447700900123")
    assert code == 1
    shown = out + err + caplog.text
    for value in [*SECRETS.values(), PLANTED_DB_PASSWORD, PLANTED_REDIS_PASSWORD, settings.secret_key]:
        assert value not in shown
    assert "ops@example.com" not in out + err and "447700900123" not in out + err


def _run_script(env_changes: dict[str, str]) -> subprocess.CompletedProcess:
    backend = Path(check_services.__file__).resolve().parents[2]
    env = {**os.environ, "ENVIRONMENT": "production", "SECRET_KEY": secrets.token_hex(16), **env_changes}
    return subprocess.run(
        [sys.executable, "-m", "app.scripts.check_services"], cwd=backend, env=env, capture_output=True, text=True,
        timeout=300,
    )


_HOLDER = "fakepw" + secrets.token_hex(6)
_TAIL = "faketail" + secrets.token_hex(6)
_END = "fakeend" + secrets.token_hex(6)


@pytest.mark.parametrize(
    "env_changes",
    [
        # no scheme, a mistyped scheme and a value kept in its quotes: the rate limiter refuses each at import
        {"REDIS_URL": f"redis//:{_HOLDER}@redis:6379/0"},
        {"REDIS_URL": f"rediss//:{_HOLDER}@redis:6379/0"},
        {"REDIS_URL": f'"redis://:{_HOLDER}@redis:6379/0"'},
        # a database password holding @ and : that was not escaped
        {"DATABASE_URL": f"postgresql://postgres:{_HOLDER}@{_TAIL}:{_END}@db:5432/phaemos"},
    ],
    ids=["redis-no-scheme", "redis-mistyped", "redis-quoted", "database-unescaped"],
)
def test_a_malformed_address_stops_the_script_without_showing_it(env_changes):
    run = _run_script(env_changes)
    shown = run.stdout + run.stderr
    assert run.returncode == 1, shown[-2000:]
    for part in (_HOLDER, _TAIL, _END):
        assert part not in shown
    assert "could not load the app's settings" in run.stderr
    assert "Traceback" not in shown
