"""
Direct tests for small services and scripts that were only reached through other tests: alert_state, csv_safe,
stuck_sensors, telemetry_buckets, two_step_secrets, webhook_secrets and the scripts create_admin and
encrypt_two_step_secrets.

Each section adds what the existing tests (named in it) leave out.
"""

import json
import logging
import math
import secrets
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from cryptography.fernet import InvalidToken
from sqlalchemy import create_engine, event, text
from sqlalchemy.exc import OperationalError

from app.config import settings
from app.models.telemetry import Telemetry
from app.models.user import User
from app.services import alert_state, csv_safe, stuck_sensors, telemetry_buckets, two_step_secrets, webhook_secrets


def _other_key():
    return "an-entirely-different-test-key-" + secrets.token_hex(16)


class _KeepOpen:
    # a script opens and closes its own session. Here that is the test's session, which must stay open
    def __init__(self, session):
        self._session = session
        self.commits = 0

    def __getattr__(self, name):
        return getattr(self._session, name)

    def commit(self):
        # counted, so a test can tell work that was saved from work that was only flushed
        self.commits += 1
        self._session.commit()

    def close(self):
        pass


# -- alert_state (test_alert_delivery_and_locking.py covers add_alert's refusals) ---------------------------

def test_set_lock_timeout_bounds_waits_for_the_transaction(db):
    alert_state.set_lock_timeout(db)
    assert db.execute(text("SHOW lock_timeout")).scalar() == alert_state.LOCK_TIMEOUT


def _second_connection(db):
    return create_engine(db.get_bind().engine.url.render_as_string(hide_password=False))


@pytest.mark.parametrize("second", ["pg_advisory_xact_lock", "pg_advisory_xact_lock_shared"])
def test_lock_device_makes_a_second_transaction_wait_for_the_same_device(db, second):
    # the lock is the point of lock_device, so it is tried from a second real connection with a short timeout. A
    # shared request waits too, which holds only while lock_device takes the lock exclusively
    device_id = uuid.uuid4()
    alert_state.lock_device(db, device_id)
    engine = _second_connection(db)
    try:
        with engine.connect() as other:
            with other.begin():
                other.execute(text("SET LOCAL lock_timeout = '200ms'"))
                with pytest.raises(OperationalError) as waited:
                    other.execute(
                        text(f"SELECT {second}(hashtextextended(:key, 0))"),
                        {"key": f"phaemos:device-state:{device_id}"},
                    )
                assert waited.value.orig.pgcode == "55P03"  # lock_not_available
    finally:
        engine.dispose()


def test_lock_device_does_not_hold_up_another_device(db):
    alert_state.lock_device(db, uuid.uuid4())
    engine = _second_connection(db)
    try:
        with engine.connect() as other:
            with other.begin():
                other.execute(text("SET LOCAL lock_timeout = '200ms'"))
                other.execute(
                    text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                    {"key": f"phaemos:device-state:{uuid.uuid4()}"},
                )
    finally:
        engine.dispose()


def test_a_refused_duplicate_keeps_the_rest_of_the_transaction(db, device):
    from app.models.alert import Alert

    def make():
        return Alert(device_id=device.id, message="a", severity="warning", resolved=False, category="monitoring",
                     sensor_key="s", kind="sensor")

    reading = Telemetry(device_id=device.id, temperature=21.0)
    db.add(reading)
    db.flush()
    assert alert_state.add_alert(db, make()) is True
    assert alert_state.add_alert(db, make()) is False
    # the savepoint took the refusal: the reading written before it is still there and the session still works
    assert db.query(Telemetry).filter(Telemetry.id == reading.id).count() == 1


def test_any_other_integrity_error_is_not_an_open_alert_violation():
    class Diag:
        constraint_name = "some_other_index"

    class Orig:
        pgcode = "23505"
        diag = Diag()

    class Exc:
        orig = Orig()

    assert alert_state.is_open_alert_violation(Exc()) is False
    Orig.pgcode = "23503"
    Diag.constraint_name = "uq_alerts_open_rule"
    assert alert_state.is_open_alert_violation(Exc()) is False
    Orig.pgcode = "23505"
    assert alert_state.is_open_alert_violation(Exc()) is True


# -- csv_safe (test_hardening_misc.py covers safe_cell) ---------------------------------------------------

