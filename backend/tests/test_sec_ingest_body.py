"""
The body limits of the two ingest routes, counted on the bytes actually received.

A check of Content-Length alone lets a chunked body (which has none) or a header that lies through at any size. These tests
drive the app at the ASGI level, so the body arrives in the chunks the test chooses and the header says whatever the test
says, which a test client that sends one honest body cannot do.
"""

import asyncio
import json

import pytest
from starlette.requests import Request

from app.main import app
from app.routes import telemetry as telemetry_route
from app.services import ingest_limit

SINGLE = "/api/v1/telemetry"
BATCH = "/api/v1/telemetry/batch"


@pytest.fixture(autouse=True)
def _fresh_limits():
    ingest_limit.reset()
    yield
    ingest_limit.reset()


def _asgi_post(path, chunks, key="not-a-real-key", content_length=None):
    """POST the chunks as one body. Returns (status, json body, how many times the app asked for the body).

    A chunk that is a dict is handed over as the message itself, so a test can have the client leave mid-body."""
    pending = list(chunks)
    asked = {"n": 0}
    sent = []

    async def receive():
        asked["n"] += 1
        if pending:
            body = pending.pop(0)
            if isinstance(body, dict):
                return body
            return {"type": "http.request", "body": body, "more_body": bool(pending)}
        # the client is still connected and has nothing more to send
        await asyncio.sleep(3600)

    async def send(message):
        sent.append(message)

    headers = [(b"content-type", b"application/json"), (b"x-api-key", key.encode())]
    if content_length is not None:
        headers.append((b"content-length", str(content_length).encode("latin-1")))
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST", "scheme": "http",
        "path": path, "raw_path": path.encode(), "query_string": b"", "root_path": "", "headers": headers,
        "client": ("127.0.0.1", 50000), "server": ("testserver", 80),
    }

    async def run():
        await asyncio.wait_for(app(scope, receive, send), timeout=30)

    asyncio.run(run())
    start = next(m for m in sent if m["type"] == "http.response.start")
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return start["status"], json.loads(body) if body else None, asked["n"]


def _split(data: bytes, size: int) -> list[bytes]:
    return [data[i:i + size] for i in range(0, len(data), size)]


def _padded(document: dict, size: int) -> bytes:
    # JSON allows any amount of white space after the value, so a valid body can be made exactly this long
    raw = json.dumps(document).encode()
    assert len(raw) <= size
    return raw + b" " * (size - len(raw))


# -- a chunked body with no Content-Length ----------------------------------------------------------------------------------

def test_a_chunked_batch_over_the_limit_is_refused_and_reading_stops_at_the_limit():
    chunk = 64 * 1024
    chunks = [b" " * chunk] * 20
    status, body, asked = _asgi_post(BATCH, chunks)
    assert status == 413
    assert body["code"] == "body_too_large" and body["request_id"]
    # 10 chunks are the first past 600,000 bytes. The other 10 are never asked for
    over_after = telemetry_route.BATCH_MAX_BODY_BYTES // chunk + 1
    assert asked == over_after < len(chunks)


def test_a_chunked_single_reading_over_its_limit_is_refused_and_reading_stops():
    chunk = 16 * 1024
    chunks = [b" " * chunk] * 10
    status, body, asked = _asgi_post(SINGLE, chunks)
    assert status == 413 and body["code"] == "body_too_large"
    assert asked == telemetry_route.SINGLE_MAX_BODY_BYTES // chunk + 1 < len(chunks)


# -- a Content-Length that lies --------------------------------------------------------------------------------------------

@pytest.mark.parametrize("path,limit", [(BATCH, telemetry_route.BATCH_MAX_BODY_BYTES), (SINGLE, telemetry_route.SINGLE_MAX_BODY_BYTES)])
def test_a_small_content_length_does_not_let_a_large_body_through(path, limit):
    chunks = _split(b" " * (limit + 50_000), 32 * 1024)
    status, body, asked = _asgi_post(path, chunks, content_length=100)
    assert status == 413 and body["code"] == "body_too_large"
    assert asked < len(chunks)


@pytest.mark.parametrize("path,limit", [(BATCH, telemetry_route.BATCH_MAX_BODY_BYTES), (SINGLE, telemetry_route.SINGLE_MAX_BODY_BYTES)])
def test_a_declared_length_over_the_limit_is_refused_before_any_byte_is_read(path, limit):
    status, body, asked = _asgi_post(path, [b"{}"], content_length=limit + 1)
    assert status == 413 and body["code"] == "body_too_large"
    assert asked == 0


# -- exactly at the limit and one byte over --------------------------------------------------------------------------------

def test_a_batch_body_of_exactly_the_limit_is_read_and_stored(client, device):
    data = _padded({"readings": [{"temperature": 21.0}]}, telemetry_route.BATCH_MAX_BODY_BYTES)
    res = client.post(BATCH, content=data, headers={"X-API-Key": device.api_key, "content-type": "application/json"})
    assert res.status_code == 200, res.text
    assert res.json()["stored"] == 1


