"""
SMS at launch: a critical alert texts the machine owner's confirmed number through Brevo when BREVO_API_KEY and
BREVO_SMS_SENDER are set. Nothing else texts.

Unlike test_alert_notifications.py, which stands in sms_service.notify_critical, these run the real sms_service down to
its HTTP client, which an httpx.MockTransport backs (as in test_sms_service.py). So each test sees the request Brevo would
have received or that none was made. No test reaches the network.
"""

import json
import logging
import secrets
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from app.config import settings
from app.models.alert import Alert, AlertRule
from app.models.device import Device
from app.models.user import User
from app.services import alert_service, cooldown, notify_service, sms_service
from tests.test_alert_notifications import FakeRedis

BREVO_URL = "https://api.brevo.com/v3/transactionalSMS/send"
NUMBER = "+447700900123"
KEY = "fake-brevo-key-for-tests"


@pytest.fixture
def brevo(monkeypatch):
    calls = []
    behaviour = {"handler": lambda request: httpx.Response(201, json={"messageId": 1}), "built": []}
    real_client = httpx.Client

    def handler(request):
        calls.append(request)
        return behaviour["handler"](request)

    def factory(*args, **kwargs):
        # how the client was built, before the stand-in transport goes in
        behaviour["built"].append((args, dict(kwargs)))
        kwargs["transport"] = httpx.MockTransport(handler)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(sms_service.httpx, "Client", factory)
    monkeypatch.setattr(settings, "brevo_api_key", KEY)
    monkeypatch.setattr(settings, "brevo_sms_sender", "PHAEMOS")
    sms_service._sender_is_valid.cache_clear()
    yield behaviour, calls
    sms_service._sender_is_valid.cache_clear()


@pytest.fixture
def quiet(monkeypatch):
    # windows and daily counts in a stand-in Redis. Email, Discord and webhooks are off so only Brevo is in play
    fake = FakeRedis()
    monkeypatch.setattr(cooldown, "_client", lambda: fake)
    cooldown._local.clear()
    cooldown._local_daily.clear()
    monkeypatch.setattr(notify_service, "send_discord_alert", lambda *a, **k: None)
    # alert_service reads the webhook list before it delivers, so an empty list keeps webhooks out whatever the table holds
    monkeypatch.setattr(alert_service.webhook_service, "enabled_targets", lambda db: [])
    monkeypatch.setattr(settings, "alert_email_to", "")
    yield fake
    cooldown._local.clear()
    cooldown._local_daily.clear()


def _machine(db, phone=NUMBER, confirmed=True, name="Pump"):
    owner = User(
        name="Owner", email=f"owner-{secrets.token_hex(4)}@example.com", password_hash="x", role="technician",
        phone_number=phone, phone_confirmed_at=datetime.now(timezone.utc) if confirmed else None,
    )
    db.add(owner)
    db.flush()
    device = Device(name=name, location="Lab", type="esp32", api_key=secrets.token_urlsafe(32), owner_id=owner.id)
    db.add(device)
    db.flush()
    return device


def _breach(db, device, severity="critical", metric="temperature"):
    db.add(AlertRule(for_seconds=0, device_id=device.id, metric=metric, condition="gt", threshold=50.0, severity=severity))
    db.flush()
    alert_service.evaluate_rules(device, {metric: 99.0}, db)


def test_a_critical_alert_texts_the_confirmed_number(db, brevo, quiet):
    _, calls = brevo
    _breach(db, _machine(db))
    assert len(calls) == 1
    request = calls[0]
    assert str(request.url) == BREVO_URL
    assert request.headers["api-key"] == KEY
    body = json.loads(request.content)
    assert body["sender"] == "PHAEMOS"
    assert body["recipient"] == NUMBER.lstrip("+")
    assert body["content"].startswith("PHAEMOS CRITICAL: ")
    assert "Pump" in body["content"] and len(body["content"]) <= sms_service.SMS_MAX_LENGTH


def test_the_brevo_client_keeps_its_safe_defaults(db, brevo, quiet):
    # the timeout is the only argument: certificate checks stay on and redirects are not followed. On a redirect to
    # another host httpx drops Authorization but would keep the api-key header
    behaviour, _ = brevo
    _breach(db, _machine(db))
    assert behaviour["built"] == [((), {"timeout": sms_service.SMS_TIMEOUT_SECONDS})]


def test_a_long_accented_name_is_cut_to_one_plain_text(db, brevo, quiet):
    _, calls = brevo
    # the longest name a machine may have (the column holds 100), with accents that would switch a text to unicode,
    # and the longest metric a rule may name (the column holds 50). Together they run past 160 characters, so the
    # name has to give way
    name = ("Pömpé Ñörth " * 10)[:100]
    metric = "bearing_vibration_rms_on_the_drive_end_axis_x_mm_s"
    assert len(metric) == 50
    _breach(db, _machine(db, name=name), metric=metric)
    content = json.loads(calls[0].content)["content"]
    assert content.isascii()
    # _alert_text keeps room for the reading and its threshold first, then cuts the name to fill exactly one text
    assert len(content) == 160
    assert content.startswith(f"PHAEMOS CRITICAL: {metric} on Pompe North")
    assert content.endswith("... = 99 (threshold: 50)")


