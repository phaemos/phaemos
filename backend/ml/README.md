# ML Pipeline

Scripts around the anomaly model. The model in service is trained, measured and saved by the API: `POST /api/v1/ml/retrain` and the nightly retrain run `app/services/ml_service.train_bundle` and write a signed model file. See [the architecture page](../../docs/architecture.md#the-anomaly-model) for what it detects and what it does not.

| File | Purpose |
|---|---|
| train.py | Trains outside the API with the API's own code (`training_data.select_from_arrays`, then `ml_service.train_bundle` and `ml_service.save_model`) from a telemetry CSV export or from simulated machines. The file it writes is signed with this server's `SECRET_KEY` |
| preprocess.py | Feature engineering: rolling stats and a time-of-day feature |
| evaluate.py | Scores readings labelled in an `is_anomaly` column with a saved model and writes precision, recall, a distribution plot and a JSON report. A `device_id` column lets each machine's own model score its readings, as the API does. A reading no model can score is counted in `n_unscored` and is never flagged. It reads only a model file this server signed |

Run them from `backend/`:

```sh
python ml/train.py --csv telemetry_export.csv --out /tmp/model.pkl
python ml/train.py --simulate --machine room-01 --days 6 --out /tmp/simulated-model.pkl
```

`--out` is required and may not be the file the API serves (`MODEL_PATH`) or its `.prev` fallback, so a run never replaces the served model by accident. A model trained from a CSV may replace it only with `--replace-served-model`. A simulated model never may.

A CSV from `GET /api/v1/telemetry/export` has no maintenance windows or alerts in it, so readings from those periods are not left out as the API's retrain leaves them out. It has no site ambient reference either (the room readings the API joins to each machine's own), so a model trained from a CSV is trained without that reference. Prefer the API's retrain when the database is at hand.

`--simulate` trains on the simulated machines of `app/scripts/evaluate_model.py`. They are generated and have never been near a real machine, so a model trained this way is for trying the pipeline and is never put in service. Its output says so and the file's metadata carries `"simulated": true`.

`evaluate.py` scores each reading on its own, with `track=False`: a machine's own detector starts from a fresh state for each reading and has no sequence of earlier readings behind it. Its figures can therefore differ from live scoring in the API, which carries the detector's state from one reading to the next.

The evaluation on simulated machines is `make ml-eval` (`app/scripts/evaluate_model.py`). The tests of these scripts (`tests/test_ml_scripts.py`) also run on simulated and synthetic data only.
