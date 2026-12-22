"""
The contract between the hub's body builder and the ingest schema.

A field the hub sends that TelemetryIngest does not declare is dropped without a word, which is how board_check, reset_loop,
plain_http and setup_excluded were lost. The contract test reads the field names straight from the firmware source, so a new
field on either side fails here first. The source is outside backend/, so that test skips in the backend-only container and
runs from a full checkout (or with firmware/ mounted at /firmware).
"""

import re
from pathlib import Path

import pytest

from app.models.device_health import DeviceHealth
from app.schemas.telemetry import HEALTH_FIELDS, NON_MEASUREMENT_FIELDS, TelemetryIngest
from app.services import ingest_limit
from app.services.sensor_map import SENSOR_FIELDS

BODY_SOURCE = Path(__file__).resolve().parents[2] / "firmware" / "esp32" / "comms" / "telemetry_body.cpp"


@pytest.fixture(autouse=True)
def _fresh_limits():
    ingest_limit.reset()
    yield
    ingest_limit.reset()


def _source() -> str:
    if not BODY_SOURCE.exists():
        pytest.skip("firmware/esp32/comms/telemetry_body.cpp is not in this checkout (the backend container mounts backend/ only)")
    return BODY_SOURCE.read_text()


def hub_top_level_fields(source: str) -> set[str]:
    """Every top-level key the body builder writes: doc["name"] and doc.createNestedArray or createNestedObject("name")."""
    names = set(re.findall(r'\bdoc\["([A-Za-z0-9_]+)"\]', source))
    names |= set(re.findall(r'\bdoc\.createNested(?:Array|Object)\("([A-Za-z0-9_]+)"\)', source))
    return names


def test_the_parser_finds_the_fields_it_must():
    # guards the parser itself: a change in how the firmware writes a key must not make the contract test pass on nothing
    found = hub_top_level_fields(_source())
    assert {"seq", "temperature", "diag", "board_mismatch", "board_check", "reset_loop", "setup_excluded", "not_fitted"} <= found
    assert len(found) > 40


def test_every_field_the_hub_sends_is_declared_by_the_schema():
    missing = sorted(hub_top_level_fields(_source()) - set(TelemetryIngest.model_fields))
    assert not missing, f"the hub sends fields TelemetryIngest drops without a word: {', '.join(missing)}"


def test_the_sensor_names_in_setup_excluded_are_sensor_keys():
    source = _source()
    block = re.search(r"names\[\]\s*=\s*\{([^}]*)\}", source)
    assert block, "the setup_excluded name table was not found"
    names = re.findall(r'"([a-z0-9_]+)"', block.group(1))
    assert names and all(name in SENSOR_FIELDS for name in names)


# -- the four fields are accepted, cleaned and never reach the readings -----------------------------------------------------

def test_the_hub_flags_are_health_fields_and_not_readings():
    for name in ("board_check", "reset_loop", "plain_http", "setup_excluded"):
        assert name in HEALTH_FIELDS and name not in NON_MEASUREMENT_FIELDS
    reading = TelemetryIngest.model_validate({
        "temperature": 20.0, "board_check": "mismatch", "reset_loop": True, "plain_http": True, "setup_excluded": ["bme280"],
    }).reading()
    assert reading["temperature"] == 20.0
    assert not {"board_check", "reset_loop", "plain_http", "setup_excluded"} & set(reading)


@pytest.mark.parametrize("body,dropped", [
    ({"board_check": "ok"}, "board_check"),
    ({"board_check": ["mismatch"]}, "board_check"),
    ({"board_check": "x" * 300}, "board_check"),
    ({"reset_loop": "yes"}, "reset_loop"),
    ({"reset_loop": 1}, "reset_loop"),
    ({"plain_http": "true"}, "plain_http"),
    ({"setup_excluded": "bme280"}, "setup_excluded"),
    ({"setup_excluded": ["bme280", "not_a_sensor"]}, "setup_excluded"),
])
def test_a_malformed_flag_is_dropped_and_named_and_the_reading_kept(body, dropped):
    payload = TelemetryIngest.model_validate({"temperature": 20.0, **body})
    assert dropped in payload.dropped_health
    assert payload.temperature == 20.0


def test_setup_excluded_keeps_its_good_names_once_each():
    payload = TelemetryIngest.model_validate({"setup_excluded": ["bme280", "BME280", "as5600", "nonsense"]})
    assert payload.setup_excluded == ["bme280", "as5600"]


# -- and kept on the health row like diag and board_mismatch ----------------------------------------------------------------

def _post(client, device, body):
    res = client.post("/api/v1/telemetry", json=body, headers={"X-API-Key": device.api_key})
    assert res.status_code == 201, res.text
    return res


def _health(db, device) -> DeviceHealth:
    db.expire_all()
    return db.get(DeviceHealth, device.id)


