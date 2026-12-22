"""
The ticket routes end to end: create, list with each filter and the total, read, partial update, assignment and the
assignee list, the audit rows and a repeat create with an Idempotency-Key.

Who may read and write which ticket (the machine access rule) is in test_access_control.py and is not repeated here.
"""

import secrets
import uuid

import pytest
from sqlalchemy import text

from app.models.alert import Alert
from app.models.device import Device
from app.models.ticket import Ticket
from app.models.user import User
from app.routes.auth import create_access_token

V1 = "/api/v1/tickets"


def _user(db, role, name=None, is_service=False):
    name = name or f"{role}-{secrets.token_hex(3)}"
    user = User(name=name, email=f"{name}@example.com", password_hash="x", role=role, is_service=is_service)
    db.add(user)
    db.flush()
    return user


def _h(user):
    return {"Authorization": f"Bearer {create_access_token({'sub': str(user.id), 'role': user.role})}"}


@pytest.fixture
def admin(db):
    return _user(db, "admin", "Ada")


@pytest.fixture
def machine(db):
    device = Device(name="Pump", location="Lab", type="esp32", api_key=secrets.token_urlsafe(32))
    db.add(device)
    db.flush()
    return device


def _alert(db, device):
    alert = Alert(device_id=device.id, message="hot", severity="critical", resolved=False)
    db.add(alert)
    db.flush()
    return alert


def _audit(db, action, resource_id):
    return db.execute(
        text("SELECT detail FROM audit_log WHERE action = :a AND resource_id = :r"), {"a": action, "r": str(resource_id)}
    ).scalars().all()


# -- create ---------------------------------------------------------------------------------------

def test_create_stores_every_field_and_the_creator(client, db, admin, machine):
    res = client.post(V1, json={"device_id": str(machine.id), "title": "Bearing noise", "description": "grinding",
                                "priority": "high"}, headers=_h(admin))
    assert res.status_code == 201
    body = res.json()
    assert body["title"] == "Bearing noise" and body["description"] == "grinding" and body["priority"] == "high"
    assert body["status"] == "open"
    assert body["device_id"] == str(machine.id)
    assert body["created_by"] == str(admin.id) and body["created_by_name"] == "Ada"
    assert isinstance(body["ticket_number"], int)
    assert _audit(db, "ticket_created", body["id"]) == ["title='Bearing noise' priority=high"]


def test_a_ticket_from_an_alert_alone_takes_the_alerts_machine(client, admin, db, machine):
    alert = _alert(db, machine)
    res = client.post(V1, json={"alert_id": str(alert.id), "title": "From alert"}, headers=_h(admin))
    assert res.status_code == 201
    assert res.json()["device_id"] == str(machine.id) and res.json()["alert_id"] == str(alert.id)


def test_an_alert_on_another_machine_is_404(client, db, admin, machine):
    other = Device(name="Fan", location="Lab", type="esp32", api_key=secrets.token_urlsafe(32))
    db.add(other)
    db.flush()
    alert = _alert(db, other)
    res = client.post(V1, json={"device_id": str(machine.id), "alert_id": str(alert.id), "title": "x"}, headers=_h(admin))
    assert res.status_code == 404 and res.json()["code"] == "alert_not_found"


@pytest.mark.parametrize("field, value", [("device_id", "device"), ("alert_id", "alert")])
def test_an_unknown_machine_or_alert_is_404(client, admin, field, value):
    res = client.post(V1, json={field: str(uuid.uuid4()), "title": "x"}, headers=_h(admin))
    assert res.status_code == 404 and res.json()["code"] == f"{value}_not_found"


def test_a_viewer_cannot_create(client, db):
    viewer = _user(db, "viewer")
    assert client.post(V1, json={"title": "x"}, headers=_h(viewer)).status_code == 403
    assert db.query(Ticket).count() == 0


@pytest.mark.parametrize("body", [
    {"title": "x" * 201},
    {"title": "x", "description": "d" * 5001},
    {"title": "x", "priority": "urgent"},
    {},
])
def test_create_refuses_bad_fields(client, admin, body):
    assert client.post(V1, json=body, headers=_h(admin)).status_code == 422


def test_a_repeat_create_with_the_same_key_makes_one_ticket(client, db, admin):
    headers = {**_h(admin), "Idempotency-Key": "ticket-create-0001"}
    first = client.post(V1, json={"title": "Once"}, headers=headers)
    second = client.post(V1, json={"title": "Once"}, headers=headers)
    assert first.status_code == second.status_code == 201
    assert first.json()["id"] == second.json()["id"]
    assert db.query(Ticket).filter(Ticket.title == "Once").count() == 1


