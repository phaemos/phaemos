"""
The public /status answer that an external uptime monitor polls for the keyword "operational".

The monitor matches the raw body, so these tests read the raw text as well as the parsed fields. The degraded paths run the
real database and Redis checks against a database and a Redis that refuse the connection, so a check that stopped catching
its own failure would show up here as an error and not as a pass.
"""

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.config import settings
from app.routes import health

KEYWORD = "operational"
# nothing listens on port 1, so a connection there is refused at once and no test waits on a timeout
REFUSED_DB_URL = "postgresql://postgres:password@127.0.0.1:1/nothing_here_test"
REFUSED_REDIS_URL = "redis://127.0.0.1:1/0"


class _AnsweringRedis:
    def ping(self):
        return True


@pytest.fixture
def redis_answers(monkeypatch):
    # CI runs the suite with no Redis server, so the healthy path stands Redis in at the client the check builds. The
    # check's own code (from_url, then ping) still runs
    import redis as redis_lib

    monkeypatch.setattr(redis_lib, "from_url", lambda *a, **k: _AnsweringRedis())


@pytest.fixture
def database_down(monkeypatch):
    engine = create_engine(REFUSED_DB_URL, pool_pre_ping=False)
    monkeypatch.setattr(health, "SessionLocal", sessionmaker(bind=engine))
    yield
    engine.dispose()


@pytest.fixture
def redis_down(monkeypatch):
    monkeypatch.setattr(settings, "redis_url", REFUSED_REDIS_URL)


def test_healthy_body_carries_the_exact_keyword(client, redis_answers):
    res = client.get("/status")
    assert res.status_code == 200
    body = res.json()
    assert body["status"] == KEYWORD
    assert body["database"] == "ok" and body["redis"] == "ok" and body["api"] == "ok"
    # the monitor matches the raw text, so the keyword must appear there exactly as written
    assert f'"status":"{KEYWORD}"' in res.text.replace(" ", "")


def test_database_down_is_degraded(client, redis_answers, database_down):
    res = client.get("/status")
    # 200 either way: the monitor reads the keyword, not the status code
    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "degraded"
    assert body["database"] == "error"
    assert body["redis"] == "ok"


def test_redis_down_is_degraded(client, redis_down):
    res = client.get("/status")
    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "degraded"
    assert body["redis"] == "error"
    assert body["database"] == "ok"


def test_both_down_is_degraded(client, database_down, redis_down):
    body = client.get("/status").json()
    assert (body["status"], body["database"], body["redis"]) == ("degraded", "error", "error")


DOWN_CASES = [["database_down", "redis_answers"], ["redis_down"], ["database_down", "redis_down"]]
# release names a deployment might set. The last two hold the keyword, which must never reach a degraded body
VERSIONS = ["unreleased", "v2.9.0", "2.9.0-rc.1+abc123", "2.9.0-operational", "Operational build"]


@pytest.mark.parametrize("fixtures", DOWN_CASES, ids=["database", "redis", "both"])
@pytest.mark.parametrize("version", VERSIONS)
def test_degraded_body_never_contains_the_keyword(client, request, monkeypatch, fixtures, version):
    # a degraded answer that still held the word anywhere (a field, a message, the version) would keep the monitor green
    monkeypatch.setattr(settings, "release_version", version)
    for name in fixtures:
        request.getfixturevalue(name)
    res = client.get("/status")
    assert res.json()["status"] == "degraded"
    assert KEYWORD not in res.text.lower()


@pytest.mark.parametrize(
    ("version", "published"),
    [
        ("unreleased", "unreleased"),
        ("v2.9.0", "v2.9.0"),
        ("2.9.0-rc.1+abc123", "2.9.0-rc.1+abc123"),
        ("2.9.0-operational", "unknown"),
        ("OPERATIONAL", "unknown"),
        ("2.9.0 <b>", "unknown"),
        ("", "unknown"),
        ("x" * 65, "unknown"),
    ],
)
def test_the_published_version_is_a_plain_release_tag(client, redis_answers, monkeypatch, version, published):
    monkeypatch.setattr(settings, "release_version", version)
    assert client.get("/status").json()["version"] == published


def test_the_status_values_are_only_the_two_the_monitor_knows():
    # a third value (say "partial") would read as down to a keyword monitor without anyone deciding that
    assert set(health.Status.model_fields["status"].annotation.__args__) == {"operational", "degraded"}
