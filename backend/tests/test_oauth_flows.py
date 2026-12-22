"""
Sign-in with Google, GitHub and Microsoft from start to callback, with each provider faked at the HTTP layer.

The provider's token exchange and profile reads go through httpx.MockTransport, the way the other tests fake outside calls,
so the route's own code runs whole: the state cookie, the PKCE verifier, the code exchange, the profile checks and the
session at the end. Nothing reaches the network.
"""

import base64
import hashlib
import json
import logging
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from app.config import settings
from app.models.user import User
from app.routes import auth as auth_route

PROVIDERS = ("google", "github", "microsoft")
TOKEN_URLS = {
    "google": "https://oauth2.googleapis.com/token",
    "github": "https://github.com/login/oauth/access_token",
    "microsoft": "https://login.microsoftonline.com/common/oauth2/v2.0/token",
}


def _profile(provider, ident="id-1", email="person@example.com"):
    if provider == "google":
        return {"/oauth2/v3/userinfo": {"sub": ident, "email": email, "email_verified": True, "name": "Pat Example"}}
    if provider == "github":
        return {
            "/user": {"id": 4242, "login": "pat", "name": "Pat Example"},
            "/user/emails": [{"email": "old@example.com", "verified": False, "primary": False},
                             {"email": email, "verified": True, "primary": True}],
        }
    return {"/v1.0/me": {"id": ident, "mail": email, "displayName": "Pat Example"}}


def _sent_verifier(provider, request: httpx.Request) -> str | None:
    body = request.content.decode()
    if provider == "github":
        return json.loads(body).get("code_verifier")
    return (parse_qs(body).get("code_verifier") or [None])[0]


class FakeProvider:
    """Answers the three providers' token and profile addresses and records every request.

    Like the real providers it refuses a code exchange whose verifier does not hash to the challenge the start sent."""

    def __init__(self, provider):
        self.provider = provider
        self.calls: list[httpx.Request] = []
        self.token_answer = lambda request: httpx.Response(200, json={"access_token": "fake-access", "token_type": "Bearer"})
        self.profiles = _profile(provider)
        self.challenge: str | None = None

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        if str(request.url).split("?")[0] == TOKEN_URLS[self.provider]:
            verifier = _sent_verifier(self.provider, request)
            if self.challenge is not None and (verifier is None or _s256(verifier) != self.challenge):
                return httpx.Response(400, json={"error": "invalid_grant"})
            return self.token_answer(request)
        answer = self.profiles.get(request.url.path)
        if answer is None:
            return httpx.Response(404, json={"message": "not faked"})
        if isinstance(answer, httpx.Response):
            return answer
        return httpx.Response(200, json=answer)

    def token_request(self) -> httpx.Request:
        return next(c for c in self.calls if str(c.url).split("?")[0] == TOKEN_URLS[self.provider])


# the fake for each provider in use, so a start can tell it the challenge it sent
_FAKES: dict[str, FakeProvider] = {}


