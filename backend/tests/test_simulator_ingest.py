"""
The client's simulator (client/python/phaemos_client/simulator.py) fed through the real ingest routes.

For every node type healthy and for every fault the simulator makes (bearing, leak, overheat and gas), its readings are
posted with a real device key, one at a time and as a batch. Each is checked as stored. The simulator keeps every value
inside the range the API accepts (test_no_simulated_value_leaves_the_range_the_api_accepts). The stored check still
expects null and a name in quality.dropped_values for any value outside it, as the route does for any node. The model
is stood in (stub_score), so this is about the route and not the scoring.

The backend test container mounts only backend/, so the simulator package is not importable there. The readings then
come from SIM_COPY below, a copy of the simulator's field set and generator. test_the_copy_matches_the_simulator fails
the moment the two differ and runs wherever the whole repository is checked out (CI runs it). Simulated readings only:
nothing here comes from a real machine.
"""

import importlib
import math
import random
import sys
from pathlib import Path

import pytest

from app.models.telemetry import Telemetry
from app.schemas.telemetry import _VALUE_RANGES

REPO = Path(__file__).resolve().parents[2]
CLIENT = REPO / "client" / "python"


def _real_simulator():
    if not (CLIENT / "phaemos_client" / "simulator.py").is_file():
        return None
    if str(CLIENT) not in sys.path:
        sys.path.insert(0, str(CLIENT))
    return importlib.import_module("phaemos_client.simulator"), importlib.import_module("phaemos_client.nodes")


# -- the copy: client/python/phaemos_client/nodes.py and readings() from simulator.py -------------------------------

HEALTHY = {
    "temperature": (24.0, 0.6),
    "humidity": (48.0, 2.0),
    "pressure": (1013.0, 1.5),
    "vibration_x": (0.05, 0.02),
    "vibration_y": (0.05, 0.02),
    "vibration_z": (1.0, 0.02),
    "gyro_x": (0.0, 0.5),
    "gyro_y": (0.0, 0.5),
    "gyro_z": (0.0, 0.5),
    "bus_voltage": (5.0, 0.05),
    "current_ma": (420.0, 15.0),
    "power_mw": (2100.0, 80.0),
    "ir_temperature": (31.0, 0.8),
    "distance_mm": (120.0, 2.0),
    "gas_level": (180.0, 15.0),
    "shaft_angle": (180.0, 100.0),
    "shaft_rpm": (1450.0, 10.0),
    "sound_level": (52.0, 3.0),
    "light_level": (620.0, 40.0),
    "contact_temp": (29.0, 0.5),
    "moisture_level": (40.0, 10.0),
    "fft_peak_hz": (24.2, 0.3),
    "vib_magnitude": (0.08, 0.02),
}
NODES = {
    "esp32": (
        "temperature", "humidity", "pressure", "vibration_x", "vibration_y", "vibration_z", "gyro_x", "gyro_y", "gyro_z",
        "bus_voltage", "current_ma", "power_mw", "ir_temperature", "distance_mm", "gas_level", "shaft_angle", "shaft_rpm",
        "sound_level", "light_level", "contact_temp", "moisture_level", "fft_peak_hz", "vib_magnitude",
    ),
    "stm32": ("vibration_x", "vibration_y", "vibration_z", "gyro_x", "gyro_y", "gyro_z", "fft_peak_hz", "vib_magnitude"),
    "nano": ("temperature", "humidity", "pressure", "light_level", "moisture_level"),
    "pico_w": ("temperature", "humidity", "pressure", "light_level"),
}
FAULTS = {
    "bearing": {"vibration_x": 12.0, "vibration_y": 12.0, "vib_magnitude": 10.0, "fft_peak_hz": 3.5, "sound_level": 1.4,
                "contact_temp": 1.3},
    "overheat": {"temperature": 1.6, "ir_temperature": 2.2, "contact_temp": 2.4, "current_ma": 1.5, "power_mw": 1.5},
    "leak": {"moisture_level": 2.4, "humidity": 1.5},
    "gas": {"gas_level": 5.0},
}
CIRCULAR = {"shaft_angle": 360.0}
NON_NEGATIVE = frozenset({
    "humidity", "bus_voltage", "distance_mm", "gas_level", "sound_level", "light_level", "moisture_level", "fft_peak_hz",
    "vib_magnitude",
})


def bounded(field, value):
    value = round(value, 3)
    if field in CIRCULAR:
        value = round(value % CIRCULAR[field], 3)
    elif field in NON_NEGATIVE and value <= 0.0:
        value = 0.0
    return value


