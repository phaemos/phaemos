"""
The webhook routes end to end: create, list, read, change, rotate the secret, delete and the test delivery, with the
signature a receiver checks and the refusal of addresses inside a private network (services/url_safety.py).

test_api_contract.py already covers the secret shown once, templates, signed delivery, retries and the test route's
status. test_accounts_and_lists.py covers refusing loopback, private and metadata addresses on create and update. This
file covers what those leave out. Name lookups are stood in at socket.getaddrinfo and the receiver at httpx.Client, so no
test reaches the network.
"""

import hashlib
import hmac
import json

import httpx
import pytest

from app.config import settings
from app.models.user import User
from app.models.webhook import Webhook
from app.routes.auth import create_access_token, hash_password
from app.services import url_safety, webhook_service

PASSWORD = "Passw0rd!x"
# the real client class, kept before any fixture stands a receiver in its place
_REAL_CLIENT = httpx.Client
V1 = "/api/v1"


def _h(user):
    return {"Authorization": f"Bearer {create_access_token({'sub': str(user.id), 'role': user.role})}"}


@pytest.fixture
def admin(db):
    user = User(name="hooks", email="hooks-admin@example.com", password_hash=hash_password(PASSWORD), role="admin")
    db.add(user)
    db.flush()
    return user


def _resolves_to(monkeypatch, *addresses):
    monkeypatch.setattr(
        "app.services.url_safety.socket.getaddrinfo",
        lambda host, port, *a, **k: [(2 if ":" not in x else 10, 1, 6, "", (x, port or 443)) for x in addresses],
    )


class _Receiver:
    posts: list = []
    status = 200

    def __init__(self, *a, **k):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *e):
        return False

    def post(self, url, json=None, content=None, headers=None, extensions=None):
        _Receiver.posts.append({"url": url, "headers": headers or {}, "body": content, "extensions": extensions})
        return httpx.Response(_Receiver.status, request=httpx.Request("POST", url))


class _KeepOpen:
    # delivery records its outcome through its own session. Here that is the test's session, which must stay open
    def __init__(self, session):
        self._session = session

    def __getattr__(self, name):
        return getattr(self._session, name)

    def close(self):
        pass


@pytest.fixture
def receiver(monkeypatch, db):
    monkeypatch.setattr("app.services.webhook_service.SessionLocal", lambda: _KeepOpen(db))
    monkeypatch.setattr("app.services.webhook_service.httpx.Client", _Receiver)
    _Receiver.posts, _Receiver.status = [], 200
    _resolves_to(monkeypatch, "93.184.216.34")
    return _Receiver


# every field a chat message template can name, so the built-in message can be built
CONTEXT = {"device_name": "Pump", "device_id": "d1", "alert_id": "a1", "metric": "temperature", "value": 81.2,
           "threshold": 80.0, "severity": "warning", "condition": "gt", "reason": "raised", "kind": "rule"}


def _make(client, admin, **kw):
    body = {"name": "Ops", "url": "https://hooks.example.org/x", "password": PASSWORD, **kw}
    return client.post(f"{V1}/webhooks", json=body, headers=_h(admin))


