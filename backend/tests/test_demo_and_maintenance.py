"""
The demo routes (/demo/start and /demo/stop) and services/maintenance_service.is_in_maintenance.

The demo's background scheduler is replaced by a stand-in that records jobs, so no thread is started and a test runs the
job itself. The job's own session is the test's session, kept open, so what it writes is seen and rolled back.
"""

import secrets
from datetime import datetime, timedelta, timezone

import pytest

from app.models.device import Device
from app.models.maintenance import MaintenanceWindow
from app.models.telemetry import Telemetry
from app.models.user import User
from app.routes import demo
from app.routes.auth import create_access_token
from app.services import maintenance_service


def _h(user):
    return {"Authorization": f"Bearer {create_access_token({'sub': str(user.id), 'role': user.role})}"}


class _Scheduler:
    def __init__(self):
        self.running = False
        self.jobs = {}

    def start(self):
        self.running = True

    def get_job(self, job_id):
        return self.jobs.get(job_id)

    def remove_job(self, job_id):
        del self.jobs[job_id]

    def add_job(self, fn, trigger, seconds, id):
        assert id not in self.jobs, "a second demo job was added without removing the first"
        self.jobs[id] = (fn, trigger, seconds)


class _KeepOpen:
    def __init__(self, session):
        self._session = session

    def __getattr__(self, name):
        return getattr(self._session, name)

    def close(self):
        pass


@pytest.fixture
def scheduler(monkeypatch, db):
    fake = _Scheduler()
    monkeypatch.setattr(demo, "_scheduler", fake)
    monkeypatch.setattr(demo, "_SessionLocal", lambda: _KeepOpen(db))
    monkeypatch.setattr(demo, "_demo_device_id", None)
    monkeypatch.setattr(demo, "_tick", 0)
    return fake


def _user(db, role):
    user = User(name=role, email=f"demo-{role}-{secrets.token_hex(3)}@example.com", password_hash="x", role=role)
    db.add(user)
    db.flush()
    return user


# -- the demo -------------------------------------------------------------------------------------

def test_start_makes_the_demo_machine_once_and_shows_its_key_once(client, db, auth_headers, scheduler):
    first = client.post("/api/v1/demo/start", headers=auth_headers)
    assert first.status_code == 200
    body = first.json()
    assert body["status"] == "started" and body["api_key"]
    second = client.post("/api/v1/demo/start", headers=auth_headers)
    assert second.json()["device_id"] == body["device_id"]
    # the key is stored as a hash, so a later call has none to give
    assert second.json()["api_key"] is None
    assert db.query(Device).filter(Device.name == "Demo Node").count() == 1
    # one interval job every 5 seconds, replaced and not doubled on the second start
    assert scheduler.running and list(scheduler.jobs) == ["demo_ingest"]
    assert scheduler.jobs["demo_ingest"][1:] == ("interval", 5)


def test_start_never_feeds_a_machine_someone_owns(client, db, auth_headers, scheduler):
    owner = _user(db, "technician")
    owned = Device(name="Demo Node", location="x", type="esp32", api_key=secrets.token_urlsafe(32), owner_id=owner.id)
    db.add(owned)
    db.flush()
    body = client.post("/api/v1/demo/start", headers=auth_headers).json()
    assert body["device_id"] != str(owned.id) and body["api_key"]


def test_the_job_stores_a_reading_and_marks_the_machine_online(client, db, auth_headers, scheduler):
    device_id = client.post("/api/v1/demo/start", headers=auth_headers).json()["device_id"]
    job = scheduler.jobs["demo_ingest"][0]
    job()
    job()
    rows = db.query(Telemetry).filter(Telemetry.device_id == device_id).all()
    assert len(rows) == 2
    for row in rows:
        assert 20 <= row.temperature <= 30 and 40 <= row.humidity <= 60
        assert row.anomaly_score == 0.0 and row.is_anomaly is False
    device = db.get(Device, device_id)
    assert device.status == "online" and device.link_state == "online" and device.last_seen is not None


