"""DVC stage `evaluate`: score the held-out test round.

Reports the detector next to the baseline it has to beat: the Prometheus
alert rules (5 % errors, 500 ms p95, any restart) applied to the same windows.
Writes ml/metrics/eval.json (the quality gate reads `test_f1`) and a per-episode
table, ml/metrics/episodes.csv.
"""

from __future__ import annotations

import json
from pathlib import Path

import joblib
import numpy as np
import pandas as pd
import yaml

from ml.src.labels import episode_metrics, load_episodes, window_metrics
from ml.src.train import system_view
from sentinel.detector.features import WINDOW_S

ROOT = Path(__file__).resolve().parents[1]


def static_rules(df: pd.DataFrame) -> pd.DataFrame:
    """The alert-rule baseline, per timestamp (any service breaching = alarm)."""
    breach = (df.err_ratio > 0.05) | (np.expm1(df.log_p95_ms) > 500) | (df.restarts > 0) | (df.not_ready > 0)
    return df.assign(b=breach).groupby("ts").b.any().reset_index().sort_values("ts")


def main() -> None:
    p = yaml.safe_load((ROOT / "params.yaml").read_text())
    tail = p["label"]["tail_s"]
    det = joblib.load(ROOT / "models/detector.joblib")
    df = pd.read_csv(ROOT / "data/processed/features.csv.gz")
    test = df[df.phase == "test"]
    episodes = load_episodes(ROOT / "data/raw/ground_truth.jsonl")
    test_eps = episodes[episodes.id.isin(test.episode.dropna().unique())]

    view = system_view(det, test)
    ts, labels = view.ts.to_numpy(), view.label.to_numpy()
    alarm = det.alarms(view.score.to_numpy(), det.threshold, det.persistence)
    det_w = window_metrics(alarm, labels, WINDOW_S)
    det_e = episode_metrics(ts, alarm, test_eps, tail)

    base = static_rules(test).merge(view[["ts"]], on="ts")
    # The alert rules use `for: 2m`, i.e. 4 windows in a row.
    base_alarm = det.alarms(base.b.to_numpy().astype(float), 0.5, 4)
    base_w = window_metrics(base_alarm, labels, WINDOW_S)
    base_e = episode_metrics(ts, base_alarm, test_eps, tail)

    metrics = {
        "test_f1": det_w["f1"], "test_precision": det_w["precision"], "test_recall": det_w["recall"],
        "test_false_alarms_per_hour": det_w["false_alarms_per_hour"],
        "test_episode_recall": det_e["episode_recall"],
        "test_mean_detection_latency_s": det_e["mean_detection_latency_s"],
        "baseline_f1": base_w["f1"], "baseline_episode_recall": base_e["episode_recall"],
        "baseline_mean_detection_latency_s": base_e["mean_detection_latency_s"],
        "threshold": round(det.threshold, 4), "persistence": det.persistence,
    }
    (ROOT / "metrics/eval.json").write_text(json.dumps(metrics, indent=2))

    rows = []
    for d, b in zip(det_e["episodes"], base_e["episodes"]):
        rows.append({"episode": d["episode"], "fault": d["fault"], "root_cause": d["service"],
                     "detector_detected": d["detected"], "detector_latency_s": d["latency_s"],
                     "alerts_detected": b["detected"], "alerts_latency_s": b["latency_s"]})
    pd.DataFrame(rows).to_csv(ROOT / "metrics/episodes.csv", index=False)
    print(json.dumps(metrics, indent=2))


if __name__ == "__main__":
    main()