def _verifies(secret: str, post: dict) -> bool:
    header = post["headers"]["X-Phaemos-Signature"]
    stamp, signature = (part.split("=", 1)[1] for part in header.split(","))
    expected = hmac.new(secret.encode(), f"{stamp}.".encode() + post["body"], hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


# -- create, list, read, delete -------------------------------------------------------------------

def test_create_then_list_and_read(client, admin, receiver):
    made = _make(client, admin, name="One")
    assert made.status_code == 201
    wid = made.json()["id"]
    assert made.json()["enabled"] is True and made.json()["format"] == "chat"
    listed = client.get(f"{V1}/webhooks", headers=_h(admin))
    assert listed.status_code == 200
    assert [w["id"] for w in listed.json()] == [wid]
    assert listed.headers["X-Total-Count"] == "1"
    read = client.get(f"{V1}/webhooks/{wid}", headers=_h(admin))
    assert read.status_code == 200 and read.json()["name"] == "One"


def test_the_list_filters_on_enabled_and_counts_the_filtered_set(client, admin, receiver):
    _make(client, admin, name="on")
    _make(client, admin, name="off", enabled=False)
    on = client.get(f"{V1}/webhooks?enabled=true", headers=_h(admin))
    off = client.get(f"{V1}/webhooks?enabled=false", headers=_h(admin))
    assert [w["name"] for w in on.json()] == ["on"] and on.headers["X-Total-Count"] == "1"
    assert [w["name"] for w in off.json()] == ["off"] and off.headers["X-Total-Count"] == "1"


def test_an_unknown_webhook_is_404_on_every_route(client, admin, receiver):
    missing = "00000000-0000-0000-0000-000000000000"
    for method, path, body in (
        ("GET", f"/webhooks/{missing}", None),
        ("PATCH", f"/webhooks/{missing}", {"password": PASSWORD, "name": "x"}),
        ("POST", f"/webhooks/{missing}/rotate-secret", {"password": PASSWORD}),
        ("POST", f"/webhooks/{missing}/test", None),
        ("DELETE", f"/webhooks/{missing}", None),
    ):
        res = client.request(method, f"{V1}{path}", json=body, headers=_h(admin))
        assert res.status_code == 404, path
        assert res.json()["code"] == "webhook_not_found", path


def test_delete_removes_it(client, db, admin, receiver):
    wid = _make(client, admin).json()["id"]
    assert client.delete(f"{V1}/webhooks/{wid}", headers=_h(admin)).status_code == 204
    assert db.query(Webhook).count() == 0
    assert client.get(f"{V1}/webhooks/{wid}", headers=_h(admin)).status_code == 404


def test_create_needs_the_admins_fresh_proof(client, db, admin, receiver):
    res = client.post(f"{V1}/webhooks", json={"name": "n", "url": "https://hooks.example.org/x"}, headers=_h(admin))
    assert res.status_code == 400
    assert db.query(Webhook).count() == 0


# -- the signing secret ---------------------------------------------------------------------------

def test_rotating_signs_with_the_new_secret_and_the_old_one_stops(client, db, admin, receiver):
    made = _make(client, admin, format="json").json()
    old = made["secret"]
    rotated = client.post(f"{V1}/webhooks/{made['id']}/rotate-secret", json={"password": PASSWORD}, headers=_h(admin))
    assert rotated.status_code == 200
    new = rotated.json()["secret"]
    assert new.startswith("whsec_") and new != old
    webhook_service.deliver_all(webhook_service.enabled_targets(db), CONTEXT)
    (post,) = receiver.posts
    assert _verifies(new, post)
    assert not _verifies(old, post)


def test_a_chat_webhook_has_no_secret_to_rotate(client, admin, receiver):
    wid = _make(client, admin).json()["id"]
    res = client.post(f"{V1}/webhooks/{wid}/rotate-secret", json={"password": PASSWORD}, headers=_h(admin))
    assert res.status_code == 422 and res.json()["code"] == "webhook_not_json"


def test_rotate_needs_the_admins_fresh_proof(client, admin, receiver):
    made = _make(client, admin, format="json").json()
    res = client.post(f"{V1}/webhooks/{made['id']}/rotate-secret", json={}, headers=_h(admin))
    assert res.status_code == 400


def test_turning_chat_into_json_shows_a_secret_once_and_back_drops_it(client, db, admin, receiver):
    wid = _make(client, admin, template="{device_name}: {value}").json()["id"]
    to_json = client.patch(f"{V1}/webhooks/{wid}", json={"password": PASSWORD, "format": "json"}, headers=_h(admin))
    assert to_json.status_code == 200
    assert to_json.json()["secret"].startswith("whsec_") and to_json.json()["has_secret"] is True
    # a json webhook takes no template, so the one it had is dropped
    assert to_json.json()["template"] is None
    again = client.patch(f"{V1}/webhooks/{wid}", json={"password": PASSWORD, "name": "renamed"}, headers=_h(admin))
    assert again.json()["secret"] is None and again.json()["has_secret"] is True
    to_chat = client.patch(f"{V1}/webhooks/{wid}", json={"password": PASSWORD, "format": "chat"}, headers=_h(admin))
    assert to_chat.json()["has_secret"] is False
    db.expire_all()
    assert db.get(Webhook, to_chat.json()["id"]).secret is None


def test_a_chat_delivery_carries_no_signature(client, db, admin, receiver):
    _make(client, admin)
    webhook_service.deliver_all(webhook_service.enabled_targets(db), CONTEXT)
    (post,) = receiver.posts
    assert "X-Phaemos-Signature" not in post["headers"]


def test_the_test_delivery_of_a_json_webhook_is_signed(client, admin, receiver):
    made = _make(client, admin, format="json").json()
    res = client.post(f"{V1}/webhooks/{made['id']}/test", headers=_h(admin))
    assert res.status_code == 200
    (post,) = receiver.posts
    assert _verifies(made["secret"], post)
    assert json.loads(post["body"])["type"] == "webhook.test"
    assert post["headers"]["X-Phaemos-Event"] == "webhook.test"


# -- switching back on ----------------------------------------------------------------------------

def test_switching_back_on_clears_the_reason_and_the_failure_count(client, db, admin, receiver):
    wid = _make(client, admin).json()["id"]
    wh = db.get(Webhook, wid)
    wh.enabled, wh.disabled_reason, wh.consecutive_failures = False, "the receiver kept failing", 5
    db.flush()
    res = client.patch(f"{V1}/webhooks/{wid}", json={"password": PASSWORD, "enabled": True}, headers=_h(admin))
    assert res.status_code == 200
    body = res.json()
    assert body["enabled"] is True and body["disabled_reason"] is None and body["consecutive_failures"] == 0


def test_switching_back_on_checks_the_saved_address_again(client, db, admin, receiver, monkeypatch):
    wid = _make(client, admin, enabled=False).json()["id"]
    # the name now points inside, so it cannot be switched on
    _resolves_to(monkeypatch, "10.1.2.3")
    res = client.patch(f"{V1}/webhooks/{wid}", json={"password": PASSWORD, "enabled": True}, headers=_h(admin))
    assert res.status_code == 422 and res.json()["code"] == "webhook_url_refused"
    db.expire_all()
    assert db.get(Webhook, wid).enabled is False


# -- refusing addresses inside a private network ----------------------------------------------------

@pytest.mark.parametrize(
    "addresses",
    [
        ("93.184.216.34", "10.0.0.1"),  # one private answer among public ones
        ("::ffff:127.0.0.1",),  # an IPv4 loopback written inside IPv6
        ("fd00::1",),  # IPv6 unique local
        ("fe80::1",),  # IPv6 link local
        ("100.64.0.1",),  # carrier-grade shared space
        ("0.0.0.0",),
        ("224.0.0.1",),  # multicast
        ("64:ff9b::a9fe:a9fe",),  # NAT64: 169.254.169.254 behind a gateway
        ("::127.0.0.1",),  # IPv4-compatible loopback
    ],
    ids=["mixed", "mapped loopback", "unique local", "link local", "shared", "unspecified", "multicast", "nat64 metadata",
         "compatible loopback"],
)
def test_a_name_resolving_inside_is_refused(client, db, admin, receiver, monkeypatch, addresses):
    _resolves_to(monkeypatch, *addresses)
    res = _make(client, admin)
    assert res.status_code == 422 and res.json()["code"] == "webhook_url_refused"
    assert db.query(Webhook).count() == 0


@pytest.mark.parametrize(
    "url, reason",
    [
        ("https://user:pw@hooks.example.org/x", "user name"),
        ("https://[::1]/x", "private"),
        ("https://192.168.1.10/x", "private"),
    ],
)
def test_literal_and_credential_addresses_are_refused(client, db, admin, receiver, url, reason):
    res = _make(client, admin, url=url)
    assert res.status_code == 422 and res.json()["code"] == "webhook_url_refused"
    assert reason in res.json()["detail"]
    assert db.query(Webhook).count() == 0


def test_plain_http_is_allowed_in_development_only(monkeypatch):
    _resolves_to(monkeypatch, "93.184.216.34")
    monkeypatch.setattr(settings, "environment", "development")
    assert url_safety.check_outbound_url("http://hooks.example.org/x") == ["93.184.216.34"]
    monkeypatch.setattr(settings, "environment", "production")
    with pytest.raises(url_safety.UnsafeUrl):
        url_safety.check_outbound_url("http://hooks.example.org/x")


def test_a_name_that_does_not_resolve_is_refused_as_cannot_resolve(monkeypatch):
    import socket

    def fail(*a, **k):
        raise socket.gaierror("no such name")

    monkeypatch.setattr("app.services.url_safety.socket.getaddrinfo", fail)
    with pytest.raises(url_safety.CannotResolve):
        url_safety.check_outbound_url("https://nowhere.example.org/x")


def test_the_test_delivery_is_refused_once_the_name_moves_inside(client, admin, receiver, monkeypatch):
    wid = _make(client, admin).json()["id"]
    _resolves_to(monkeypatch, "169.254.169.254")
    res = client.post(f"{V1}/webhooks/{wid}/test", headers=_h(admin))
    assert res.status_code == 422 and res.json()["code"] == "webhook_url_refused"
    assert receiver.posts == []


def test_delivery_goes_to_the_checked_address_with_the_original_name(client, db, admin, receiver):
    # the connection is made to the address that was checked, so a second lookup cannot send it somewhere else
    _make(client, admin)
    webhook_service.deliver_all(webhook_service.enabled_targets(db), CONTEXT)
    (post,) = receiver.posts
    assert post["url"].startswith("https://93.184.216.34/")
    assert post["headers"]["Host"] == "hooks.example.org"
    assert post["extensions"] == {"sni_hostname": "hooks.example.org"}


def test_a_name_that_moves_inside_after_saving_is_not_delivered_to(client, db, admin, receiver, monkeypatch):
    _make(client, admin)
    targets = webhook_service.enabled_targets(db)
    # there is something to deliver, so the empty list below is the refusal and not an empty table
    assert len(targets) == 1
    _resolves_to(monkeypatch, "127.0.0.1")
    webhook_service.deliver_all(targets, CONTEXT)
    assert receiver.posts == []


def test_a_redirect_is_not_followed_and_certificates_stay_checked(client, db, admin, receiver, monkeypatch):
    # the real client over a stand-in transport. A redirect could point at an address the check never saw
    _make(client, admin)
    seen, built = [], []

    def redirect_inside(request):
        seen.append(str(request.url))
        return httpx.Response(302, headers={"Location": "http://169.254.169.254/latest/meta-data/"})

    def factory(*args, **kwargs):
        built.append(dict(kwargs))
        return _REAL_CLIENT(*args, **{**kwargs, "transport": httpx.MockTransport(redirect_inside)})

    monkeypatch.setattr("app.services.webhook_service.httpx.Client", factory)
    monkeypatch.setattr(webhook_service, "_sleep", lambda seconds: None)
    webhook_service.deliver_all(webhook_service.enabled_targets(db), CONTEXT)
    # one request, to the checked address. A 302 is the receiver's answer and is not tried again
    assert len(seen) == 1 and seen[0].startswith("https://93.184.216.34/")
    assert not any("169.254.169.254" in url for url in seen)
    # every client was built with redirects off and the certificate check left at its default (on)
    assert built and all(k.get("follow_redirects") is False and "verify" not in k for k in built)


@pytest.mark.xfail(
    strict=True,
    reason="url_safety._is_public accepts the deprecated IPv6 site-local range fec0::/10, which Python reports only "
    "through is_site_local (fix belongs in services/url_safety.py)",
)
@pytest.mark.parametrize("address", ["fec0::1", "feff:ffff::1"])
def test_the_ipv6_site_local_range_is_refused(monkeypatch, address):
    _resolves_to(monkeypatch, address)
    with pytest.raises(url_safety.UnsafeUrl):
        url_safety.check_outbound_url("https://hooks.example.org/x")


def test_only_an_admin_reaches_the_routes(client, db, receiver):
    tech = User(name="t", email="hooks-tech@example.com", password_hash=hash_password(PASSWORD), role="technician")
    db.add(tech)
    db.flush()
    assert client.get(f"{V1}/webhooks", headers=_h(tech)).status_code == 403
    assert client.post(f"{V1}/webhooks/00000000-0000-0000-0000-000000000000/test", headers=_h(tech)).status_code == 403