@pytest.fixture
def provider_env(monkeypatch):
    real_client = httpx.AsyncClient
    fakes = {}
    _FAKES.clear()

    def use(provider):
        monkeypatch.setattr(settings, f"{provider}_client_id", "client-id-for-tests")
        monkeypatch.setattr(settings, f"{provider}_client_secret", "client-secret-for-tests")
        fake = FakeProvider(provider)
        fakes["current"] = fake
        _FAKES[provider] = fake

        def factory(*args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(fake.handler)
            return real_client(*args, **kwargs)

        monkeypatch.setattr(auth_route.httpx, "AsyncClient", factory)
        return fake

    return use


def _start(client, provider):
    res = client.get(f"/api/v1/auth/{provider}", follow_redirects=False)
    assert res.status_code == 307, res.text
    query = parse_qs(urlsplit(res.headers["location"]).query)
    if provider in _FAKES and "code_challenge" in query:
        _FAKES[provider].challenge = query["code_challenge"][0]
    return query


def _finish(client, provider, query=None, state=None, code="provider-code"):
    params = {"code": code, "state": state if state is not None else query["state"][0]}
    params = {k: v for k, v in params.items() if v is not None}
    return client.get(f"/api/v1/auth/{provider}/callback", params=params, follow_redirects=False)


def _users(db, provider):
    return db.query(User).filter(User.oauth_provider == provider).all()


def _s256(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()


# -- the whole flow -----------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("provider", PROVIDERS)
def test_a_new_account_signs_in_from_start_to_callback(client, db, provider_env, provider):
    fake = provider_env(provider)
    query = _start(client, provider)
    res = _finish(client, provider, query)
    assert res.status_code == 307, res.text
    assert res.headers["location"].endswith("/login?step=oauth")
    assert "refresh_token=" in "".join(res.headers.get_list("set-cookie"))
    users = _users(db, provider)
    assert len(users) == 1 and users[0].email == "person@example.com" and users[0].password_hash is None
    # the code went to the provider with our client id and nothing came back in the address
    assert "provider-code" in fake.token_request().content.decode()
    assert "token" not in res.headers["location"].split("?", 1)[1].replace("step=oauth", "")


@pytest.mark.parametrize("provider", PROVIDERS)
def test_an_existing_provider_account_signs_in_as_itself(client, db, provider_env, provider):
    fake = provider_env(provider)
    # the account is found by the provider's own id, whatever address the provider now reports
    db.add(User(name="Pat", email="pat@example.com", password_hash=None, oauth_provider=provider, oauth_id="77"))
    db.flush()
    path, key = {"google": ("/oauth2/v3/userinfo", "sub"), "github": ("/user", "id"), "microsoft": ("/v1.0/me", "id")}[provider]
    fake.profiles[path][key] = 77 if provider == "github" else "77"
    res = _finish(client, provider, _start(client, provider))
    assert res.status_code == 307, res.text
    users = _users(db, provider)
    assert len(users) == 1 and users[0].email == "pat@example.com"
    assert users[0].last_login is not None


@pytest.mark.parametrize("provider", ["google", "github"])
def test_an_invited_account_with_no_password_is_linked_by_its_verified_address(client, db, provider_env, provider):
    provider_env(provider)
    invited = User(name="Pat", email="person@example.com", password_hash=None)
    db.add(invited)
    db.flush()
    res = _finish(client, provider, _start(client, provider))
    assert res.status_code == 307, res.text
    db.refresh(invited)
    assert invited.oauth_provider == provider
    assert len(db.query(User).filter(User.email == "person@example.com").all()) == 1


@pytest.mark.parametrize("provider", ["google", "github"])
def test_an_address_held_by_a_password_account_is_not_taken_over(client, db, provider_env, provider):
    provider_env(provider)
    db.add(User(name="Owner", email="person@example.com", password_hash="x"))
    db.flush()
    res = _finish(client, provider, _start(client, provider))
    assert res.status_code == 409 and res.json()["code"] == "email_in_use"
    assert _users(db, provider) == []


def test_github_with_no_verified_address_is_refused(client, db, provider_env):
    fake = provider_env("github")
    fake.profiles["/user/emails"] = [{"email": "pat@example.com", "verified": False, "primary": True},
                                     {"email": "other@example.com", "verified": "true", "primary": False}]
    res = _finish(client, "github", _start(client, "github"))
    assert res.status_code == 400, res.text
    assert "verified" in res.json()["detail"]
    assert _users(db, "github") == []


def test_github_email_entries_that_are_not_objects_are_skipped(client, db, provider_env):
    fake = provider_env("github")
    fake.profiles["/user/emails"] = ["pat@example.com", 7, None, ["x"], {"email": 5, "verified": True, "primary": True},
                                     {"email": "person@example.com", "verified": True, "primary": True}]
    res = _finish(client, "github", _start(client, "github"))
    assert res.status_code == 307, res.text
    assert [u.email for u in _users(db, "github")] == ["person@example.com"]


def test_github_signs_in_with_a_verified_secondary_when_the_primary_is_not_verified(client, db, provider_env):
    fake = provider_env("github")
    fake.profiles["/user/emails"] = [{"email": "primary@example.com", "verified": False, "primary": True},
                                     {"email": "second@example.com", "verified": True, "primary": False}]
    res = _finish(client, "github", _start(client, "github"))
    assert res.status_code == 307, res.text
    assert [u.email for u in _users(db, "github")] == ["second@example.com"]


def test_github_prefers_the_verified_primary_over_an_earlier_verified_address(client, db, provider_env):
    fake = provider_env("github")
    fake.profiles["/user/emails"] = [{"email": "first@example.com", "verified": True, "primary": False},
                                     {"email": "person@example.com", "verified": True, "primary": True}]
    res = _finish(client, "github", _start(client, "github"))
    assert res.status_code == 307, res.text
    assert [u.email for u in _users(db, "github")] == ["person@example.com"]


def test_github_primary_must_be_literally_true(client, db, provider_env):
    # the string "true" is not GitHub's answer and does not make an address the primary
    fake = provider_env("github")
    fake.profiles["/user/emails"] = [{"email": "first@example.com", "verified": True, "primary": False},
                                     {"email": "claimed@example.com", "verified": True, "primary": "true"}]
    res = _finish(client, "github", _start(client, "github"))
    assert res.status_code == 307, res.text
    assert [u.email for u in _users(db, "github")] == ["first@example.com"]


@pytest.mark.parametrize("mail", [["person@example.com"], 42, {"a": 1}, True])
def test_a_microsoft_mail_that_is_not_text_is_a_clean_400(client, db, provider_env, mail):
    fake = provider_env("microsoft")
    fake.profiles["/v1.0/me"] = {"id": "ms-1", "mail": mail, "displayName": "Pat"}
    res = _finish(client, "microsoft", _start(client, "microsoft"))
    assert res.status_code == 400 and res.json()["code"] == "provider_error"
    assert _users(db, "microsoft") == []


def test_a_microsoft_callback_with_a_link_cookie_is_refused_before_microsoft_is_called(client, db, provider_env):
    fake = provider_env("microsoft")
    query = _start(client, "microsoft")
    client.cookies.set("oauth_link", "a-link-request", path="/api/v1/auth")
    res = _finish(client, "microsoft", query)
    # a link callback answers with a redirect to the profile page and a fixed code
    assert res.status_code == 307 and res.headers["location"].endswith("/profile?link_error=failed")
    assert fake.calls == [] and _users(db, "microsoft") == []


@pytest.mark.parametrize("provider", PROVIDERS)
def test_a_long_profile_name_is_cut_to_the_column(client, db, provider_env, provider):
    fake = provider_env(provider)
    path, key = {"google": ("/oauth2/v3/userinfo", "name"), "github": ("/user", "name"), "microsoft": ("/v1.0/me", "displayName")}[provider]
    fake.profiles[path][key] = "N" * 300
    res = _finish(client, provider, _start(client, provider))
    assert res.status_code == 307, res.text
    assert [u.name for u in _users(db, provider)] == ["N" * 100]


@pytest.mark.parametrize("provider", PROVIDERS)
def test_an_address_longer_than_the_column_is_a_clean_400(client, db, provider_env, provider):
    fake = provider_env(provider)
    fake.profiles = _profile(provider, email="a" * 140 + "@example.com")
    res = _finish(client, provider, _start(client, provider))
    assert res.status_code == 400 and res.json()["code"] == "provider_error"
    assert _users(db, provider) == []


def test_google_with_an_unverified_address_is_refused(client, db, provider_env):
    fake = provider_env("google")
    fake.profiles["/oauth2/v3/userinfo"] = {"sub": "g-1", "email": "pat@example.com", "email_verified": "true"}
    res = _finish(client, "google", _start(client, "google"))
    assert res.status_code == 400
    assert _users(db, "google") == []


# -- state and code -----------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("provider", PROVIDERS)
def test_a_state_that_does_not_match_is_refused_before_the_provider_is_called(client, db, provider_env, provider):
    fake = provider_env(provider)
    _start(client, provider)
    res = _finish(client, provider, state="forged-state")
    assert res.status_code == 400 and res.json()["code"] == "oauth_state_invalid"
    assert fake.calls == [] and _users(db, provider) == []


@pytest.mark.parametrize("provider", PROVIDERS)
def test_a_missing_code_is_refused_before_the_provider_is_called(client, db, provider_env, provider):
    fake = provider_env(provider)
    query = _start(client, provider)
    res = _finish(client, provider, query, code=None)
    assert res.status_code == 422 and res.json()["code"] == "provider_error"
    assert fake.calls == []


@pytest.mark.parametrize("provider", PROVIDERS)
def test_a_callback_with_no_state_cookie_at_all_is_refused(client, provider_env, provider):
    fake = provider_env(provider)
    res = client.get(f"/api/v1/auth/{provider}/callback", params={"code": "c", "state": "s"}, follow_redirects=False)
    assert res.status_code == 400 and res.json()["code"] == "oauth_state_invalid"
    assert fake.calls == []


# -- PKCE -----------------------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("provider", PROVIDERS)
def test_the_start_sends_an_s256_challenge_and_the_callback_the_matching_verifier(client, provider_env, provider):
    fake = provider_env(provider)
    query = _start(client, provider)
    assert query["code_challenge_method"] == ["S256"]
    challenge = query["code_challenge"][0]
    assert len(challenge) == 43
    verifier = client.cookies.get("oauth_pkce")
    assert verifier and 43 <= len(verifier) <= 128 and verifier not in json.dumps(query)
    assert _finish(client, provider, query).status_code == 307
    body = fake.token_request().content.decode()
    sent = json.loads(body)["code_verifier"] if provider == "github" else parse_qs(body)["code_verifier"][0]
    assert sent == verifier and _s256(sent) == challenge


@pytest.mark.parametrize("provider", PROVIDERS)
def test_a_verifier_that_does_not_match_the_challenge_is_refused_by_the_provider(client, db, provider_env, provider):
    # the fake checks the pair the way the provider does, so a route that sent another verifier would fail every sign-in
    provider_env(provider)
    query = _start(client, provider)
    client.cookies.delete("oauth_pkce", path="/api/v1/auth")
    client.cookies.set("oauth_pkce", "v" * 86, path="/api/v1/auth")
    res = _finish(client, provider, query)
    assert res.status_code == 400 and res.json()["code"] == "provider_error"
    assert _users(db, provider) == []


@pytest.mark.parametrize("provider", PROVIDERS)
def test_each_start_gets_its_own_verifier(client, provider_env, provider):
    provider_env(provider)
    first = _start(client, provider)["code_challenge"][0]
    second = _start(client, provider)["code_challenge"][0]
    assert first != second


@pytest.mark.parametrize("provider", PROVIDERS)
def test_a_callback_without_the_verifier_is_refused_before_the_provider_is_called(client, provider_env, provider):
    fake = provider_env(provider)
    query = _start(client, provider)
    client.cookies.delete("oauth_pkce", path="/api/v1/auth")
    res = _finish(client, provider, query)
    assert res.status_code == 400 and res.json()["code"] == "oauth_state_invalid"
    assert fake.calls == []


@pytest.mark.parametrize("provider", PROVIDERS)
def test_a_successful_sign_in_clears_the_state_and_the_verifier(client, provider_env, provider):
    provider_env(provider)
    res = _finish(client, provider, _start(client, provider))
    cleared = [h for h in res.headers.get_list("set-cookie") if "Max-Age=0" in h]
    assert {h.split("=")[0] for h in cleared} >= {"oauth_state", "oauth_pkce"}


def test_the_link_start_sends_a_challenge_too(client, db, auth_headers, admin_user, provider_env):
    provider_env("google")
    res = client.post("/api/v1/auth/link/google", json={"password": "Admin1234!"}, headers=auth_headers)
    assert res.status_code == 200, res.text
    query = parse_qs(urlsplit(res.json()["authorize_url"]).query)
    assert query["code_challenge_method"] == ["S256"] and len(query["code_challenge"][0]) == 43
    assert res.cookies.get("oauth_pkce")


# -- a provider that answers badly gives a clean error ------------------------------------------------------------------------

@pytest.mark.parametrize("provider", PROVIDERS)
def test_a_token_answer_that_is_not_json_is_a_502(client, db, provider_env, provider):
    fake = provider_env(provider)
    fake.token_answer = lambda request: httpx.Response(200, text="<html>gateway error</html>")
    res = _finish(client, provider, _start(client, provider))
    assert res.status_code == 502 and res.json()["code"] == "provider_error"
    assert "<html>" not in res.text and _users(db, provider) == []


@pytest.mark.parametrize("answer", [{"token_type": "Bearer"}, {"access_token": ""}, {"access_token": 12}, ["access_token"], "a string"])
@pytest.mark.parametrize("provider", PROVIDERS)
def test_a_token_answer_without_an_access_token_is_a_clean_error(client, db, provider_env, provider, answer):
    fake = provider_env(provider)
    fake.token_answer = lambda request: httpx.Response(200, json=answer)
    res = _finish(client, provider, _start(client, provider))
    assert res.status_code in (400, 502), res.text
    assert res.json()["code"] == "provider_error"
    assert _users(db, provider) == []


@pytest.mark.parametrize("provider", PROVIDERS)
def test_the_providers_error_description_never_reaches_our_reply(client, provider_env, provider):
    fake = provider_env(provider)
    fake.token_answer = lambda request: httpx.Response(400, json={
        "error": "invalid_grant", "error_description": "<script>steal()</script> call +44 7700 900000 for help",
    })
    res = _finish(client, provider, _start(client, provider))
    assert res.status_code == 400 and res.json()["code"] == "provider_error"
    assert "steal" not in res.text and "7700" not in res.text and "invalid_grant" not in res.text


@pytest.mark.parametrize("provider,path,missing", [
    ("google", "/oauth2/v3/userinfo", {"email": "p@example.com", "email_verified": True}),
    ("github", "/user", {"login": "pat"}),
    ("microsoft", "/v1.0/me", {"mail": "p@example.com"}),
    ("google", "/oauth2/v3/userinfo", {"sub": "", "email": "p@example.com", "email_verified": True}),
    ("github", "/user", {"id": None, "login": "pat"}),
    ("microsoft", "/v1.0/me", {"id": True, "mail": "p@example.com"}),
])
def test_a_profile_without_its_id_is_a_502(client, db, provider_env, provider, path, missing):
    fake = provider_env(provider)
    fake.profiles[path] = missing
    res = _finish(client, provider, _start(client, provider))
    assert res.status_code == 502 and res.json()["code"] == "provider_error"
    assert _users(db, provider) == []


@pytest.mark.parametrize("provider", PROVIDERS)
def test_a_token_answer_nested_too_deep_to_parse_is_a_502(client, db, provider_env, provider):
    fake = provider_env(provider)
    fake.token_answer = lambda request: httpx.Response(200, text="[" * 200_000 + "]" * 200_000)
    res = _finish(client, provider, _start(client, provider))
    assert res.status_code == 502 and res.json()["code"] == "provider_error"


def test_a_providers_error_code_cannot_forge_a_log_line(client, provider_env):
    fake = provider_env("google")
    fake.token_answer = lambda request: httpx.Response(400, json={"error": "bad\nERROR app forged line"})
    seen = []
    handler = logging.Handler()
    handler.emit = seen.append
    log = logging.getLogger(auth_route.__name__)
    log.addHandler(handler)
    try:
        res = _finish(client, "google", _start(client, "google"))
    finally:
        log.removeHandler(handler)
    assert res.status_code == 400
    lines = [r.getMessage() for r in seen if "was refused" in r.getMessage()]
    assert lines and all("\n" not in line for line in lines)


@pytest.mark.parametrize("provider", PROVIDERS)
def test_a_profile_answer_that_is_not_json_is_a_502(client, provider_env, provider):
    fake = provider_env(provider)
    path = next(iter(fake.profiles))
    fake.profiles[path] = httpx.Response(200, text="not json")
    res = _finish(client, provider, _start(client, provider))
    assert res.status_code == 502 and res.json()["code"] == "provider_error"


@pytest.mark.parametrize("provider", PROVIDERS)
def test_a_provider_that_cannot_be_reached_is_a_502(client, monkeypatch, provider_env, provider):
    fake = provider_env(provider)

    def down(request):
        raise httpx.ConnectError("connection refused", request=request)

    fake.token_answer = down
    res = _finish(client, provider, _start(client, provider))
    assert res.status_code == 502 and res.json()["code"] == "provider_error"


# -- a provider with no client id is switched off ---------------------------------------------------------------------------

@pytest.mark.parametrize("provider", PROVIDERS)
def test_with_the_client_id_unset_each_route_answers_501_and_the_list_hides_it(client, monkeypatch, provider):
    for name in PROVIDERS:
        monkeypatch.setattr(settings, f"{name}_client_id", "client-id-for-tests")
    monkeypatch.setattr(settings, f"{provider}_client_id", "")
    start = client.get(f"/api/v1/auth/{provider}", follow_redirects=False)
    assert start.status_code == 501 and start.json()["code"] == "provider_not_configured"
    client.cookies.set("oauth_state", "s", path="/api/v1/auth")
    back = client.get(f"/api/v1/auth/{provider}/callback", params={"code": "c", "state": "s"}, follow_redirects=False)
    assert back.status_code == 501 and back.json()["code"] == "provider_not_configured"
    listed = client.get("/api/v1/auth/providers").json()["providers"]
    assert provider not in listed and set(listed) == set(PROVIDERS) - {provider}
