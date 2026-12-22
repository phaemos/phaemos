"""
Settings from the attacker's side and the operator's: only the JWT algorithm the keys fit, provider redirect addresses that
cannot leak a sign-in code, the /metrics allow list and an example file that names every setting the code reads.
"""

import re
import secrets
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.config import JWT_ALGORITHMS, Settings, redirect_uri_problem

BACKEND = Path(__file__).resolve().parents[1]


def _settings(**values):
    # _env_file=None keeps a local .env from filling in values the test leaves out
    values.setdefault("secret_key", secrets.token_hex(32))
    values.setdefault("environment", "production")
    values.setdefault("database_url", "postgresql://u@db:5432/x")
    return Settings(_env_file=None, **values)


# -- the JWT algorithm ------------------------------------------------------------------------------------------------------

def test_the_default_algorithm_is_hs256_and_is_allowed():
    assert _settings().algorithm == "HS256"
    assert JWT_ALGORITHMS == ("HS256",)


@pytest.mark.parametrize("algorithm", ["none", "None", "", "hs256", "HS384", "HS512", "RS256", "ES256", "PS256", "EdDSA", "HS256 "])
@pytest.mark.parametrize("environment", ["production", "development"])
def test_any_other_algorithm_stops_the_start(algorithm, environment):
    with pytest.raises(ValidationError, match="ALGORITHM"):
        _settings(algorithm=algorithm, environment=environment)


@pytest.mark.parametrize("value", ["none", "HS512", "RS256", " HS256x"])
def test_an_algorithm_from_the_environment_is_judged_too(monkeypatch, value):
    # in production the setting arrives as an environment variable, not as a keyword
    monkeypatch.setenv("ALGORITHM", value)
    with pytest.raises(ValidationError, match="ALGORITHM"):
        _settings()


def test_hs256_from_the_environment_starts(monkeypatch):
    monkeypatch.setenv("ALGORITHM", "HS256")
    assert _settings().algorithm == "HS256"


def test_the_key_each_token_is_signed_with_fits_the_allowed_algorithm():
    # an HMAC key must be at least as long as the hash's output (RFC 7518 section 3.2): 32 bytes for HS256
    from app.services.keys import PURPOSES, derive_key
    assert all(len(derive_key(purpose)) >= 32 for purpose in PURPOSES)


# -- provider redirect addresses --------------------------------------------------------------------------------------------

@pytest.mark.parametrize("uri", [
    "http://api.phaemos.com/api/v1/auth/google/callback",
    "https://localhost/api/v1/auth/google/callback",
    "https://localhost:8000/cb",
    "https://127.0.0.1/cb",
    "https://127.0.1.1/cb",
    "https://[::1]/cb",
    "https://0.0.0.0/cb",
    "https://app.localhost/cb",
    "HTTP://api.phaemos.com/cb",
    "https:///cb",
    "api.phaemos.com/cb",
    # other spellings of this machine: a trailing dot, the long and mapped IPv6 forms, the unspecified address and the
    # numeric IPv4 forms the C library reads
    "https://localhost./cb",
    "https://app.localhost./cb",
    "https://[0:0:0:0:0:0:0:1]/cb",
    "https://[::ffff:127.0.0.1]/cb",
    "https://[::ffff:0.0.0.0]/cb",
    "https://[::]/cb",
    "https://2130706433/cb",
    "https://0x7f000001/cb",
    "https://0x7f.0.0.1/cb",
    "https://0177.0.0.1/cb",
    "https://127.1/cb",
    "https://0/cb",
    "https://./cb",
])
def test_an_unsafe_redirect_address_is_named(uri):
    assert redirect_uri_problem(uri)


@pytest.mark.parametrize("uri", [
    "https://api.phaemos.com/api/v1/auth/github/callback", "https://api.phaemos.com./cb", "https://cafe.bad/cb",
    "https://deadbeef/cb", "https://203.0.113.7/cb", "https://[2001:db8::1]/cb",
])
def test_a_public_https_redirect_address_passes(uri):
    assert redirect_uri_problem(uri) is None


@pytest.mark.parametrize("provider", ["google", "github", "microsoft"])
def test_production_with_a_provider_on_its_localhost_default_refuses_to_start(provider):
    with pytest.raises(ValidationError, match=f"{provider.upper()}_REDIRECT_URI"):
        _settings(**{f"{provider}_client_id": "client-id-for-tests"})


@pytest.mark.parametrize("provider", ["google", "github", "microsoft"])
def test_production_with_a_provider_on_plain_http_refuses_to_start(provider):
    with pytest.raises(ValidationError, match="https"):
        _settings(**{f"{provider}_client_id": "client-id-for-tests", f"{provider}_redirect_uri": "http://api.phaemos.com/cb"})


@pytest.mark.parametrize("provider", ["google", "github", "microsoft"])
def test_production_with_a_public_https_redirect_starts(provider):
    assert _settings(**{f"{provider}_client_id": "client-id-for-tests",
                        f"{provider}_redirect_uri": f"https://api.phaemos.com/api/v1/auth/{provider}/callback"})


def test_a_provider_that_is_switched_off_is_not_judged():
    # an unset client id is the switch that turns a provider off, so its localhost default must not stop the start
    assert _settings(google_client_id="", github_client_id="  ", microsoft_client_id="")