def test_the_hub_flags_are_stored_on_the_health_row(client, db, device):
    _post(client, device, {
        "temperature": 20.0, "boot": 1, "seq": 1, "board_check": "unknown", "reset_loop": True, "plain_http": True,
        "setup_excluded": ["bme280", "ds18b20"], "diag": {"post_ok": 3}, "board_mismatch": True,
    })
    row = _health(db, device)
    assert (row.board_check, row.hub_reset_loop, row.plain_http) == ("unknown", True, True)
    assert row.setup_excluded == ["bme280", "ds18b20"]
    # beside the two kept the same way
    assert row.diag == {"post_ok": 3} and row.board_mismatch is True


def test_a_flag_the_hub_stops_sending_is_cleared_setup_excluded_included(client, db, device):
    # the hub sends setup_excluded on every post while a set-up is left out and stops at the power-up that ends it
    # (firmware/esp32/esp32.ino, telemetry_body.cpp), so its absence means nothing is left out any more
    _post(client, device, {"temperature": 20.0, "boot": 1, "seq": 1, "board_check": "mismatch", "reset_loop": True,
                           "plain_http": True, "setup_excluded": ["mpu6050"]})
    _post(client, device, {"temperature": 20.0, "boot": 2, "seq": 1})
    row = _health(db, device)
    assert (row.board_check, row.hub_reset_loop, row.plain_http) == (None, False, False)
    assert row.setup_excluded == []


def test_a_post_whose_health_fields_were_all_malformed_leaves_the_flags_alone(client, db, device):
    # a machine that has never sent boot and seq, so a post without a usable seq is still taken
    _post(client, device, {"temperature": 20.0, "board_check": "mismatch", "reset_loop": True, "plain_http": True,
                           "setup_excluded": ["mpu6050"]})
    _post(client, device, {"temperature": 20.5, "seq": "not-a-number"})
    row = _health(db, device)
    assert (row.board_check, row.hub_reset_loop, row.plain_http) == ("mismatch", True, True)
    assert row.setup_excluded == ["mpu6050"]


@pytest.mark.parametrize("bad", [["nonsense"], "bme280"])
def test_a_setup_excluded_with_nothing_good_in_it_leaves_the_last_list(client, db, device, bad):
    _post(client, device, {"temperature": 20.0, "boot": 1, "seq": 1, "setup_excluded": ["mpu6050"]})
    _post(client, device, {"temperature": 20.0, "boot": 1, "seq": 2, "setup_excluded": bad})
    assert _health(db, device).setup_excluded == ["mpu6050"]


def test_a_malformed_flag_leaves_the_last_value(client, db, device):
    _post(client, device, {"temperature": 20.0, "boot": 1, "seq": 1, "board_check": "mismatch", "reset_loop": True})
    _post(client, device, {"temperature": 20.0, "boot": 1, "seq": 2, "board_check": 5, "reset_loop": "on"})
    row = _health(db, device)
    assert (row.board_check, row.hub_reset_loop) == ("mismatch", True)


def test_a_post_with_no_health_field_leaves_the_flags_alone(client, db, device):
    # a machine that has never sent boot and seq may post without them, so its second post carries no health field at all
    _post(client, device, {"temperature": 20.0, "plain_http": True})
    _post(client, device, {"temperature": 21.0})
    assert _health(db, device).plain_http is True


def test_a_batch_keeps_the_flags_too(client, db, device):
    res = client.post("/api/v1/telemetry/batch", headers={"X-API-Key": device.api_key}, json={"readings": [
        {"temperature": 20.0, "boot": 2, "seq": 1, "board_check": "unknown"},
        {"temperature": 20.5, "boot": 2, "seq": 2, "board_check": "mismatch", "setup_excluded": ["vl53l0x"]},
    ]})
    assert res.status_code == 200 and res.json()["stored"] == 2
    row = _health(db, device)
    assert row.board_check == "mismatch" and row.setup_excluded == ["vl53l0x"]


def test_the_hub_flags_come_back_through_the_device_read_and_the_list(client, db, device, auth_headers):
    # the response model reads the row by attribute name, so a field that does not match the column comes back as its default
    _post(client, device, {
        "temperature": 20.0, "boot": 1, "seq": 1, "board_check": "mismatch", "reset_loop": True, "plain_http": True,
        "setup_excluded": ["bme280"],
    })
    one = client.get(f"/api/v1/devices/{device.id}", headers=auth_headers)
    assert one.status_code == 200, one.text
    listed = client.get("/api/v1/devices", headers=auth_headers)
    assert listed.status_code == 200, listed.text
    mine = next(d for d in listed.json() if d["id"] == str(device.id))
    for health in (one.json()["health"], mine["health"]):
        assert (health["board_check"], health["hub_reset_loop"], health["plain_http"], health["setup_excluded"]) == (
            "mismatch", True, True, ["bme280"],
        )