def test_stop_removes_the_job_and_the_job_then_writes_nothing(client, db, auth_headers, scheduler):
    device_id = client.post("/api/v1/demo/start", headers=auth_headers).json()["device_id"]
    job = scheduler.jobs["demo_ingest"][0]
    res = client.post("/api/v1/demo/stop", headers=auth_headers)
    assert res.status_code == 200 and res.json() == {"status": "stopped"}
    assert scheduler.jobs == {}
    job()  # a run already queued when stop was called
    assert db.query(Telemetry).filter(Telemetry.device_id == device_id).count() == 0


def test_stop_without_a_start_is_fine(client, auth_headers, scheduler):
    assert client.post("/api/v1/demo/stop", headers=auth_headers).status_code == 200


@pytest.mark.parametrize("role", ["technician", "viewer"])
def test_only_an_admin_starts_or_stops(client, db, scheduler, role):
    headers = _h(_user(db, role))
    assert client.post("/api/v1/demo/start", headers=headers).status_code == 403
    assert client.post("/api/v1/demo/stop", headers=headers).status_code == 403
    assert scheduler.jobs == {} and db.query(Device).filter(Device.name == "Demo Node").count() == 0


def test_a_generated_reading_follows_its_wave_and_spikes_only_vibration(monkeypatch):
    monkeypatch.setattr(demo.random, "uniform", lambda a, b: a)
    monkeypatch.setattr(demo.random, "random", lambda: 0.0)  # always under the 1 in 10 chance
    spiked = demo._generate_reading(0)
    monkeypatch.setattr(demo.random, "random", lambda: 0.99)
    calm = demo._generate_reading(0)
    assert spiked["temperature"] == calm["temperature"] == 25.0
    assert spiked["vibration_x"] == pytest.approx(calm["vibration_x"] + 0.5)
    assert set(spiked) == {"temperature", "humidity", "vibration_x", "vibration_y", "vibration_z", "light_level"}


# -- maintenance windows ----------------------------------------------------------------------------

@pytest.fixture
def machine(db):
    device = Device(name="Press", location="Lab", type="esp32", api_key=secrets.token_urlsafe(32))
    db.add(device)
    db.flush()
    return device


def _window(db, device_id, start, end, suppress=True):
    db.add(MaintenanceWindow(device_id=device_id, label="service", start_at=start, end_at=end, suppress_alerts=suppress))
    db.flush()


HOUR = timedelta(hours=1)


def _now():
    # read when each test runs, not at import: collection can come long before a test on a loaded machine
    return datetime.now(timezone.utc)


def test_no_window_means_not_in_maintenance(db, machine):
    assert maintenance_service.is_in_maintenance(db, machine.id) is False


def test_a_current_window_for_the_machine(db, machine):
    now = _now()
    _window(db, machine.id, now - HOUR, now + HOUR)
    assert maintenance_service.is_in_maintenance(db, machine.id) is True


def test_a_fleet_window_covers_every_machine(db, machine):
    now = _now()
    _window(db, None, now - HOUR, now + HOUR)
    assert maintenance_service.is_in_maintenance(db, machine.id) is True


@pytest.mark.parametrize("start, end", [(-2, -1), (1, 2)], ids=["past", "future"])
def test_a_window_that_is_not_now_does_not_count(db, machine, start, end):
    now = _now()
    _window(db, machine.id, now + start * HOUR, now + end * HOUR)
    assert maintenance_service.is_in_maintenance(db, machine.id) is False


def test_a_window_that_does_not_suppress_alerts_does_not_count(db, machine):
    now = _now()
    _window(db, machine.id, now - HOUR, now + HOUR, suppress=False)
    assert maintenance_service.is_in_maintenance(db, machine.id) is False


def test_another_machines_window_does_not_count(db, machine):
    other = Device(name="Other", location="Lab", type="esp32", api_key=secrets.token_urlsafe(32))
    db.add(other)
    db.flush()
    now = _now()
    _window(db, other.id, now - HOUR, now + HOUR)
    assert maintenance_service.is_in_maintenance(db, machine.id) is False
