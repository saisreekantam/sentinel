"""Track the run in MLflow and apply the quality gate.

    MLFLOW_TRACKING_URI=http://localhost:5050 python -m ml.src.promote

1. Log params, metrics, the dataset version and the model as an MLflow run.
2. Gate: re-score the current champion (registry alias "champion") on *this*
   test set, so both models are judged on the same data, and require
     candidate F1 >= champion F1 + gate.min_improvement, and
     candidate F1 >= gate.min_f1.
3. Pass: register the model, move the "champion" alias to it, and write
   ml/models/metadata.json (baked into the detector image).
   Fail: tag the run gate=failed and exit 1, so Jenkins stops before building
   an image.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import joblib
import mlflow
import pandas as pd
import yaml
from mlflow.tracking import MlflowClient

from ml.src.labels import window_metrics
from ml.src.train import system_view
from sentinel.detector.features import FEATURES, WINDOW_S
from sentinel.detector.mlflow_model import DetectorModel

ROOT = Path(__file__).resolve().parents[1]
REPO = ROOT.parent
MODEL_NAME = os.environ.get("SENTINEL_MODEL_NAME", "sentinel-detector")
ALIAS = "champion"


def flatten(d: dict, prefix: str = "") -> dict:
    out = {}
    for k, v in d.items():
        key = f"{prefix}{k}"
        if isinstance(v, dict):
            out.update(flatten(v, key + "."))
        else:
            out[key] = v if not isinstance(v, list) else ",".join(map(str, v))
    return out


def test_f1(det, test: pd.DataFrame) -> float:
    view = system_view(det, test)
    alarm = det.alarms(view.score.to_numpy(), det.threshold, det.persistence)
    return window_metrics(alarm, view.label.to_numpy(), WINDOW_S)["f1"]


def git_sha() -> str:
    if os.environ.get("GIT_SHA"):
        return os.environ["GIT_SHA"]
    r = subprocess.run(["git", "rev-parse", "--short=12", "HEAD"], cwd=REPO, capture_output=True, text=True)
    return r.stdout.strip() or "uncommitted"


def data_version() -> str:
    dvc_file = ROOT / "data/raw.dvc"
    if dvc_file.exists():
        return yaml.safe_load(dvc_file.read_text())["outs"][0]["md5"]
    return "untracked"


def main() -> int:
    params = yaml.safe_load((ROOT / "params.yaml").read_text())
    gate = params.get("gate", {"min_f1": 0.5, "min_improvement": 0.0})
    metrics = {**json.loads((ROOT / "metrics/train.json").read_text()),
               **json.loads((ROOT / "metrics/eval.json").read_text())}
    model_path = ROOT / "models/detector.joblib"
    candidate = joblib.load(model_path)
    test = pd.read_csv(ROOT / "data/processed/features.csv.gz").query("phase == 'test'")

    mlflow.set_experiment(MODEL_NAME)
    client = MlflowClient()
    with mlflow.start_run() as run:
        mlflow.log_params(flatten(params))
        mlflow.log_metrics({k: float(v) for k, v in metrics.items()
                            if isinstance(v, (int, float)) and v is not None})
        mlflow.set_tags({"git_sha": git_sha(), "data_version": data_version(),
                         "model_type": params["train"]["model"]})
        mlflow.log_artifacts(str(ROOT / "metrics"), "metrics")
        mlflow.pyfunc.log_model("model", python_model=DetectorModel(),
                                artifacts={"detector": str(model_path)},
                                code_paths=[str(REPO / "sentinel")])

        # --- gate -----------------------------------------------------------
        cand_f1 = test_f1(candidate, test)
        try:
            champ = client.get_model_version_by_alias(MODEL_NAME, ALIAS)
        except mlflow.exceptions.MlflowException:
            champ = None
        if champ:
            with tempfile.TemporaryDirectory() as d:
                path = mlflow.artifacts.download_artifacts(
                    f"runs:/{champ.run_id}/model/artifacts/detector.joblib", dst_path=d)
                champ_f1 = test_f1(joblib.load(path), test)
            reason_vs = f"champion v{champ.version} scores F1 {champ_f1:.3f} on the same test set"
        else:
            champ_f1, reason_vs = 0.0, "no champion yet"

        failures = []
        if cand_f1 < champ_f1 + gate["min_improvement"]:
            failures.append(f"F1 {cand_f1:.3f} < champion {champ_f1:.3f} + {gate['min_improvement']}")
        if cand_f1 < gate["min_f1"]:
            failures.append(f"F1 {cand_f1:.3f} < minimum {gate['min_f1']}")
        mlflow.log_metrics({"gate_candidate_f1": cand_f1, "gate_champion_f1": champ_f1})

        if failures:
            mlflow.set_tag("gate", "failed")
            print(f"QUALITY GATE FAILED ({reason_vs}): " + "; ".join(failures))
            return 1

        mlflow.set_tag("gate", "passed")
        mv = mlflow.register_model(f"runs:/{run.info.run_id}/model", MODEL_NAME)
        client.set_registered_model_alias(MODEL_NAME, ALIAS, mv.version)
        meta = {"model_name": MODEL_NAME, "model_version": mv.version, "run_id": run.info.run_id,
                "git_sha": git_sha(), "data_version": data_version(),
                "promoted_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "features": FEATURES, "threshold": candidate.threshold,
                "persistence": candidate.persistence, "metrics": metrics}
        (ROOT / "models/metadata.json").write_text(json.dumps(meta, indent=2))
        print(f"QUALITY GATE PASSED: F1 {cand_f1:.3f} ({reason_vs}). "
              f"Registered {MODEL_NAME} v{mv.version} as '{ALIAS}'.")
        return 0


if __name__ == "__main__":
    sys.exit(main())
