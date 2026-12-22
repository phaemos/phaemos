"""
train.py - train the anomaly models outside the API, from a telemetry export or from simulated machines.

Usage (from backend/):

    python ml/train.py --csv telemetry_export.csv --out /path/to/model.pkl
    python ml/train.py --simulate --out /path/to/simulated-model.pkl

The training is the API's own: each machine's readings go through training_data.select_from_arrays (the in-memory form of
the selection the nightly retrain runs in SQL) and then ml_service.train_bundle. The file is written by
ml_service.save_model, so it is signed with this server's SECRET_KEY exactly as the retrain's file is. A file trained here
is read by the API and by ml/evaluate.py only when SECRET_KEY is the same.

--csv takes the CSV that GET /api/v1/telemetry/export gives: device_id, recorded_at, node_type and the sensor columns
(any missing column is a sensor the machine does not have). A reading is refused for training as the retrain refuses it,
where the export can say so: a `quality` entry with a fault, a rejected value or a dropped value and a gap in the posts
longer than the late limit. An export does not hold maintenance windows or alerts, so readings from those periods are
not refused here. Use the API's retrain (POST /api/v1/ml/retrain) when the database is at hand: it refuses those too.

--simulate trains on the simulated fleet of app/scripts/evaluate_model.py. Its machines are generated and have never
been near a real one, so a model trained this way is for trying the pipeline and must never be put in service.

The site's ambient reference (the room readings the API joins to each machine's own) is not in a telemetry export, so a
model trained from --csv is trained without it. Where the API's retrain would use the reference, this model does not.

--out is required and may not be the file the API serves (MODEL_PATH) or its fallback copy, so a run never replaces the
served model by accident. A simulated model is never written there. A model trained from --csv may be, only with
--replace-served-model. A simulated model also carries "simulated": true in its metadata.
"""

from __future__ import annotations

import argparse
import ast
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

# the backend package sits one level up, so the shared training code can be imported
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app.services import ml_service  # noqa: E402
from app.services import training_data as td  # noqa: E402

# the quality keys that mark a reading the retrain refuses as a sensor fault (training_data._LABELLED)
FAULT_KEYS = ("faults", "rejected", "dropped_health", "dropped_values")
# the interval used when a machine has a single reading and no gap to measure
DEFAULT_INTERVAL_S = 5.0


def _parse_quality(text: str):
    # the export writes the stored dict through csv.writer, which gives Python's own form (single quotes, True, None).
    # JSON is read too, for a file made another way. literal_eval reads literals only and never runs code
    text = text.lstrip("'")
    try:
        return json.loads(text)
    except (ValueError, RecursionError):
        pass
    try:
        return ast.literal_eval(text)
    except (ValueError, SyntaxError, TypeError, MemoryError, RecursionError):
        return None


def _has_fault(quality) -> bool:
    if quality is None or (isinstance(quality, float) and np.isnan(quality)) or quality == "":
        return False
    if isinstance(quality, str):
        quality = _parse_quality(quality)
    return isinstance(quality, dict) and any(quality.get(key) for key in FAULT_KEYS)


def machine_arrays(df: pd.DataFrame) -> tuple[np.ndarray, np.ndarray, np.ndarray, float]:
    """One machine's rows as (times, X, reasons, interval_s), labelled the way the retrain labels them."""
    df = df.sort_values("recorded_at")
    # seconds since the epoch worked out from the difference, not from the stored integer: pandas may keep parsed times
    # in seconds, milliseconds or microseconds (it follows the text), so dividing that integer by 1e9 is not safe
    times = (pd.to_datetime(df["recorded_at"], utc=True) - pd.Timestamp(0, tz="UTC")).dt.total_seconds().to_numpy()
    X = np.full((len(df), len(td.SENSOR_COLS)), np.nan)
    for i, col in enumerate(td.SENSOR_COLS):
        if col in df.columns:
            X[:, i] = pd.to_numeric(df[col], errors="coerce").to_numpy(dtype=float)
    gaps = np.diff(times)
    interval = float(np.median(gaps)) if len(gaps) else DEFAULT_INTERVAL_S
    interval = max(interval, 1.0)
    reasons = np.full(len(df), "", dtype=object)
    if "quality" in df.columns:
        reasons[[_has_fault(q) for q in df["quality"]]] = "sensor_fault"
    if len(times) > 1:
        late = td.LATE_GAP_INTERVALS * interval
        gap = np.diff(times, prepend=times[0] - interval, append=times[-1] + interval)
        near = (gap[:-1] > late) | (gap[1:] > late)
        reasons = np.where((reasons == "") & near, "link", reasons)
    return times, X, reasons.astype(str), interval


