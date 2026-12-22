"""
NulGuard reads a body to look for a NUL character. It must count what it reads, because the declared Content-Length is the
client's word: a body that runs past the limit is refused once it passes the limit and is never held whole. A chunked body
with no Content-Length is read and counted the same way.
"""

import asyncio
import json

from app.middleware import _MAX_BODY_TO_CHECK, NulGuard

_CHUNK = 100_000


def _run(chunks, *, length, ctype=b"application/json", endless=False, disconnect=False):
    """Drive NulGuard with the given body pieces. Returns (status, reply body, what the app read, receive calls)."""
    reached = []
    sent = []
    calls = {"n": 0}

    async def app(scope, receive, send):
        body, more = b"", True
        while more:
            message = await receive()
            body += message.get("body", b"")
            # a guard that let an endless body through must fail the test and not hang it
            more = message.get("more_body", False) and len(body) <= 2 * _MAX_BODY_TO_CHECK
        reached.append(body)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    async def send(message):
        sent.append(message)

    async def receive():
        calls["n"] += 1
        index = calls["n"] - 1
        if endless:
            return {"type": "http.request", "body": b"x" * _CHUNK, "more_body": True}
        if index < len(chunks):
            # a client that leaves sends its pieces as unfinished and then goes
            return {"type": "http.request", "body": chunks[index], "more_body": disconnect or index < len(chunks) - 1}
        return {"type": "http.disconnect"}

    headers = [(b"content-type", ctype)]
    # None leaves the header out, as a chunked body does
    if length is not None:
        headers.append((b"content-length", length))
    scope = {"type": "http", "method": "POST", "path": "/api/v1/auth/login", "query_string": b"",
             "state": {"request_id": "req-12345678"}, "headers": headers}
    asyncio.run(NulGuard(app)(scope, receive, send))
    if not sent:
        return None, b"", reached, calls["n"]
    start = next(m for m in sent if m["type"] == "http.response.start")
    reply = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return start["status"], reply, reached, calls["n"]


def test_a_small_lying_content_length_with_a_body_past_the_limit_is_refused_once_it_passes_the_limit():
    # the client declares 10 bytes and keeps sending 100 kB pieces for ever
    status, reply, reached, calls = _run([], length=b"10", endless=True)
    assert status == 413
    assert json.loads(reply) == {"code": "payload_too_large", "detail": "The request body is larger than this route accepts.",
                                 "request_id": "req-12345678"}
    assert reached == []
    # reading stops at the first piece past the limit and not one piece later
    assert calls == _MAX_BODY_TO_CHECK // _CHUNK + 1


def test_a_small_json_body_with_a_nul_is_still_refused():
    body = b'{"email": "a\\u0000@example.com"}'
    status, reply, reached, _ = _run([body], length=str(len(body)).encode())
    assert status == 422
    assert json.loads(reply)["code"] == "nul_character"
    assert reached == []
    raw = b'{"email": "a\x00@example.com"}'
    assert _run([raw], length=str(len(raw)).encode())[0] == 422


def test_an_ordinary_small_body_reaches_the_app_whole():
    body = b'{"email": "a@example.com"}'
    assert _run([body], length=str(len(body)).encode())[::2] == (200, [body])


def test_a_body_exactly_at_the_limit_passes():
    pieces = [b"x" * _CHUNK] * (_MAX_BODY_TO_CHECK // _CHUNK)
    assert sum(map(len, pieces)) == _MAX_BODY_TO_CHECK
    status, _, reached, _ = _run(pieces, length=str(_MAX_BODY_TO_CHECK).encode())
    assert status == 200
    assert reached == [b"".join(pieces)]


def test_one_byte_over_the_limit_is_refused():
    pieces = [b"x" * _CHUNK] * (_MAX_BODY_TO_CHECK // _CHUNK) + [b"x"]
    status, reply, reached, _ = _run(pieces, length=str(_MAX_BODY_TO_CHECK).encode())
    assert (status, json.loads(reply)["code"], reached) == (413, "payload_too_large", [])


def test_the_content_type_is_judged_by_its_main_type():
    body = b'{"a": "\\u0000"}'
    # a parameter that names multipart does not make a JSON body a file upload
    assert _run([body], length=str(len(body)).encode(), ctype=b"application/json; x=multipart/")[0] == 422
    # a real multipart upload in any case is still passed through unread
    assert _run([body], length=str(len(body)).encode(), ctype=b"Multipart/Form-Data; boundary=x")[0] == 200


def test_a_content_length_that_is_not_plain_digits_never_raises():
    body = b'{"a": "b"}'
    # header bytes are read as latin-1, so 0xb2 is a superscript two: isdigit() takes it and int() does not. A run of 5,000
    # digits is past the limit int() reads from text
    for length in (b"\xb2", b"9" * 5000, b"12a", b"-5", b""):
        assert _run([body], length=length)[0] == 200, length


def test_a_chunked_body_with_no_content_length_and_a_nul_is_refused():
    status, reply, reached, _ = _run([b'{"email": "a', b'\\u0000@example.com"}'], length=None)
    assert (status, json.loads(reply)["code"], reached) == (422, "nul_character", [])


def test_a_chunked_body_with_no_content_length_past_the_limit_is_refused_once_it_passes_the_limit():
    status, reply, reached, calls = _run([], length=None, endless=True)
    assert (status, json.loads(reply)["code"], reached) == (413, "payload_too_large", [])
    assert calls == _MAX_BODY_TO_CHECK // _CHUNK + 1


def test_an_ordinary_chunked_body_with_no_content_length_reaches_the_app_whole():
    pieces = [b'{"email": ', b'"a@example.com"}']
    assert _run(pieces, length=None)[::2] == (200, [b"".join(pieces)])


def test_a_content_length_padded_with_zeros_is_still_read():
    body = b'{"a": "\\u0000"}'
    padded = str(len(body)).zfill(40).encode()
    assert _run([body], length=padded)[:3:2] == (422, [])


def test_a_client_that_leaves_mid_body_never_has_half_a_body_handed_on():
    status, _, reached, _ = _run([b'{"a":'], length=b"20", disconnect=True)
    assert (status, reached) == (None, [])
