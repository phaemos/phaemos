"""
Email at launch: each kind of message the API sends (the contact message, a user invitation and an alert email) leaves
with FROM_EMAIL as the sender and the reply-to the code means it to have. Nothing reaches Resend while the key is empty or
"placeholder".

The Resend SDK call is replaced at its boundary (resend.Emails.send), as in test_email_service.py and test_contact.py, so
every line of our own code runs and no test reaches the network. The contact route's Turnstile call is backed by an
httpx.MockTransport.
"""

import secrets

import httpx
import pytest

from app.config import settings
from app.models.alert import AlertRule
from app.models.device import Device
from app.routes import contact
from app.services import alert_service, cooldown, email_service, notify_service
from tests.test_alert_notifications import FakeRedis

SENDER = "no-reply@phaemos.example"
SUPPORT = "support@phaemos.com"
CONTACT_PAYLOAD = {
    "name": "Jane",
    "email": "jane@example.com",
    "subject": "Question",
    "message": "Hello there",
    "turnstile_token": secrets.token_urlsafe(),
}


@pytest.fixture
def resend_calls(monkeypatch):
    calls = []

    def fake_send(params):
        calls.append(params)
        return {"id": "email-id"}

    monkeypatch.setattr(email_service.resend.Emails, "send", staticmethod(fake_send))
    monkeypatch.setattr(settings, "resend_api_key", "re_fake_key_for_tests")
    monkeypatch.setattr(settings, "from_email", SENDER)
    return calls


@pytest.fixture
def turnstile_passes(monkeypatch):
    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        contact.httpx, "AsyncClient",
        lambda *a, **k: real_client(*a, **{**k, "transport": httpx.MockTransport(
            lambda request: httpx.Response(200, json={"success": True, "action": "contact"}))}),
    )
    monkeypatch.setattr(settings, "turnstile_secret_key", secrets.token_hex())
    monkeypatch.setattr(settings, "contact_email_to", "inbox@example.com")


@pytest.fixture
def alert_path(monkeypatch):
    # the alert path's quiet windows and daily counts go to a stand-in Redis. Discord and webhooks are silenced, the email
    # sender (notify_service.send_email_alert) is the real one
    fake = FakeRedis()
    monkeypatch.setattr(cooldown, "_client", lambda: fake)
    cooldown._local.clear()
    cooldown._local_daily.clear()
    monkeypatch.setattr(notify_service, "send_discord_alert", lambda *a, **k: None)
    monkeypatch.setattr(alert_service.webhook_service, "notify_all", lambda *a, **k: None)
    monkeypatch.setattr(settings, "alert_email_to", "ops@example.com")
    yield fake
    cooldown._local.clear()
    cooldown._local_daily.clear()


def _breach(db, severity="critical"):
    device = Device(name="Pump", location="Lab", type="esp32", api_key=secrets.token_urlsafe(32))
    db.add(device)
    db.flush()
    db.add(AlertRule(for_seconds=0, device_id=device.id, metric="temperature", condition="gt", threshold=50.0, severity=severity))
    db.flush()
    alert_service.evaluate_rules(device, {"temperature": 99.0}, db)
    return device


# -- the sender and reply-to of each message ---------------------------------------------------------

def test_the_default_sender_is_the_no_reply_address():
    # the contributing guide: automated mail comes from no-reply@phaemos.com
    assert type(settings).model_fields["from_email"].default == "no-reply@phaemos.com"


def test_the_contact_message_is_from_the_sender_with_the_visitor_as_reply_to(client, resend_calls, turnstile_passes):
    # the team answers a contact message by replying to it, so it goes to the visitor and not to support
    assert client.post("/api/v1/contact", json=CONTACT_PAYLOAD).status_code == 204
    assert len(resend_calls) == 1
    assert resend_calls[0]["from"] == SENDER
    assert resend_calls[0]["reply_to"] == "jane@example.com"


def test_the_invitation_is_from_the_sender_with_support_as_reply_to(client, auth_headers, resend_calls):
    res = client.post("/api/v1/auth/invite", json={"email": "new@example.com", "role": "viewer"}, headers=auth_headers)
    assert res.status_code == 201 and res.json()["email_sent"] is True
    assert len(resend_calls) == 1
    sent = resend_calls[0]
    assert sent["from"] == SENDER
    assert sent["to"] == ["new@example.com"]
    assert sent["reply_to"] == SUPPORT
    # the link the admin is shown is the one in the email
    assert res.json()["invite_link"] in sent["text"]


def test_a_critical_alert_email_is_from_the_sender(db, resend_calls, alert_path):
    _breach(db, "critical")
    assert len(resend_calls) == 1
    sent = resend_calls[0]
    assert sent["from"] == SENDER
    assert sent["to"] == ["ops@example.com"]
    assert sent["subject"] == "PHAEMOS [CRITICAL] Pump"


def test_an_alert_email_has_support_as_reply_to(db, resend_calls, alert_path):
    _breach(db, "critical")
    assert resend_calls[0].get("reply_to") == SUPPORT


# -- the off switch -------------------------------------------------------------------------------

OFF = ["", "placeholder", "  placeholder  "]


@pytest.mark.parametrize("key", OFF)
def test_contact_with_the_key_off_reaches_no_vendor(client, resend_calls, turnstile_passes, monkeypatch, key):
    monkeypatch.setattr(settings, "resend_api_key", key)
    monkeypatch.setattr(settings, "environment", "production")
    assert client.post("/api/v1/contact", json=CONTACT_PAYLOAD).status_code == 503
    assert resend_calls == []


@pytest.mark.parametrize("key", OFF)
def test_an_invitation_with_the_key_off_reaches_no_vendor_and_says_so(client, auth_headers, resend_calls, monkeypatch, key):
    monkeypatch.setattr(settings, "resend_api_key", key)
    res = client.post("/api/v1/auth/invite", json={"email": "new@example.com", "role": "viewer"}, headers=auth_headers)
    assert res.status_code == 201
    assert res.json()["email_sent"] is False
    assert resend_calls == []


@pytest.mark.parametrize("key", OFF)
def test_an_alert_with_the_key_off_reaches_no_vendor_and_still_opens(db, resend_calls, alert_path, monkeypatch, key):
    from app.models.alert import Alert

    monkeypatch.setattr(settings, "resend_api_key", key)
    device = _breach(db, "critical")
    assert resend_calls == []
    # no window or daily count was taken for a message that could never be sent
    assert not any("email" in k for k in alert_path.values)
    assert db.query(Alert).filter(Alert.device_id == device.id, Alert.resolved.is_(False)).count() == 1


def test_a_warning_alert_emails_and_an_info_alert_does_not(db, resend_calls, alert_path):
    _breach(db, "warning")
    _breach(db, "info")
    assert [c["subject"] for c in resend_calls] == ["PHAEMOS [WARNING] Pump"]


def test_a_machine_with_no_owner_still_emails(db, resend_calls, alert_path):
    # an alert email goes to ALERT_EMAIL_TO, not to an owner, so an unowned machine still emails
    device = _breach(db, "critical")
    assert device.owner_id is None
    assert len(resend_calls) == 1