def test_safe_row_quotes_only_the_dangerous_cells():
    row = ["=cmd", "plain", -4, "-x", None, "a=b", "'=already"]
    assert csv_safe.safe_row(row) == ["'=cmd", "plain", -4, "'-x", None, "a=b", "'=already"]


def test_safe_row_takes_any_iterable_and_returns_a_list():
    assert csv_safe.safe_row(v for v in ("@x", 1)) == ["'@x", 1]


@pytest.mark.xfail(
    strict=True,
    reason="csv_safe checks only the first character, so a formula behind leading white space is written unquoted "
    "(whether a spreadsheet runs it depends on the program and its import settings; fix belongs in csv_safe.py)",
)
@pytest.mark.parametrize("cell", [" =1+1", " \t=1+1", "\u00a0=1+1", "\n=1+1", " @SUM(A1)"])
def test_a_formula_behind_leading_white_space_is_quoted(cell):
    assert csv_safe.safe_cell(cell).startswith("'")


# -- stuck_sensors (test_stuck_sensors.py covers the rules through time) -------------------------------------

def _feed(values, column="temperature", interval=5.0, state=None):
    stuck = {}
    for i, value in enumerate(values):
        state, stuck = stuck_sensors.update(state, {column: value}, i * interval, interval)
    return state, stuck


def test_a_non_finite_or_boolean_value_counts_as_missing():
    state, _ = _feed([20.0])
    for bad in (math.nan, math.inf, -math.inf, True, "20.0"):
        after, stuck = stuck_sensors.update(state, {"temperature": bad}, 10.0, 5.0)
        assert after["temperature"] == state["temperature"] and stuck == {}


def test_update_never_changes_the_state_it_was_given():
    state, _ = _feed([20.0, 20.5])
    frozen = json.dumps(state, sort_keys=True)
    stuck_sensors.update(state, {"temperature": 21.0}, 100.0, 5.0)
    assert json.dumps(state, sort_keys=True) == frozen


def test_the_state_is_plain_json():
    moving = [20.0 + (i % 2) for i in range(40)]
    state, _ = _feed(moving)
    assert json.loads(json.dumps(state)) == state


def test_a_learned_flat_spell_is_capped_so_one_fault_cannot_teach_flat_is_normal():
    rule = stuck_sensors.STUCK_RULES["temperature"]
    # 40 moves, then a very long flat spell (ten periods), then a move: the spell learned is capped at three periods
    values = [20.0 + (i % 2) for i in range(40)] + [21.0] * int(10 * rule.min_s / 5) + [22.0]
    state, _ = _feed(values)
    assert state["temperature"]["l"] == stuck_sensors.LEARN_CAP_PERIODS * rule.min_s


@pytest.mark.parametrize("interval", [0.0, 0.5, -5.0])
def test_a_silent_stretch_is_credited_at_most_30_s_for_a_short_or_missing_interval(interval):
    # the credit is max(30, 3 x interval) with the interval floored at one second and a missing one read as 5 s. The
    # floor itself cannot change the answer (3 x any interval under a second is below 30), so this pins the 30 s
    state, _ = _feed([20.0, 21.0], interval=interval)
    after, _ = stuck_sensors.update(state, {"temperature": 21.0}, 1000.0, interval)
    assert after["temperature"]["f"] == 30.0


def test_a_long_interval_credits_three_intervals():
    state, _ = _feed([20.0, 21.0], interval=60.0)
    after, _ = stuck_sensors.update(state, {"temperature": 21.0}, 10_000.0, 60.0)
    assert after["temperature"]["f"] == 180.0


# -- telemetry_buckets (test_telemetry.py covers the route) ---------------------------------------------------

def test_bucket_count_adds_one_for_the_partial_bucket():
    start = datetime(2030, 1, 1, tzinfo=timezone.utc)
    assert telemetry_buckets.bucket_count(start, start + timedelta(minutes=10), 60) == 11
    # a span that is not a whole number of buckets rounds up before the one for alignment is added
    assert telemetry_buckets.bucket_count(start, start + timedelta(minutes=10, seconds=30), 60) == 12
    assert telemetry_buckets.bucket_count(start, start + timedelta(seconds=1), 60) == 2
    assert telemetry_buckets.bucket_count(start, start, 60) == 1
    # an end before the start is never a negative count
    assert telemetry_buckets.bucket_count(start, start - timedelta(hours=1), 60) == 1