def copy_readings(node_type, device_id, count, fault=None, seed=None):
    rng = random.Random(seed)
    for i in range(count):
        severity = i / max(count - 1, 1) if fault else 0.0
        reading = {"device_id": device_id, "node_type": node_type}
        for field in NODES[node_type]:
            mean, sd = HEALTHY[field]
            factor = 1.0 + (FAULTS.get(fault or "", {}).get(field, 1.0) - 1.0) * severity
            reading[field] = bounded(field, rng.gauss(mean * factor, sd))
        if "gas_level" in reading:
            reading["gas_alert"] = reading["gas_level"] > 600
        if "moisture_level" in reading:
            reading["water_detected"] = reading["moisture_level"] > 85
        yield reading


SIM_COPY = copy_readings


def readings(node_type, device_id, count, fault=None, seed=None):
    """The simulator's own readings where it can be imported, the copy otherwise."""
    real = _real_simulator()
    source = real[0].readings if real else SIM_COPY
    return list(source(node_type, device_id, count, fault, seed))


# -- drift ------------------------------------------------------------------------------------------

def test_the_copy_matches_the_simulator():
    real = _real_simulator()
    if real is None:
        pytest.skip("client/python is not in this environment (the backend-only test container): CI runs this check")
    simulator, nodes = real
    assert {name: node.fields for name, node in nodes.NODES.items()} == NODES
    assert {name: node.node_type for name, node in nodes.NODES.items()} == {name: name for name in NODES}
    assert nodes.HEALTHY == HEALTHY
    assert nodes.FAULTS == FAULTS
    assert nodes.CIRCULAR == CIRCULAR
    assert nodes.NON_NEGATIVE == NON_NEGATIVE
    # a short seeded sample never reaches a wrap or a floor, so bounded is compared on values that do. repr also tells
    # -0.0 from 0.0
    for field in HEALTHY:
        for value in (-370.5, -10.0, -0.5, -0.0004, 0.0, 0.0812345, 359.9994, 359.9996, 360.0, 370.5, 720.25):
            assert repr(nodes.bounded(field, value)) == repr(bounded(field, value)), (field, value)
    # and the generator itself: the same seed gives the same readings for every node and fault
    for node_type in NODES:
        for fault in (None, *FAULTS):
            if fault and not set(FAULTS[fault]) & set(NODES[node_type]):
                continue
            ours = list(copy_readings(node_type, "d", 12, fault, seed=7))
            theirs = list(simulator.readings(node_type, "d", 12, fault, seed=7))
            assert ours == theirs, (node_type, fault)


def test_every_simulated_field_is_one_the_api_stores():
    columns = set(Telemetry.__table__.columns.keys())
    for fields in NODES.values():
        assert set(fields) <= columns
    assert {"gas_alert", "water_detected", "node_type"} <= columns


# -- through the routes ---------------------------------------------------------------------------------

COUNT = 12
# the only field a simulated reading may lose to the API's range check today (the simulator's shaft angle spread, see the
# last test). Written out here rather than worked out from _VALUE_RANGES, so a range change that started dropping
# healthy simulated values of another field fails these tests instead of moving the expectation with it
DROPPABLE = {"shaft_angle"}
# every (node, fault) pair where the fault touches a field the node has
NODE_FAULTS = sorted((node, fault) for node in NODES for fault in FAULTS if set(FAULTS[fault]) & set(NODES[node]))


def _post_one(client, device, reading):
    body = {**reading, "device_id": str(device.id)}
    res = client.post("/api/v1/telemetry", json=body, headers={"X-API-Key": device.api_key})
    assert res.status_code == 201, res.text
    return res.json()


def _post_batch(client, device, items):
    body = {"readings": [{**r, "device_id": str(device.id)} for r in items]}
    res = client.post("/api/v1/telemetry/batch", json=body, headers={"X-API-Key": device.api_key})
    assert res.status_code == 200, res.text
    return res.json()


def _expected(reading):
    """What the API should store for one simulated reading: each value as sent or None for a droppable field outside its range."""
    out = {}
    for field, value in reading.items():
        if field == "device_id":
            continue
        low, high = _VALUE_RANGES.get(field, (-math.inf, math.inf)) if field in DROPPABLE else (-math.inf, math.inf)
        out[field] = None if isinstance(value, float) and not low <= value <= high else value
    return out


def _key(values: dict) -> tuple:
    return tuple(sorted((k, round(v, 3) if isinstance(v, float) else v) for k, v in values.items()))