@pytest.mark.parametrize("severity", ["warning", "info"])
def test_lower_severities_send_nothing(db, brevo, quiet, severity):
    _, calls = brevo
    _breach(db, _machine(db), severity)
    assert calls == []


def test_an_unconfirmed_number_gets_nothing(db, brevo, quiet):
    _, calls = brevo
    device = _machine(db, confirmed=False)
    _breach(db, device)
    assert calls == []
    # and nothing was counted against the day for it
    assert not any(":sms" in k for k in quiet.values)


def test_no_number_gets_nothing(db, brevo, quiet):
    _, calls = brevo
    _breach(db, _machine(db, phone=None, confirmed=False))
    assert calls == []


@pytest.mark.parametrize("key", ["", "placeholder"])
def test_the_key_off_sends_nothing(db, brevo, quiet, monkeypatch, key):
    _, calls = brevo
    monkeypatch.setattr(settings, "brevo_api_key", key)
    _breach(db, _machine(db))
    assert calls == []


def test_no_sender_name_sends_nothing_and_gives_the_day_back(db, brevo, quiet, monkeypatch):
    _, calls = brevo
    monkeypatch.setattr(settings, "brevo_sms_sender", "")
    _breach(db, _machine(db))
    assert calls == []
    # the send was refused before Brevo, so the count it reserved is returned
    daily = {k: int(v) for k, v in quiet.values.items() if k.startswith("phaemos:alert-daily:sms")}
    assert daily and all(v == 0 for v in daily.values())


def test_the_daily_cap_holds_across_machines(db, brevo, quiet, monkeypatch):
    _, calls = brevo
    monkeypatch.setattr(settings, "alert_sms_daily_cap", 2)
    for _ in range(5):
        _breach(db, _machine(db))
    assert len(calls) == 2


@pytest.mark.parametrize(
    "failure",
    [
        # each failure echoes the key back, as a vendor error or an exception can
        lambda request: httpx.Response(500, json={"code": "internal_error", "message": f"key {KEY} failed"}),
        lambda request: httpx.Response(401, json={"code": "unauthorized", "message": f"key {KEY} not found"}),
        lambda request: (_ for _ in ()).throw(httpx.ConnectTimeout(f"timed out with key {KEY}", request=request)),
    ],
    ids=["server error", "refused key", "timeout"],
)
def test_a_brevo_error_does_not_break_alert_creation(db, brevo, quiet, forget_failed, caplog, failure):
    behaviour, calls = brevo
    behaviour["handler"] = failure
    caplog.set_level(logging.DEBUG)
    device = _machine(db)
    _breach(db, device)
    assert len(calls) == 1
    # the failure is logged. Neither the key nor the number is in any log line
    assert "Brevo SMS delivery failed" in caplog.text
    assert KEY not in caplog.text and NUMBER.lstrip("+") not in caplog.text
    alert = db.query(Alert).filter(Alert.device_id == device.id, Alert.resolved.is_(False)).one()
    assert alert.severity == "critical"
    # the failed text frees the alert to be notified again
    assert forget_failed() == [alert.id]


def test_a_failed_text_does_not_use_up_the_day(db, brevo, quiet, forget_failed, monkeypatch):
    behaviour, calls = brevo
    monkeypatch.setattr(settings, "alert_sms_daily_cap", 1)
    behaviour["handler"] = lambda request: httpx.Response(500, json={"code": "internal_error"})
    _breach(db, _machine(db))
    behaviour["handler"] = lambda request: httpx.Response(201, json={"messageId": 2})
    _breach(db, _machine(db))
    assert len(calls) == 2


class _Clock(datetime):
    """cooldown's clock: now() answers the time the test sets."""

    current = datetime(2026, 12, 22, 23, 59, 59, tzinfo=timezone.utc)

    @classmethod
    def now(cls, tz=None):
        return cls.current


@pytest.mark.xfail(
    strict=True,
    reason="cooldown.give_back_daily works out the day when it runs, not the day of the reservation, so a text "
    "reserved before midnight UTC and failed after it is taken off the new day's count (fix belongs in cooldown.py)",
)
def test_a_text_failed_across_midnight_leaves_the_new_day_its_cap(db, brevo, quiet, forget_failed, monkeypatch):
    behaviour, calls = brevo
    monkeypatch.setattr(settings, "alert_sms_daily_cap", 2)
    monkeypatch.setattr(cooldown, "datetime", _Clock)
    monkeypatch.setattr(_Clock, "current", datetime(2026, 12, 22, 23, 59, 59, tzinfo=timezone.utc))

    def fails_after_midnight(request):
        # the request went out before midnight and the failure comes back after it
        _Clock.current = _Clock.current + timedelta(seconds=4)
        return httpx.Response(500, json={"code": "internal_error"})

    behaviour["handler"] = fails_after_midnight
    _breach(db, _machine(db))
    assert _Clock.current.date() > datetime(2026, 12, 22).date()
    behaviour["handler"] = lambda request: httpx.Response(201, json={"messageId": 2})
    for _ in range(5):
        _breach(db, _machine(db))
    # one failed try on the old day, then the new day's cap of two and no more
    assert len(calls) == 1 + 2