def test_a_timestamp_without_a_zone_is_utc():
    naive = datetime(2030, 1, 1, 12, 0)
    assert telemetry_buckets.as_utc(naive) == datetime(2030, 1, 1, 12, 0, tzinfo=timezone.utc)
    aware = datetime(2030, 1, 1, 12, 0, tzinfo=timezone(timedelta(hours=2)))
    assert telemetry_buckets.as_utc(aware) is aware
    assert telemetry_buckets.window_span(naive, datetime(2030, 1, 1, 13, 0)) == timedelta(hours=1)


def test_the_signed_axes_keep_their_largest_absolute_value(db, device):
    at = datetime(2030, 1, 1, 12, 0, tzinfo=timezone.utc)
    for value in (3.0, -9.0, 1.0):
        db.add(Telemetry(device_id=device.id, vibration_x=value, recorded_at=at))
    db.flush()
    (bucket,) = telemetry_buckets.bucketed_telemetry(db, device.id, 60, at - timedelta(minutes=1), at + timedelta(minutes=1), None)
    assert bucket["vibration_x"] == pytest.approx(-5.0 / 3)
    assert bucket["vibration_x_peak"] == pytest.approx(9.0)
    assert bucket["reading_count"] == 3 and bucket["device_id"] == device.id


def test_the_bucketed_query_runs_under_the_statement_timeout(db, device):
    at = datetime(2030, 1, 1, tzinfo=timezone.utc)
    ran = []
    connection = db.connection()

    def record(conn, cursor, statement, parameters, context, executemany):
        ran.append(statement)

    event.listen(connection, "before_cursor_execute", record)
    try:
        telemetry_buckets.bucketed_telemetry(db, device.id, 60, at, at + timedelta(minutes=1), None)
    finally:
        event.remove(connection, "before_cursor_execute", record)
    assert db.execute(text("SHOW statement_timeout")).scalar() == f"{telemetry_buckets.STATEMENT_TIMEOUT_MS // 1000}s"
    # the limit is set before the query it guards, not after it
    setting = next(i for i, statement in enumerate(ran) if "statement_timeout" in statement)
    query = next(i for i, statement in enumerate(ran) if "GROUP BY" in statement)
    assert setting < query


def test_a_query_stopped_by_the_statement_timeout_is_a_bucket_timeout(db, device, monkeypatch):
    # the database's own cancel (SQLSTATE 57014): the bucket query is made to sleep past a short limit
    at = datetime(2030, 1, 1, tzinfo=timezone.utc)
    db.add(Telemetry(device_id=device.id, temperature=20.0, recorded_at=at))
    db.flush()
    monkeypatch.setattr(telemetry_buckets, "STATEMENT_TIMEOUT_MS", 50)
    connection = db.connection()

    def slow(conn, cursor, statement, parameters, context, executemany):
        if "GROUP BY" in statement:
            statement = statement.replace("SELECT ", "SELECT pg_sleep(1) AS slept, ", 1)
        return statement, parameters

    event.listen(connection, "before_cursor_execute", slow, retval=True)
    try:
        with pytest.raises(telemetry_buckets.BucketQueryTimeout) as stopped:
            telemetry_buckets.bucketed_telemetry(db, device.id, 60, at - timedelta(minutes=1), at + timedelta(minutes=1), None)
    finally:
        event.remove(connection, "before_cursor_execute", slow)
    assert stopped.value.__cause__.orig.pgcode == "57014"


# -- two_step_secrets and webhook_secrets (test_account_security.py covers two-step secrets through the user model) ---

def test_a_two_step_secret_round_trips_and_is_not_in_the_stored_text():
    stored = two_step_secrets.encrypt("JBSWY3DPEHPK3PXP")
    assert stored.startswith(two_step_secrets.PREFIX) and "JBSWY3DPEHPK3PXP" not in stored
    assert two_step_secrets.decrypt(stored) == "JBSWY3DPEHPK3PXP"
    # each encryption is fresh, so two rows with one secret do not look alike
    assert two_step_secrets.encrypt("JBSWY3DPEHPK3PXP") != stored


def test_a_value_without_the_prefix_is_read_as_it_is():
    assert two_step_secrets.decrypt("JBSWY3DPEHPK3PXP") == "JBSWY3DPEHPK3PXP"


def test_a_two_step_token_cannot_be_opened_with_the_webhook_key():
    # each purpose has its own key, so one leaked value cannot be read with the other purpose's key
    stored = two_step_secrets.encrypt("JBSWY3DPEHPK3PXP")
    column = webhook_secrets.EncryptedWebhookSecret()
    assert column.process_result_value(stored, None) is None