def test_an_idempotency_key_is_kept_per_account(client, db, admin):
    # the stored answer is returned before the machine is looked at, so a key shared across accounts would hand one
    # account's ticket to another that may not read its machine
    owner = _user(db, "technician", "Owen")
    other = _user(db, "technician", "Sam")
    owned = Device(name="Owned", location="Lab", type="esp32", api_key=secrets.token_urlsafe(32), owner_id=owner.id)
    db.add(owned)
    db.flush()
    body = {"title": "Private", "device_id": str(owned.id)}
    key = {"Idempotency-Key": "ticket-shared-key-0001"}
    first = client.post(V1, json=body, headers={**_h(admin), **key})
    assert first.status_code == 201
    again = client.post(V1, json=body, headers={**_h(other), **key})
    assert again.status_code == 404
    assert first.json()["id"] not in again.text
    assert db.query(Ticket).filter(Ticket.title == "Private").count() == 1


# -- list -----------------------------------------------------------------------------------------

def _make(client, admin, **fields):
    return client.post(V1, json={"title": "t", **fields}, headers=_h(admin)).json()


def test_list_filters_and_totals(client, db, admin, machine):
    alert = _alert(db, machine)
    a = _make(client, admin, title="a", priority="low", device_id=str(machine.id))
    b = _make(client, admin, title="b", priority="high")
    c = _make(client, admin, title="c", priority="high", alert_id=str(alert.id))
    client.patch(f"{V1}/{b['id']}", json={"status": "closed"}, headers=_h(admin))

    def ids(query):
        res = client.get(f"{V1}?{query}", headers=_h(admin))
        assert res.status_code == 200
        assert res.headers["X-Total-Count"] == str(len(res.json()))
        return {t["id"] for t in res.json()}

    assert ids("") == {a["id"], b["id"], c["id"]}
    assert ids("priority=high") == {b["id"], c["id"]}
    assert ids("status=closed") == {b["id"]}
    assert ids("status=open") == {a["id"], c["id"]}
    # the route copies the alert's machine onto c, so c is found through its own machine here
    assert ids(f"device_id={machine.id}") == {a["id"], c["id"]}
    assert ids(f"alert_id={alert.id}") == {c["id"]}
    assert ids(f"ticket_number={a['ticket_number']}") == {a["id"]}


def test_the_machine_filter_finds_a_ticket_tied_to_the_machine_only_through_its_alert(client, db, admin, machine):
    # a ticket whose machine was never copied from its alert (a row from before the route copied it or one whose
    # machine column was cleared) is still the machine's ticket through the alert
    alert = _alert(db, machine)
    linked = Ticket(title="through the alert", alert_id=alert.id, device_id=None, created_by=admin.id, priority="low")
    db.add(linked)
    db.flush()
    other = Device(name="Fan", location="Lab", type="esp32", api_key=secrets.token_urlsafe(32))
    db.add(other)
    db.flush()
    elsewhere = Ticket(title="another machine", alert_id=_alert(db, other).id, created_by=admin.id, priority="low")
    db.add(elsewhere)
    db.flush()
    res = client.get(f"{V1}?device_id={machine.id}", headers=_h(admin))
    assert res.status_code == 200
    assert {t["id"] for t in res.json()} == {str(linked.id)}
    assert res.headers["X-Total-Count"] == "1"


def test_an_unknown_filter_value_is_422_not_an_empty_list(client, admin):
    assert client.get(f"{V1}?status=pending", headers=_h(admin)).status_code == 422
    assert client.get(f"{V1}?priority=urgent", headers=_h(admin)).status_code == 422


def test_the_list_is_newest_first_and_pages_without_gaps_or_repeats(client, db, admin):
    for i in range(3):
        _make(client, admin, title=f"t{i}")
    first = client.get(f"{V1}?limit=2", headers=_h(admin))
    second = client.get(f"{V1}?limit=2&offset=2", headers=_h(admin))
    assert first.headers["X-Total-Count"] == second.headers["X-Total-Count"] == "3"
    paged = [t["id"] for t in first.json()] + [t["id"] for t in second.json()]
    # tickets made in one transaction share a creation time, so the id breaks the tie as the route says
    expected = [str(t.id) for t in db.query(Ticket).order_by(Ticket.created_at.desc(), Ticket.id.desc())]
    assert paged == expected


def test_a_machine_filter_for_an_unknown_machine_is_404(client, admin):
    assert client.get(f"{V1}?device_id={uuid.uuid4()}", headers=_h(admin)).status_code == 404


# -- read and update ------------------------------------------------------------------------------

def test_an_unknown_ticket_is_404(client, admin):
    missing = uuid.uuid4()
    assert client.get(f"{V1}/{missing}", headers=_h(admin)).json()["code"] == "ticket_not_found"
    assert client.patch(f"{V1}/{missing}", json={"title": "x"}, headers=_h(admin)).status_code == 404


