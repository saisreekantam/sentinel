"""DVC stage `train`: fit on normal traffic, tune the alarm rule on validation.

The model only ever sees normal windows (phase "normal"). The threshold and
persistence are then chosen on the validation round: best F1 among settings
whose false-alarm rate stays within the budget in params.yaml.
"""

from __future__ import annotations

import json
from pathlib import Path

import joblib
import numpy as np
import pandas as pd
import yaml

from ml.src.labels import window_metrics
from sentinel.detector.features import WINDOW_S
from sentinel.detector.model import Detector

ROOT = Path(__file__).resolve().parents[1]


def system_view(det: Detector, df: pd.DataFrame) -> pd.DataFrame:
    """One row per timestamp: system score + label."""
    sys_scores = det.system_scores(det.service_scores(df))
    labels = df.drop_duplicates("ts")[["ts", "label", "episode"]]
    return sys_scores.merge(labels, on="ts").sort_values("ts").reset_index(drop=True)


def tune(scores: np.ndarray, labels: np.ndarray, persistences: list[int], fa_budget: float):
    grid = np.unique(np.quantile(scores[labels >= 0], np.linspace(0.5, 0.999, 120)))
    best = None
    for k in persistences:
        for thr in grid:
            m = window_metrics(Detector.alarms(scores, thr, k), labels, WINDOW_S)
            if m["false_alarms_per_hour"] > fa_budget:
                continue
            key = (m["f1"], -k)
            if best is None or key > best[0]:
                best = (key, float(thr), k, m)
    if best is None:  # nothing fits the budget: take the strictest setting
        thr, k = float(grid[-1]), max(persistences)
        return thr, k, window_metrics(Detector.alarms(scores, thr, k), labels, WINDOW_S)
    return best[1], best[2], best[3]


def main() -> None:
    p = yaml.safe_load((ROOT / "params.yaml").read_text())
    tp = p["train"]
    df = pd.read_csv(ROOT / "data/processed/features.csv.gz")

    det = Detector(n_estimators=tp["n_estimators"], max_samples=tp["max_samples"],
                   random_state=tp["random_state"], z_ref=tp["z_ref"],
                   scale_floors=tp["scale_floors"],
                   use_forest="forest" in tp["model"], use_zscore="zscore" in tp["model"])
    normal = df[(df.phase == "normal") & (df.label == 0)]
    det.fit(normal)

    val = system_view(det, df[df.phase == "validation"])
    det.threshold, det.persistence, val_metrics = tune(
        val.score.to_numpy(), val.label.to_numpy(), p["tune"]["persistence"],
        p["tune"]["max_false_alarms_per_hour"])
    det.meta = {"model": tp["model"], "trained_windows": int(normal.ts.nunique()),
                "validation": val_metrics}

    out = ROOT / "models"
    out.mkdir(exist_ok=True)
    joblib.dump(det, out / "detector.joblib")
    (ROOT / "metrics").mkdir(exist_ok=True)
    (ROOT / "metrics/train.json").write_text(json.dumps(
        {"threshold": round(det.threshold, 4), "persistence": det.persistence,
         "trained_windows": det.meta["trained_windows"],
         **{f"val_{k}": v for k, v in val_metrics.items()}}, indent=2))
    print(f"trained on {det.meta['trained_windows']} normal windows; "
          f"threshold {det.threshold:.3f}, persistence {det.persistence}; validation {val_metrics}")


if __name__ == "__main__":
    main()