def test_the_two_step_column_does_not_encrypt_twice():
    column = two_step_secrets.EncryptedSecret()
    once = column.process_bind_param("JBSWY3DPEHPK3PXP", None)
    assert column.process_bind_param(once, None) == once
    assert column.process_bind_param(None, None) is None
    assert column.process_result_value(None, None) is None


def test_two_step_decrypt_raises_under_a_wrong_key(monkeypatch):
    stored = two_step_secrets.encrypt("JBSWY3DPEHPK3PXP")
    monkeypatch.setattr(settings, "secret_key", _other_key())
    monkeypatch.setattr(settings, "secret_key_previous", "")
    with pytest.raises(InvalidToken):
        two_step_secrets.decrypt(stored)


def test_the_two_step_column_reads_a_wrong_key_as_none_and_logs_no_secret(monkeypatch, caplog):
    # the path sign-in takes: the column, not decrypt itself
    column = two_step_secrets.EncryptedSecret()
    stored = column.process_bind_param("JBSWY3DPEHPK3PXP", None)
    monkeypatch.setattr(settings, "secret_key", _other_key())
    monkeypatch.setattr(settings, "secret_key_previous", "")
    with caplog.at_level(logging.DEBUG):
        assert column.process_result_value(stored, None) is None
    assert "could not be decrypted" in caplog.text
    assert "JBSWY3DPEHPK3PXP" not in caplog.text and stored[len(two_step_secrets.PREFIX):] not in caplog.text