def _check_stored(db, device, sent):
    """Every reading sent is stored once, as _expected says. Rows are matched as a multiset: a batch stores in one instant."""
    rows = db.query(Telemetry).filter(Telemetry.device_id == device.id).all()
    assert len(rows) == len(sent)
    fields = [f for f in sent[0] if f != "device_id"]
    stored = sorted(_key({f: getattr(r, f) for f in fields}) for r in rows)
    expected = sorted(_key(_expected(r)) for r in sent)
    assert stored == expected
    # a value left out for its range is named in quality, as for any node
    for row in rows:
        nulls = {f for f in fields if getattr(row, f) is None}
        assert nulls <= DROPPABLE
        assert nulls <= set(((row.quality or {}).get("dropped_values")) or [])


@pytest.mark.parametrize("node_type", sorted(NODES))
def test_healthy_readings_of_every_node_are_stored_one_at_a_time(client, db, device, stub_score, node_type):
    stub_score(0.1)
    sent = readings(node_type, "sim-node", COUNT, seed=11)
    for reading in sent:
        body = _post_one(client, device, reading)
        assert body["anomaly_score"] == 0.1
    _check_stored(db, device, sent)


@pytest.mark.parametrize("node_type", sorted(NODES))
def test_healthy_readings_of_every_node_are_stored_as_a_batch(client, db, device, stub_score, node_type):
    stub_score(0.1)
    sent = readings(node_type, "sim-node", COUNT, seed=13)
    answer = _post_batch(client, device, sent)
    assert [item["status"] for item in answer["results"]] == [201] * COUNT
    _check_stored(db, device, sent)


@pytest.mark.parametrize(("node_type", "fault"), NODE_FAULTS)
def test_every_fault_is_stored_one_at_a_time(client, db, device, stub_score, node_type, fault):
    stub_score(0.1)
    sent = readings(node_type, "sim-node", COUNT, fault=fault, seed=21)
    for reading in sent:
        _post_one(client, device, reading)
    _check_stored(db, device, sent)
    # the fault reached full strength by the last reading, so the last one sits well away from the first
    field, factor = max(((f, x) for f, x in FAULTS[fault].items() if f in NODES[node_type]), key=lambda item: item[1])
    assert abs(sent[-1][field]) > abs(sent[0][field]) * (1 + (factor - 1) / 2)


def test_every_fault_reaches_at_least_one_node():
    assert {fault for _, fault in NODE_FAULTS} == set(FAULTS)


@pytest.mark.parametrize(("node_type", "fault"), NODE_FAULTS)
def test_every_fault_is_stored_as_a_batch(client, db, device, stub_score, node_type, fault):
    stub_score(0.1)
    sent = readings(node_type, "sim-node", COUNT, fault=fault, seed=31)
    answer = _post_batch(client, device, sent)
    assert [item["status"] for item in answer["results"]] == [201] * COUNT
    _check_stored(db, device, sent)


def test_the_flags_the_simulator_derives_are_stored(client, db, device, stub_score):
    stub_score(0.1)
    sent = readings("esp32", "sim-node", COUNT, fault="gas", seed=41)
    _post_batch(client, device, sent)
    rows = db.query(Telemetry).filter(Telemetry.device_id == device.id).all()
    assert sorted(r.gas_alert for r in rows) == sorted(r["gas_alert"] for r in sent)
    # the gas fault at full strength is five times the healthy level, well over the 600 alarm level
    assert any(r.gas_alert for r in rows)


def test_a_wrong_device_key_stores_nothing(client, db, device):
    reading = readings("pico_w", "sim-node", 1, seed=1)[0]
    res = client.post("/api/v1/telemetry", json={**reading, "device_id": str(device.id)}, headers={"X-API-Key": "not-the-key"})
    assert res.status_code in (401, 403)
    assert db.query(Telemetry).filter(Telemetry.device_id == device.id).count() == 0


@pytest.mark.parametrize("fault", [None, *sorted(FAULTS)])
def test_no_simulated_value_leaves_the_range_the_api_accepts(fault):
    # the ranges come from the schema itself, so a narrower range there or a wider draw in the simulator fails here. The
    # healthy shaft angle is drawn from N(180, 100), so about 7 in 100 draws pass an end before they wrap round
    for node_type, fields in NODES.items():
        if fault and not set(FAULTS[fault]) & set(fields):
            continue
        for seed in (5, 6):
            for reading in readings(node_type, "sim-node", 400, fault, seed):
                for field in fields:
                    low, high = _VALUE_RANGES[field]
                    assert low <= reading[field] <= high, (node_type, fault, seed, field, reading[field])
