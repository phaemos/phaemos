"""
The scripts in backend/ml on simulated and synthetic data: preprocess.py, evaluate.py and train.py end to end.

NOTHING HERE HAS SEEN A REAL MACHINE. The training data is the simulated fleet of app/scripts/evaluate_model.py and the
CSV files are written by these tests. A test passing shows the scripts run and agree with the API's own training and
scoring code. It says nothing about how a model behaves on a real plant.

They train a model, which takes a while, so they run in the anomaly model job (backend-ml-test) and not in backend-test.
No database is used.
"""

import csv
import importlib.util
import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from app.config import settings
from app.services import csv_safe, ml_service
from app.services import training_data as td

ML_DIR = Path(__file__).resolve().parent.parent / "ml"
# one simulated room node posting every 30 seconds: the smallest simulated machine that has enough clean hours for a
# model (24 hours of test readings need 5 days or more), so the end-to-end training stays short
SIM_MACHINE = "room-01"
SIM_DAYS = 6


def _load(name):
    spec = importlib.util.spec_from_file_location(f"phaemos_ml_{name}", ML_DIR / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def train_script():
    return _load("train")


@pytest.fixture(scope="module")
def evaluate_script():
    return _load("evaluate")


@pytest.fixture(scope="module")
def preprocess_script():
    return _load("preprocess")


@pytest.fixture(scope="module")
def simulated_model(train_script, tmp_path_factory):
    """A signed model file trained by train.py on one simulated machine, shared by the tests that need one."""
    out = tmp_path_factory.mktemp("simulated-model") / "model.pkl"
    code = train_script.main(["--simulate", "--machine", SIM_MACHINE, "--days", str(SIM_DAYS), "--out", str(out)])
    return code, out


# -- preprocess.py on synthetic readings ------------------------------------------------------------

def _synthetic_frame(n=30):
    start = pd.Timestamp("2030-01-01T06:00:00Z")
    rows = []
    for i in range(n):
        rows.append({
            "recorded_at": (start + pd.Timedelta(seconds=30 * i)).isoformat(),
            "temperature": 20.0 + i,
            "humidity": 50.0,
            "vibration_x": float(i % 2),
        })
    # out of order on purpose: build_features sorts by time first
    return pd.DataFrame(rows[::-1])


def test_preprocess_sorts_synthetic_readings_by_time_and_adds_the_time_of_day(preprocess_script):
    out = preprocess_script.build_features(_synthetic_frame())
    assert list(out["temperature"]) == [20.0 + i for i in range(30)]
    assert out["time_of_day"].iloc[0] == pytest.approx(6 / 24)
    assert out["time_of_day"].iloc[1] == pytest.approx((6 * 3600 + 30) / 86400)
    assert out["time_of_day"].between(0, 1).all()


def test_preprocess_rolls_over_the_last_ten_synthetic_readings(preprocess_script):
    out = preprocess_script.build_features(_synthetic_frame())
    # the first value has only itself, the eleventh averages readings 2 to 11
    assert out["roll_mean_temperature"].iloc[0] == 20.0
    assert out["roll_mean_temperature"].iloc[10] == pytest.approx(np.mean([20.0 + i for i in range(1, 11)]))
    assert out["roll_std_temperature"].iloc[0] == 0.0  # a single reading has no spread, filled with 0
    assert out["roll_std_humidity"].iloc[15] == 0.0
    assert out["roll_mean_vibration_x"].iloc[20] == pytest.approx(0.5)


def test_preprocess_leaves_absent_synthetic_columns_alone_and_never_changes_its_input(preprocess_script):
    frame = _synthetic_frame()
    before = frame.copy()
    out = preprocess_script.build_features(frame)
    pd.testing.assert_frame_equal(frame, before)
    assert "roll_mean_light_level" not in out.columns and "roll_mean_humidity" in out.columns


def test_preprocess_of_a_synthetic_frame_without_a_time_column_adds_no_time_of_day(preprocess_script):
    frame = _synthetic_frame().drop(columns=["recorded_at"])
    out = preprocess_script.build_features(frame)
    assert "time_of_day" not in out.columns and "roll_mean_temperature" in out.columns


def test_preprocess_on_a_synthetic_csv_export(preprocess_script, tmp_path):
    # the same synthetic readings written out and read back, as a telemetry export reaches the script
    path = tmp_path / "synthetic_export.csv"
    _synthetic_frame().to_csv(path, index=False)
    out = preprocess_script.build_features(pd.read_csv(path))
    assert out["recorded_at"].is_monotonic_increasing
    assert list(out["temperature"]) == [20.0 + i for i in range(30)]
    # the last row averages the last ten readings
    assert out["roll_mean_temperature"].iloc[-1] == pytest.approx(np.mean([20.0 + i for i in range(20, 30)]))
    assert out["time_of_day"].between(0, 1).all()


# -- evaluate.py's measures on synthetic scores -----------------------------------------------------------

def test_precision_and_recall_of_synthetic_scores_at_the_boundary(evaluate_script):
    boundary = evaluate_script.ANOMALY_SCORE_THRESHOLD
    scores = np.array([boundary, boundary - 0.01, 0.99, 0.0, boundary + 0.01])
    labels = [1, 1, 0, 0, 1]
    metrics = evaluate_script.evaluate_precision_recall(scores, labels)
    # flagged: indexes 0, 2 and 4. Of those 0 and 4 are labelled, so precision is 2/3. Recall is 2 of the 3 labelled
    assert metrics["precision"] == pytest.approx(2 / 3)
    assert metrics["recall"] == pytest.approx(2 / 3)
    assert metrics["f1"] == pytest.approx(2 / 3)
    assert metrics["support"] == 3


def test_an_unscored_synthetic_score_is_not_flagged(evaluate_script):
    metrics = evaluate_script.evaluate_precision_recall(np.array([np.nan, 0.99, np.nan]), [1, 1, 0])
    assert metrics["precision"] == 1.0 and metrics["recall"] == 0.5


def test_synthetic_scores_with_no_flag_and_no_label_are_zero_not_an_error(evaluate_script):
    metrics = evaluate_script.evaluate_precision_recall(np.zeros(4), [0, 0, 0, 0])
    assert metrics == {"precision": 0.0, "recall": 0.0, "f1": 0.0, "support": 0}


def test_the_threshold_for_synthetic_scores_is_the_apis_boundary(evaluate_script):
    assert evaluate_script.ANOMALY_SCORE_THRESHOLD == ml_service.ANOMALY_THRESHOLD


def test_the_distribution_plot_of_synthetic_scores_is_written(evaluate_script, tmp_path):
    target = tmp_path / "nested" / "plot.png"
    evaluate_script.plot_anomaly_distribution([0.1, 0.2, 0.9], str(target))
    assert target.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"


def test_an_unsigned_synthetic_file_is_refused_and_the_api_path_is_kept(evaluate_script, tmp_path):
    planted = tmp_path / "model.pkl"
    planted.write_bytes(b"not a signed model")
    before = ml_service.MODEL_PATH
    with pytest.raises(ValueError):
        evaluate_script.load_model(str(planted))
    assert ml_service.MODEL_PATH == before


def test_a_synthetic_csv_without_labels_is_refused(evaluate_script, simulated_model, tmp_path):
    code, model_file = simulated_model
    assert code == 0
    data = tmp_path / "unlabelled.csv"
    pd.DataFrame([{"node_type": "pico_w", "temperature": 21.0}]).to_csv(data, index=False)
    with pytest.raises(ValueError, match="is_anomaly"):
        evaluate_script.generate_report(str(model_file), str(data), str(tmp_path / "report"))


# -- train.py end to end on simulated machines ------------------------------------------------------------

def test_train_on_simulated_data_writes_a_signed_model_the_api_reads(simulated_model, evaluate_script):
    code, model_file = simulated_model
    assert code == 0 and model_file.exists()
    assert model_file.read_bytes().startswith(ml_service.FILE_MAGIC)
    bundle = evaluate_script.load_model(str(model_file))
    assert isinstance(bundle, dict) and ml_service.META_KEY in bundle
    assert bundle[ml_service.META_KEY]["format"] == ml_service.SCHEMA_VERSION
    # the simulated machine's own model, which is the one that scores its readings
    assert f"machine:{SIM_MACHINE}" in bundle
    # and the file says it was trained on simulated data
    assert bundle[ml_service.META_KEY]["simulated"] is True


def test_train_says_its_data_is_simulated(train_script, simulated_model, capsys, tmp_path):
    # the module fixture's output is gone by now, so a run that refuses at once shows the label
    code = train_script.main(["--simulate", "--machine", SIM_MACHINE, "--days", "1", "--out", str(tmp_path / "m.pkl")])
    out = capsys.readouterr().out
    assert "SIMULATED DATA" in out and "Not for service" in out
    # one simulated day is too few clean hours, so nothing is accepted and nothing is written
    assert code == 1 and not (tmp_path / "m.pkl").exists()


def test_evaluate_reports_on_simulated_labelled_readings(evaluate_script, simulated_model, tmp_path, monkeypatch):
    from app.scripts import evaluate_model as em

    code, model_file = simulated_model
    assert code == 0
    spec = next(s for s in em.FLEET if s.name == SIM_MACHINE)
    sim = em.simulate(spec, em.FLEET.index(spec), 1, seed=em.SEED + 7)
    # every column the model may use, the site's ambient reference included, as the API's own scorer sees it
    rows = pd.DataFrame(sim.X[:200], columns=td.MODEL_COLS)
    rows.insert(0, "node_type", spec.node_type)
    # the machine's id, so its own model scores the readings as the API would
    rows.insert(0, "device_id", SIM_MACHINE)
    # a labelled spike on the temperature, so there are anomalies to find in the simulated readings
    rows.loc[150:, "temperature"] = rows["temperature"].iloc[150:] + 40.0
    rows["is_anomaly"] = [0] * 150 + [1] * 50
    data = tmp_path / "simulated_labelled.csv"
    rows.to_csv(data, index=False)
    calls = []
    real_score = ml_service.score_reading

    def spy(row, device_id=None, at=None, track=True):
        calls.append((device_id, track))
        return real_score(row, device_id=device_id, at=at, track=track)

    monkeypatch.setattr(ml_service, "score_reading", spy)
    report = evaluate_script.generate_report(str(model_file), str(data), str(tmp_path / "out"))
    # every reading is scored as its own machine's. The machine's running state is left alone
    assert calls == [(SIM_MACHINE, False)] * 200
    on_disk = json.loads((tmp_path / "out" / "report.json").read_text())
    assert on_disk["n_samples"] == 200 and on_disk["n_anomalies"] == 50
    assert on_disk["threshold"] == ml_service.ANOMALY_THRESHOLD
    # the trained model scores most of the simulated readings (a reading missing a column it needs is left unscored)
    assert on_disk["n_unscored"] < on_disk["n_samples"] / 2
    for key in ("precision", "recall", "f1"):
        assert 0.0 <= on_disk[key] <= 1.0
    assert report["n_samples"] == on_disk["n_samples"]
    assert (tmp_path / "out" / "anomaly_distribution.png").exists()


def test_train_from_a_simulated_csv_export_uses_the_apis_selection(train_script, tmp_path):
    from app.scripts import evaluate_model as em

    spec = next(s for s in em.FLEET if s.name == SIM_MACHINE)
    sim = em.simulate(spec, em.FLEET.index(spec), 2)
    frame = pd.DataFrame(sim.X[:, : len(td.SENSOR_COLS)], columns=td.SENSOR_COLS)
    frame.insert(0, "recorded_at", pd.to_datetime(sim.times, unit="s", utc=True).astype(str))
    frame.insert(0, "node_type", spec.node_type)
    frame.insert(0, "device_id", "csv-machine")
    # a reading whose quality names a fault is refused for training, as the retrain refuses it
    frame["quality"] = ""
    frame.loc[5, "quality"] = json.dumps({"faults": {"temp": "stuck"}})
    path = tmp_path / "export.csv"
    frame.to_csv(path, index=False)
    (machine,) = train_script.machines_from_csv(str(path))
    assert machine.device_id == "csv-machine" and machine.node_type == spec.node_type
    assert machine.refused.get("sensor_fault") == 1
    assert machine.total_rows == len(frame)
    # the simulated posting times carry a little jitter, so the measured interval is close to and not exactly the nominal one
    assert machine.interval_s == pytest.approx(spec.interval_s, rel=0.01)


def test_simulated_train_needs_an_out_path_and_one_source(train_script, tmp_path):
    with pytest.raises(SystemExit):
        train_script.main(["--simulate"])
    with pytest.raises(SystemExit):
        train_script.main(["--out", str(tmp_path / "m.pkl")])


def test_an_unknown_simulated_machine_is_refused(train_script, tmp_path):
    with pytest.raises(ValueError, match="no simulated machine"):
        train_script.main(["--simulate", "--machine", "nope", "--out", str(tmp_path / "m.pkl")])


def test_a_simulated_reading_no_model_can_score_is_nan_and_not_flagged(evaluate_script, simulated_model):
    from app.scripts import evaluate_model as em

    code, model_file = simulated_model
    assert code == 0
    model = evaluate_script.load_model(str(model_file))
    spec = next(s for s in em.FLEET if s.name == SIM_MACHINE)
    sim = em.simulate(spec, em.FLEET.index(spec), 1, seed=em.SEED + 7)
    scoreable = {k: (None if np.isnan(v) else float(v)) for k, v in zip(td.MODEL_COLS, sim.X[0])}
    scoreable["node_type"] = spec.node_type
    # a reading with no sensor values: no model can score it, so score_reading answers None
    empty = {"node_type": spec.node_type}
    scores = evaluate_script.score_rows(model, [empty, scoreable], [SIM_MACHINE, SIM_MACHINE])
    assert np.isnan(scores[0]) and not np.isnan(scores[1])
    # labelled an anomaly and unscored: it is not flagged, so recall is zero and nothing crashes
    metrics = evaluate_script.evaluate_precision_recall(scores[:1], [1])
    assert metrics["recall"] == 0.0


def _export_csv(path, rows):
    """A synthetic telemetry export written as GET /telemetry/export writes it: csv.writer over csv_safe.safe_row."""
    columns = ["id", "device_id", "recorded_at", "node_type", "temperature", "quality"]
    with open(path, "w", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(columns)
        for row in rows:
            writer.writerow(csv_safe.safe_row([row.get(c) for c in columns]))


def _synthetic_export_rows(n=12, interval=30, quality=None, gap_after=None, gap_s=0):
    start = pd.Timestamp("2030-01-01T06:00:00Z")
    rows, t = [], start
    for i in range(n):
        rows.append({"id": i, "device_id": "synthetic-machine", "recorded_at": t.isoformat(), "node_type": "pico_w",
                     "temperature": 20.0 + (i % 3), "quality": (quality or {}).get(i)})
        t += pd.Timedelta(seconds=interval + (gap_s if gap_after == i else 0))
    return rows


@pytest.mark.parametrize(
    "fault",
    [{"faults": {"temp": "stuck"}}, {"dropped_values": ["shaft_angle"]}, {"rejected": True, "received_at": "x"}],
    ids=["faults", "dropped", "rejected"],
)
def test_train_reads_a_fault_in_a_synthetic_export_as_the_export_writes_it(train_script, tmp_path, fault):
    # the stored quality is a dict and csv.writer writes it in Python's own form, single quotes and all
    path = tmp_path / "synthetic_export.csv"
    _export_csv(path, _synthetic_export_rows(quality={5: fault, 7: {"backlog": True, "scored_by": "general"}}))
    assert "{'" in path.read_text()
    _, _, reasons, _ = train_script.machine_arrays(pd.read_csv(path))
    assert [i for i, r in enumerate(reasons) if r == "sensor_fault"] == [5]


@pytest.mark.parametrize("text", ["{'faults': {'temp': 'stuck'}", "[" * 100_000, "__import__('os').getcwd()", "not quality"])
def test_a_malformed_synthetic_quality_cell_is_not_a_fault_and_runs_nothing(train_script, text):
    assert train_script._has_fault(text) is False


def test_a_gap_in_synthetic_posts_marks_the_readings_beside_it_as_link(train_script, tmp_path):
    gap = int(td.LATE_GAP_INTERVALS * 30 * 3)
    path = tmp_path / "synthetic_export.csv"
    _export_csv(path, _synthetic_export_rows(gap_after=5, gap_s=gap))
    _, _, reasons, interval = train_script.machine_arrays(pd.read_csv(path))
    assert interval == pytest.approx(30.0)
    # the readings either side of the gap and no others
    assert [i for i, r in enumerate(reasons) if r == "link"] == [5, 6]
    assert set(reasons) == {"", "link"}


@pytest.fixture
def served_model(monkeypatch, tmp_path):
    served = tmp_path / "served" / "model.pkl"
    monkeypatch.setattr(ml_service, "MODEL_PATH", str(served))
    return served


@pytest.mark.parametrize("suffix", ["", ".prev"])
def test_a_simulated_model_is_never_written_over_the_served_file(train_script, served_model, suffix, capsys):
    out = str(served_model) + suffix
    with pytest.raises(SystemExit) as stopped:
        train_script.main(["--simulate", "--machine", SIM_MACHINE, "--days", "1", "--out", out])
    assert stopped.value.code == 2
    assert "serves" in capsys.readouterr().err
    assert not served_model.parent.exists()


@pytest.mark.parametrize("suffix", ["", ".prev"])
def test_a_simulated_model_is_refused_the_served_file_even_with_the_replace_flag(train_script, served_model, suffix, capsys):
    # the flag only lets a CSV-trained model through. The simulated refusal has its own message, so this cannot pass on
    # the generic one
    out = str(served_model) + suffix
    with pytest.raises(SystemExit) as stopped:
        train_script.main(["--simulate", "--machine", SIM_MACHINE, "--days", "1", "--out", out, "--replace-served-model"])
    assert stopped.value.code == 2
    assert "A simulated model is never written there" in capsys.readouterr().err
    assert not served_model.parent.exists()


def test_a_relative_out_path_that_names_the_served_file_is_refused_for_a_simulated_model(train_script, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(ml_service, "MODEL_PATH", str(tmp_path / "ml" / "model.pkl"))
    with pytest.raises(SystemExit):
        train_script.main(["--simulate", "--out", "ml/model.pkl"])
    # the setting is checked too, not only the module's copy of it
    monkeypatch.setattr(settings, "model_path", str(tmp_path / "other" / "model.pkl"))
    with pytest.raises(SystemExit):
        train_script.main(["--simulate", "--out", "other/model.pkl"])


def test_a_model_from_a_synthetic_csv_path_replaces_the_served_file_only_when_asked(train_script, served_model, tmp_path):
    missing = str(tmp_path / "no_such_export.csv")
    with pytest.raises(SystemExit):
        train_script.main(["--csv", missing, "--out", str(served_model)])
    # with the flag the path check passes and the run goes on to read the CSV, which is not there
    with pytest.raises(FileNotFoundError):
        train_script.main(["--csv", missing, "--out", str(served_model), "--replace-served-model"])