def _damaged(stored: str, prefix: str) -> dict[str, str]:
    token = stored[len(prefix):]
    flipped = token[:20] + ("A" if token[20] != "A" else "B") + token[21:]
    return {
        "cut short": prefix + token[: len(token) // 2],
        "one character changed": prefix + flipped,
        "not base64": prefix + "!!not*base64!!",
        "empty token": prefix,
    }


def test_a_damaged_two_step_value_is_refused_without_its_text(caplog):
    column = two_step_secrets.EncryptedSecret()
    stored = two_step_secrets.encrypt("JBSWY3DPEHPK3PXP")
    for name, damaged in _damaged(stored, two_step_secrets.PREFIX).items():
        with pytest.raises(InvalidToken) as refused:
            two_step_secrets.decrypt(damaged)
        assert str(refused.value) == "", name
        caplog.clear()
        with caplog.at_level(logging.DEBUG):
            assert column.process_result_value(damaged, None) is None, name
        assert len(caplog.records) == 1, name
        assert damaged[len(two_step_secrets.PREFIX):] not in caplog.text or not damaged[len(two_step_secrets.PREFIX):], name


def test_a_damaged_webhook_value_is_refused_without_its_text(caplog):
    column = webhook_secrets.EncryptedWebhookSecret()
    secret = webhook_secrets.new_secret()
    stored = column.process_bind_param(secret, None)
    for name, damaged in _damaged(stored, webhook_secrets.PREFIX).items():
        caplog.clear()
        with caplog.at_level(logging.DEBUG):
            assert column.process_result_value(damaged, None) is None, name
        assert len(caplog.records) == 1, name
        assert secret not in caplog.text, name
        token = damaged[len(webhook_secrets.PREFIX):]
        assert not token or token not in caplog.text, name


def test_a_new_webhook_secret_is_long_random_and_marked():
    made = {webhook_secrets.new_secret() for _ in range(50)}
    assert len(made) == 50
    for secret in made:
        assert secret.startswith(webhook_secrets.SECRET_PREFIX) and len(secret) >= len("whsec_") + 43


def test_a_webhook_secret_round_trips_through_its_column():
    column = webhook_secrets.EncryptedWebhookSecret()
    secret = webhook_secrets.new_secret()
    stored = column.process_bind_param(secret, None)
    assert stored.startswith(webhook_secrets.PREFIX) and secret not in stored
    assert column.process_result_value(stored, None) == secret
    # already encrypted is left alone and None passes through
    assert column.process_bind_param(stored, None) == stored
    assert column.process_bind_param(None, None) is None and column.process_result_value(None, None) is None


def test_a_webhook_secret_stored_in_clear_is_read_as_it_is():
    assert webhook_secrets.EncryptedWebhookSecret().process_result_value("whsec_plain", None) == "whsec_plain"


def test_a_webhook_secret_survives_a_key_rotation_and_not_a_lost_key(monkeypatch, caplog):
    column = webhook_secrets.EncryptedWebhookSecret()
    secret = webhook_secrets.new_secret()
    stored = column.process_bind_param(secret, None)
    old = settings.secret_key
    monkeypatch.setattr(settings, "secret_key", _other_key())
    monkeypatch.setattr(settings, "secret_key_previous", old)
    assert column.process_result_value(stored, None) == secret
    monkeypatch.setattr(settings, "secret_key_previous", "")
    with caplog.at_level(logging.ERROR):
        assert column.process_result_value(stored, None) is None
    assert secret not in caplog.text and "could not be decrypted" in caplog.text


# -- the scripts (test_registration.py covers create_admin itself and a successful run) ------------------------

def test_create_admin_stops_when_the_passwords_differ(db, monkeypatch, capsys):
    from app.scripts import create_admin as script

    typed = iter(["Passw0rd!x", "Passw0rd!y"])
    monkeypatch.setattr("builtins.input", lambda _prompt="": "differ@example.com")
    monkeypatch.setattr(script.getpass, "getpass", lambda _prompt="": next(typed))
    monkeypatch.setattr(script, "SessionLocal", lambda: _KeepOpen(db))
    assert script.main() == 1
    out = capsys.readouterr()
    assert "do not match" in out.err and "Passw0rd" not in out.out + out.err
    assert db.query(User).filter(User.email == "differ@example.com").count() == 0


def test_create_admin_reports_a_refusal_without_the_password(db, monkeypatch, capsys):
    from app.scripts import create_admin as script

    monkeypatch.setattr("builtins.input", lambda _prompt="": "weak@example.com")
    monkeypatch.setattr(script.getpass, "getpass", lambda _prompt="": "Qz1!")
    monkeypatch.setattr(script, "SessionLocal", lambda: _KeepOpen(db))
    assert script.main() == 1
    out = capsys.readouterr()
    assert out.err.startswith("Not created:") and "Qz1!" not in out.out + out.err
    assert db.query(User).filter(User.email == "weak@example.com").count() == 0


def test_encrypt_two_step_secrets_reports_its_count_and_no_secret(db, monkeypatch, capsys, caplog):
    from app.scripts import encrypt_two_step_secrets as script

    user = User(name="u", email="clear@example.com", password_hash="x", role="viewer")
    db.add(user)
    db.flush()
    db.execute(text("UPDATE users SET totp_secret = 'JBSWY3DPEHPK3PXP' WHERE id = :i"), {"i": str(user.id)})
    session = _KeepOpen(db)
    monkeypatch.setattr(script, "SessionLocal", lambda: session)
    caplog.set_level(logging.DEBUG)
    assert script.main() == 0
    first = capsys.readouterr()
    assert "Encrypted or re-encrypted 1 two-step secret(s)." in first.out
    # neither the output nor any log line holds the secret in clear
    assert "JBSWY3DPEHPK3PXP" not in first.out + first.err + caplog.text
    # the change is committed, not left in a transaction the script then closes
    assert session.commits == 1
    stored = db.execute(text("SELECT totp_secret FROM users WHERE id = :i"), {"i": str(user.id)}).scalar()
    assert stored.startswith("enc:v1:")
    # a second run changes nothing
    assert script.main() == 0
    assert "re-encrypted 0 two-step" in capsys.readouterr().out


def test_encrypt_legacy_leaves_a_row_neither_key_opens(db, monkeypatch, caplog):
    # a value made under a key that is no longer current or previous cannot be read, so it is left as it is and not
    # counted. Nothing about it is logged in clear
    lost = two_step_secrets.encrypt("JBSWY3DPEHPK3PXP")
    user = User(name="u", email="lost-key@example.com", password_hash="x", role="viewer")
    db.add(user)
    db.flush()
    db.execute(text("UPDATE users SET totp_secret = :s WHERE id = :i"), {"s": lost, "i": str(user.id)})
    monkeypatch.setattr(settings, "secret_key", _other_key())
    monkeypatch.setattr(settings, "secret_key_previous", "")
    session = _KeepOpen(db)
    caplog.set_level(logging.DEBUG)
    assert two_step_secrets.encrypt_legacy(session) == 0
    assert session.commits == 0
    assert db.execute(text("SELECT totp_secret FROM users WHERE id = :i"), {"i": str(user.id)}).scalar() == lost
    assert "JBSWY3DPEHPK3PXP" not in caplog.text