def test_a_batch_body_one_byte_over_the_limit_is_refused(client, device):
    data = _padded({"readings": [{"temperature": 21.0}]}, telemetry_route.BATCH_MAX_BODY_BYTES + 1)
    res = client.post(BATCH, content=data, headers={"X-API-Key": device.api_key, "content-type": "application/json"})
    assert res.status_code == 413 and res.json()["code"] == "body_too_large"


def test_a_chunked_batch_of_exactly_the_limit_is_read_and_stored(client, device):
    data = _padded({"readings": [{"temperature": 21.0}, {"temperature": 22.0}]}, telemetry_route.BATCH_MAX_BODY_BYTES)
    status, body, _ = _asgi_post(BATCH, _split(data, 50_000), key=device.api_key)
    assert status == 200, body
    assert body["stored"] == 2


def test_a_chunked_single_reading_of_exactly_the_limit_is_stored(client, device):
    data = _padded({"temperature": 21.0}, telemetry_route.SINGLE_MAX_BODY_BYTES)
    status, body, _ = _asgi_post(SINGLE, _split(data, 10_000), key=device.api_key)
    assert status == 201, body
    assert body["temperature"] == 21.0


def test_a_single_reading_one_byte_over_its_limit_is_refused(client, device):
    data = _padded({"temperature": 21.0}, telemetry_route.SINGLE_MAX_BODY_BYTES + 1)
    res = client.post(SINGLE, content=data, headers={"X-API-Key": device.api_key, "content-type": "application/json"})
    assert res.status_code == 413 and res.json()["code"] == "body_too_large"


LIMITS = [(BATCH, telemetry_route.BATCH_MAX_BODY_BYTES), (SINGLE, telemetry_route.SINGLE_MAX_BODY_BYTES)]


@pytest.mark.parametrize("path,limit", LIMITS)
def test_a_chunked_body_one_byte_over_the_limit_is_refused_by_the_count(path, limit):
    # no Content-Length, so only the count of the bytes read can refuse it. The last piece is the one byte too many
    status, body, asked = _asgi_post(path, [b" " * limit, b" "])
    assert status == 413 and body["code"] == "body_too_large"
    assert asked == 2


@pytest.mark.parametrize("path,limit", LIMITS)
def test_a_body_one_byte_longer_than_a_content_length_of_exactly_the_limit_is_refused(path, limit):
    # the header says the body fits, so the header check lets it in and the count must refuse it
    status, body, asked = _asgi_post(path, [b" " * limit, b" "], content_length=limit)
    assert status == 413 and body["code"] == "body_too_large"
    assert asked == 2


@pytest.mark.parametrize("path", [BATCH, SINGLE])
def test_a_client_that_leaves_mid_body_gets_a_400_and_not_a_500(path):
    status, body, _ = _asgi_post(path, [b'{"readings": [', {"type": "http.disconnect"}])
    assert status == 400 and body["code"] == "bad_request"
    # the route's own answer raised as the disconnect arrives. The framework's general parse failure would say otherwise
    assert body["detail"] == "The request body ended before it was complete."


@pytest.mark.parametrize("length,over", [
    # a superscript digit passes isdigit() and int() refuses it. A run of 5,000 digits is over int()'s own limit
    ("\u00b2", False), ("1" * 5000, True), ("12a", False), (" 70000 ", True), ("65536", False), ("65537", True),
])
def test_a_content_length_that_is_not_a_plain_number_never_raises(length, over):
    # judged on its own: a real server refuses such a header before the app sees it
    scope = {"type": "http", "method": "POST", "path": SINGLE, "headers": [(b"content-length", length.encode("latin-1"))]}
    assert telemetry_route.declared_length_over(Request(scope), telemetry_route.SINGLE_MAX_BODY_BYTES) is over


# -- ordinary traffic is unchanged -----------------------------------------------------------------------------------------

def test_an_ordinary_post_and_batch_are_unchanged(client, device):
    res = client.post(SINGLE, json={"temperature": 20.5, "boot": 1, "seq": 1}, headers={"X-API-Key": device.api_key})
    assert res.status_code == 201, res.text
    res = client.post(BATCH, json={"readings": [{"temperature": 21.0, "boot": 1, "seq": 2}, {"temperature": 22.0, "boot": 1, "seq": 3}]},
                      headers={"X-API-Key": device.api_key})
    assert res.status_code == 200, res.text
    assert res.json()["stored"] == 2


def test_a_wrong_key_under_the_limit_is_still_a_401(client):
    res = client.post(SINGLE, json={"temperature": 20.5}, headers={"X-API-Key": "not-a-real-key"})
    assert res.status_code == 401


def test_the_limits_match_what_the_proxy_allows():
    # Nginx allows 64k at server level (the single reading) and 600000 on the batch route (infra/nginx). A body the API would take must never be
    # stopped by the proxy, so the two must agree
    assert telemetry_route.SINGLE_MAX_BODY_BYTES == 65536
    assert telemetry_route.BATCH_MAX_BODY_BYTES == 600_000