@pytest.mark.parametrize("provider", ["google", "github", "microsoft"])
def test_a_client_id_of_spaces_is_switched_off_everywhere(provider):
    # the routes and the provider list read the stored value, so it must be the empty string the start-up check judged
    s = _settings(**{f"{provider}_client_id": "   "})
    assert getattr(s, f"{provider}_client_id") == ""


def test_the_redirect_address_judged_is_the_one_stored():
    s = _settings(github_client_id="client-id-for-tests", github_redirect_uri="  https://api.phaemos.com/cb  ")
    assert s.github_redirect_uri == "https://api.phaemos.com/cb"


def test_development_keeps_its_localhost_redirects():
    assert _settings(environment="development", database_url="postgresql://u@localhost:5432/x",
                     google_client_id="client-id-for-tests", github_client_id="client-id-for-tests")


# -- the /metrics allow list ------------------------------------------------------------------------------------------------

def test_metrics_networks_are_parsed():
    s = _settings(metrics_allowed_networks=" 172.30.0.0/24, fd00::/64 ,")
    assert [str(n) for n in s.metrics_networks] == ["172.30.0.0/24", "fd00::/64"]
    assert _settings().metrics_networks == []


@pytest.mark.parametrize("value", ["not-a-network", "172.30.0.0/33", "172.30.0.0/24,999.1.1.1"])
def test_a_metrics_network_that_does_not_parse_stops_the_start(value):
    with pytest.raises(ValidationError, match="METRICS_ALLOWED_NETWORKS"):
        _settings(metrics_allowed_networks=value)


# -- the named rate limits -------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("name", ["anonymous", "signed_in", "write", "sensitive"])
@pytest.mark.parametrize("value", ["", "20", "20/", "abc", "20/fortnight", "0/minute", "-1/minute", "20 per minute"])
def test_a_rate_limit_that_does_not_parse_stops_the_start(name, value):
    with pytest.raises(ValidationError, match=f"RATE_LIMIT_{name.upper()}"):
        _settings(**{f"rate_limit_{name}": value})


@pytest.mark.parametrize("value", ["120/minute", "20/hour", "5/second", "1000/day", " 30 / minutes "])
def test_a_rate_limit_both_counters_read_is_accepted(value):
    import limits
    from app.limiter import parse_limit
    s = _settings(rate_limit_write=value)
    # the API's own counter and the library behind a route's own limit both read it
    assert parse_limit(s.rate_limit_write)[0] > 0
    assert limits.parse_many(s.rate_limit_write)


# -- the example file -------------------------------------------------------------------------------------------------------

def _example_names(path: Path) -> set[str]:
    # a setting is listed when its NAME= appears at the start of a line, set or commented out
    return set(re.findall(r"^#?\s*([A-Z][A-Z0-9_]*)=", path.read_text(), re.M))


def test_backend_env_example_lists_every_setting():
    listed = _example_names(BACKEND / ".env.example")
    missing = sorted(name.upper() for name in Settings.model_fields if name.upper() not in listed)
    assert not missing, f"add these to backend/.env.example: {', '.join(missing)}"


def test_the_root_env_example_lists_every_setting():
    root = BACKEND.parent / ".env.example"
    if not root.exists():
        pytest.skip("the root example is not in this checkout (the backend test container mounts backend/ only)")
    listed = _example_names(root)
    missing = sorted(name.upper() for name in Settings.model_fields if name.upper() not in listed)
    assert not missing, f"add these to .env.example: {', '.join(missing)}"


@pytest.mark.parametrize("name", [".env.example", "../.env.example"])
def test_a_commented_on_or_off_line_shows_the_built_in_default(name):
    # both files say a commented line shows the default. For an on or off setting the wrong one is the unsafe one
    path = (BACKEND / name).resolve()
    if not path.exists():
        pytest.skip(f"{name} is not in this checkout")
    shown = re.findall(r"^#\s*([A-Z][A-Z0-9_]*)=(true|false)\s*$", path.read_text(), re.M)
    assert shown
    for setting, value in shown:
        field = Settings.model_fields.get(setting.lower())
        if field is not None and isinstance(field.default, bool):
            assert value == str(field.default).lower(), f"{name} shows {setting}={value}, the default is {field.default}"


@pytest.mark.parametrize("name", [".env.example", "../.env.example"])
def test_no_example_claims_an_unset_trusted_proxies_trusts_private_ranges(name):
    # the real default is empty: forwarded headers are ignored. An example that says otherwise invites a wide range
    path = (BACKEND / name).resolve()
    if not path.exists():
        pytest.skip(f"{name} is not in this checkout")
    text = path.read_text()
    assert Settings.model_fields["trusted_proxies"].default == ""
    assert "10.0.0.0/8" not in text and "192.168.0.0/16" not in text
    assert "private-range default" not in text and "default is loopback and the private ranges" not in text
    # every value an example shows must be one the start-up check does not warn about: one address, never a wide range
    shown = [v.strip() for v in re.findall(r"^#?\s*TRUSTED_PROXIES=(.*)$", text, re.M) if v.strip()]
    for value in shown:
        assert _settings(trusted_proxies=value).proxy_mode()[1] is None, f"{name} shows TRUSTED_PROXIES={value}"


def test_the_wide_range_check_the_example_test_relies_on_still_warns():
    assert _settings(trusted_proxies="172.16.0.0/12").proxy_mode()[1]
    assert _settings(trusted_proxies="172.29.0.1/32").proxy_mode()[1] is None