def machines_from_csv(csv_path: str) -> list[td.MachineData]:
    df = pd.read_csv(csv_path)
    if "recorded_at" not in df.columns:
        raise ValueError("the CSV needs a recorded_at column (the telemetry export has one)")
    if "device_id" not in df.columns:
        # a single machine's export may leave the id out
        df["device_id"] = "machine"
    machines = []
    for device_id, rows in df.groupby("device_id", sort=True):
        node_types = rows["node_type"].dropna().astype(str) if "node_type" in rows.columns else pd.Series(dtype=str)
        node_type = node_types.mode().iloc[0] if len(node_types) else None
        times, X, reasons, interval = machine_arrays(rows)
        machines.append(td.select_from_arrays(
            times, X, reasons, interval, device_id=str(device_id), name=str(device_id), node_type=node_type,
        ))
    return machines


def machines_from_simulation(days: int, fleet: str, only: list[str] | None = None) -> list[td.MachineData]:
    from app.scripts import evaluate_model as em

    specs = em.FULL_FLEET if fleet == "full" else em.FLEET
    if only:
        unknown = sorted(set(only) - {spec.name for spec in specs})
        if unknown:
            raise ValueError(f"no simulated machine named {', '.join(unknown)}")
    machines = []
    for index, spec in enumerate(specs):
        if only and spec.name not in only:
            continue
        sim = em.simulate(spec, index, days)
        machines.append(td.select_from_arrays(
            sim.times, sim.X, sim.reasons, spec.interval_s, device_id=spec.name, name=spec.name, node_type=spec.node_type,
        ))
    return machines


def train(machines: list[td.MachineData]) -> ml_service.Outcome:
    counts: dict = {}
    for m in machines:
        counts[m.node_type] = counts.get(m.node_type, 0) + 1
    return ml_service.train_bundle(machines, counts, len(machines))


def served_paths() -> set[Path]:
    """The model file the API serves and its fallback copy, wherever the setting points."""
    from app.config import settings

    paths = set()
    for served in {ml_service.MODEL_PATH, settings.model_path}:
        resolved = Path(served).resolve()
        paths.update({resolved, resolved.with_name(resolved.name + ".prev")})
    return paths


def save(bundle: dict, out: str) -> None:
    # save_model writes to MODEL_PATH, signed and atomically, so it is pointed at the requested file for this run only
    previous = ml_service.MODEL_PATH
    ml_service.MODEL_PATH = str(Path(out).resolve())
    try:
        ml_service.save_model(bundle)
    finally:
        ml_service.MODEL_PATH = previous


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Train the anomaly models from a telemetry export or simulated machines.")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--csv", help="the telemetry CSV export to train on")
    source.add_argument("--simulate", action="store_true", help="train on simulated machines (never for service)")
    parser.add_argument("--days", type=int, default=14, help="with --simulate: days of simulated readings (default 14)")
    parser.add_argument("--fleet", choices=("small", "full"), default="small", help="with --simulate: which simulated fleet")
    parser.add_argument("--machine", action="append", metavar="NAME",
                        help="with --simulate: train on this simulated machine only (repeat for more), e.g. room-01")
    parser.add_argument("--out", required=True, help="where to write the signed model file")
    parser.add_argument("--replace-served-model", action="store_true",
                        help="with --csv: allow --out to be the model file the API serves")
    args = parser.parse_args(argv)

    if Path(args.out).resolve() in served_paths():
        if args.simulate:
            parser.error("--out is the model file the API serves. A simulated model is never written there")
        if not args.replace_served_model:
            parser.error("--out is the model file the API serves. Add --replace-served-model to replace it on purpose")

    if args.csv:
        machines = machines_from_csv(args.csv)
        print(f"Loaded {sum(m.total_rows for m in machines)} readings from {len(machines)} machine(s) in {args.csv}")
    else:
        machines = machines_from_simulation(args.days, args.fleet, args.machine)
        print(f"SIMULATED DATA: {len(machines)} simulated machine(s), {args.days} days each. Not for service.")

    outcome = train(machines)
    print(outcome.summary)
    for line in outcome.learning:
        print(f"  {line}")
    if outcome.bundle is None:
        print("No model was accepted, so nothing was written.")
        return 1
    if args.simulate:
        # marked in the file itself, so a simulated model can be told apart wherever it ends up
        outcome.bundle[ml_service.META_KEY]["simulated"] = True
    save(outcome.bundle, args.out)
    label = " (trained on simulated data)" if args.simulate else ""
    print(f"Model saved to {args.out}{label}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