def test_a_partial_update_keeps_what_was_left_out_and_audits_the_change(client, db, admin):
    made = _make(client, admin, title="Leak", description="small drip", priority="medium")
    res = client.patch(f"{V1}/{made['id']}", json={"status": "in_progress"}, headers=_h(admin))
    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "in_progress"
    assert (body["title"], body["description"], body["priority"]) == ("Leak", "small drip", "medium")
    assert _audit(db, "ticket_updated", made["id"]) == ["fields=['status'] status=open->in_progress"]


def test_description_clears_with_null_and_title_and_status_do_not(client, admin):
    made = _make(client, admin, description="d")
    cleared = client.patch(f"{V1}/{made['id']}", json={"description": None}, headers=_h(admin))
    assert cleared.status_code == 200 and cleared.json()["description"] is None
    assert client.patch(f"{V1}/{made['id']}", json={"title": None}, headers=_h(admin)).status_code == 422
    assert client.patch(f"{V1}/{made['id']}", json={"status": None}, headers=_h(admin)).status_code == 422


def test_an_empty_update_writes_no_audit_row(client, db, admin):
    made = _make(client, admin)
    assert client.patch(f"{V1}/{made['id']}", json={}, headers=_h(admin)).status_code == 200
    assert _audit(db, "ticket_updated", made["id"]) == []


def test_assigning_a_technician_names_them_and_clearing_works(client, db, admin, machine):
    # the machine is unowned, so any technician may open the ticket and may be given it
    tech = _user(db, "technician", "Tess")
    made = _make(client, admin, device_id=str(machine.id))
    res = client.patch(f"{V1}/{made['id']}", json={"assigned_to": str(tech.id)}, headers=_h(admin))
    assert res.status_code == 200
    assert res.json()["assigned_to"] == str(tech.id) and res.json()["assigned_to_name"] == "Tess"
    cleared = client.patch(f"{V1}/{made['id']}", json={"assigned_to": None}, headers=_h(admin))
    assert cleared.json()["assigned_to"] is None and cleared.json()["assigned_to_name"] is None


def test_assigning_a_viewer_is_refused_and_unknown_or_service_accounts_are_404(client, db, admin):
    made = _make(client, admin)
    viewer = _user(db, "viewer")
    robot = _user(db, "technician", is_service=True)
    assert client.patch(f"{V1}/{made['id']}", json={"assigned_to": str(viewer.id)}, headers=_h(admin)).json()["code"] == "assignee_refused"
    for who in (uuid.uuid4(), robot.id):
        res = client.patch(f"{V1}/{made['id']}", json={"assigned_to": str(who)}, headers=_h(admin))
        assert res.status_code == 404 and res.json()["code"] == "assignee_not_found"
    db.expire_all()
    assert db.get(Ticket, made["id"]).assigned_to is None


def test_a_technician_who_cannot_read_the_machine_cannot_be_given_its_ticket(client, db, admin):
    # the machine belongs to one technician. Another technician cannot open its tickets, so cannot be given one
    owner = _user(db, "technician", "Owen")
    stranger = _user(db, "technician", "Sam")
    owned = Device(name="Owned", location="Lab", type="esp32", api_key=secrets.token_urlsafe(32), owner_id=owner.id)
    db.add(owned)
    db.flush()
    made = _make(client, admin, device_id=str(owned.id))
    refused = client.patch(f"{V1}/{made['id']}", json={"assigned_to": str(stranger.id)}, headers=_h(admin))
    assert refused.status_code == 422 and refused.json()["code"] == "assignee_refused"
    db.expire_all()
    assert db.get(Ticket, made["id"]).assigned_to is None
    # the owner can read it, so the owner may be given it
    given = client.patch(f"{V1}/{made['id']}", json={"assigned_to": str(owner.id)}, headers=_h(admin))
    assert given.status_code == 200 and given.json()["assigned_to"] == str(owner.id)


def test_a_viewer_cannot_update(client, db, admin):
    made = _make(client, admin)
    viewer = _user(db, "viewer")
    assert client.patch(f"{V1}/{made['id']}", json={"status": "closed"}, headers=_h(viewer)).status_code == 403


# -- the assignee list ----------------------------------------------------------------------------

def test_the_assignee_list_is_people_who_can_work_tickets_by_name_only(client, db, admin):
    _user(db, "technician", "Tess")
    _user(db, "viewer", "Vic")
    _user(db, "technician", "Bot", is_service=True)
    res = client.get(f"{V1}/assignees", headers=_h(admin))
    assert res.status_code == 200
    names = [p["name"] for p in res.json()]
    assert "Tess" in names and "Ada" in names
    assert "Vic" not in names and "Bot" not in names
    assert names == sorted(names)
    assert all(set(p) == {"id", "name"} for p in res.json())


def test_a_viewer_cannot_list_assignees(client, db):
    assert client.get(f"{V1}/assignees", headers=_h(_user(db, "viewer"))).status_code == 403
