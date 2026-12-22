"""
The firmware upload from the attacker's side: a body far over the cap, a file just over it, a name that is not a .bin image
or carries a path or hidden characters and a version that is not dotted numbers.
"""

import asyncio
import json

import pytest
from sqlalchemy import text

from app.config import settings
from app.main import app
from app.routes import firmware as firmware_route

UPLOAD = "/api/v1/firmware/upload"


@pytest.fixture(autouse=True)
def firmware_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "firmware_storage_path", str(tmp_path))
    return tmp_path


def _upload(client, headers, name="fw.bin", body=b"firmware-bytes", version="1.2.3"):
    return client.post(
        f"{UPLOAD}?version={version}",
        files={"file": (name, body, "application/octet-stream")},
        data={"password": "Admin1234!"},
        headers=headers,
    )


# -- size -------------------------------------------------------------------------------------------------------------------

def test_a_file_just_over_two_megabytes_is_a_413_and_nothing_is_stored(client, auth_headers, firmware_dir):
    res = _upload(client, auth_headers, body=b"\x00" * (2 * 1024 * 1024 + 1))
    assert res.status_code == 413, res.text
    assert res.json()["code"] == "firmware_too_large"
    assert list(firmware_dir.iterdir()) == []


def test_a_file_of_exactly_two_megabytes_is_accepted(client, auth_headers):
    res = _upload(client, auth_headers, body=b"\x01" * (2 * 1024 * 1024))
    assert res.status_code == 201, res.text
    assert res.json()["size"] == 2 * 1024 * 1024


def test_a_chunked_body_far_over_the_cap_is_refused_without_reading_it_all():
    # driven at the ASGI level, so the body comes in pieces with no Content-Length. No credential is needed to be refused:
    # the body is judged before anything else is read from it
    chunk = 256 * 1024
    pending = [b"x" * chunk] * 40
    # a well-formed start of a file part, so the form parser takes the bytes after it as the file and only the count stops it
    pending[0] = (
        b'--xyz\r\nContent-Disposition: form-data; name="file"; filename="fw.bin"\r\n'
        b"Content-Type: application/octet-stream\r\n\r\n" + pending[0]
    )
    total = len(pending)
    asked = {"n": 0}
    sent = []

    async def receive():
        asked["n"] += 1
        if pending:
            body = pending.pop(0)
            return {"type": "http.request", "body": body, "more_body": bool(pending)}
        await asyncio.sleep(3600)

    async def send(message):
        sent.append(message)

    path = UPLOAD
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST", "scheme": "http",
        "path": path, "raw_path": path.encode(), "query_string": b"version=1.0.0", "root_path": "",
        "headers": [(b"content-type", b"multipart/form-data; boundary=xyz")],
        "client": ("127.0.0.1", 50000), "server": ("testserver", 80),
    }
    asyncio.run(asyncio.wait_for(app(scope, receive, send), timeout=30))
    start = next(m for m in sent if m["type"] == "http.response.start")
    body = json.loads(b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body"))
    assert start["status"] == 413 and body["code"] == "firmware_too_large"
    assert asked["n"] == firmware_route._MAX_UPLOAD_BODY_BYTES // chunk + 1 < total


# -- the file name ----------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("name", [
    "fw.exe", "fw.bin.exe", "fw", ".bin", "fw.bin/", "fw.BIN.sh",
    # a right-to-left override shows "fw.exe" as "fwexe.nib". Once the hidden character is gone the real ending is judged
    "fw\u202enib.exe",
    # cut to 100 characters this would end .bin, but the name sent does not
    "A" * 96 + ".bin.not-a-firmware-image",
])
def test_a_name_that_does_not_end_bin_is_refused(client, auth_headers, firmware_dir, name):
    res = _upload(client, auth_headers, name=name)
    assert res.status_code == 422, res.text
    assert res.json()["code"] == "firmware_file_invalid"
    assert list(firmware_dir.iterdir()) == []


@pytest.mark.parametrize("sent,stored", [
    ("../../etc/fw.bin", "fw.bin"),
    ("C:\\builds\\hub\\fw.bin", "fw.bin"),
    ("  fw.bin", "fw.bin"),
    ("hub\u200b-2.5.bin", "hub-2.5.bin"),
])
def test_the_stored_name_has_no_path_and_no_hidden_characters(client, auth_headers, sent, stored):
    res = _upload(client, auth_headers, name=sent)
    assert res.status_code == 201, res.text
    assert res.json()["filename"] == stored


def test_the_audit_row_names_the_cleaned_file(client, auth_headers, db):
    res = _upload(client, auth_headers, name="../../etc/a size=1 fw.bin")
    assert res.status_code == 201, res.text
    detail = db.execute(text("SELECT detail FROM audit_log WHERE action = 'firmware_uploaded'")).scalar_one()
    # the path is gone and the name is quoted, so its own "size=1" cannot pass for the real size field
    assert detail.startswith('filename="a size=1 fw.bin" size=14 ')
    assert "etc" not in detail and ".." not in detail


def test_a_long_name_is_cut_to_a_hundred_characters_and_keeps_its_ending(client, auth_headers):
    res = _upload(client, auth_headers, name="a" * 300 + ".bin")
    assert res.status_code == 201, res.text
    name = res.json()["filename"]
    assert len(name) == 100 and name.endswith(".bin")


@pytest.mark.parametrize("raw,clean", [
    # control characters cannot be sent through the test client's multipart encoder unchanged, so they are checked here
    ("fw\x07\x1b[31m.bin", "fw[31m.bin"), ("fw\r\nINFO forged.bin", "fwINFO forged.bin"), ("a\x00b.bin", "ab.bin"),
    # line and paragraph separators split a line for any reader that splits on them
    ("fw\u2028INFO x\u2029.bin", "fwINFO x.bin"),
    (None, ""), ("", ""), ("..", ""), ("a/..", ""), ("dir/", ""), ("x" * 50 + ".bin", "x" * 50 + ".bin"),
    ("y" * 120, "y" * 100), ("z" * 120 + ".averyverylongending", ("z" * 120 + ".averyverylongending")[:100]),
])
def test_clean_filename(raw, clean):
    assert firmware_route.clean_filename(raw) == clean


# -- the version ------------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("version", ["1.2.3.4.5", "v1.0", "1..0", "1.0-beta", "123456", "1.0.", " 1.0", "../1"])
def test_a_version_that_is_not_dotted_numbers_is_refused(client, auth_headers, firmware_dir, version):
    res = client.post(
        UPLOAD, params={"version": version},
        files={"file": ("fw.bin", b"bytes", "application/octet-stream")}, data={"password": "Admin1234!"}, headers=auth_headers,
    )
    assert res.status_code == 422, res.text
    assert res.json()["code"] == "validation_failed"
    assert list(firmware_dir.iterdir()) == []
