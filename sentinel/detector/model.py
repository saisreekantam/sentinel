"""The anomaly detector: per-service Isolation Forest + robust z-score guard.

Isolation Forest scores how unusual a *combination* of features is. It can't
see a value on a feature that never varied in training (sklearn never splits
on a constant feature) and in normal traffic the 5xx ratio, restarts and
not-ready pods are all exactly 0. So each window also gets a per-feature
robust z-score (median / IQR, with a floor in real units, e.g. 2 % error ratio
or 1 restart). The service score is the larger of the two, both normalised so
that 1.0 ≈ the 99th percentile of normal.

Scores are explainable: `explain()` names the features that pushed a window
over, which feeds the evidence graph (phase 4).
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
import pandas as pd
from sklearn.ensemble import IsolationForest

from .features import FEATURES


@dataclass
class ServiceModel:
    forest: IsolationForest
    median: np.ndarray
    scale: np.ndarray        # robust std (IQR / 1.349) with a per-feature floor
    forest_ref: tuple[float, float]  # (median, p99) of normal forest scores
    z_ref: float


@dataclass
class Detector:
    features: list[str] = field(default_factory=lambda: list(FEATURES))
    n_estimators: int = 200
    max_samples: int = 256
    random_state: int = 42
    use_forest: bool = True
    use_zscore: bool = True
    z_ref: float = 4.0
    scale_floors: dict[str, float] = field(default_factory=dict)
    # Decision rule, tuned on validation data (ml/src/train.py).
    threshold: float = 1.0
    persistence: int = 2
    models: dict[str, ServiceModel] = field(default_factory=dict)
    meta: dict = field(default_factory=dict)

    # -- training --------------------------------------------------------------
    def fit(self, normal: pd.DataFrame) -> "Detector":
        """normal: engineered rows (ts, service, *features) with no faults."""
        for svc, g in normal.groupby("service"):
            x = g[self.features].to_numpy(float)
            med = np.median(x, axis=0)
            iqr = np.percentile(x, 75, axis=0) - np.percentile(x, 25, axis=0)
            floors = np.array([self.scale_floors.get(f, 1e-3) for f in self.features])
            scale = np.maximum(iqr / 1.349, floors)
            forest = IsolationForest(n_estimators=self.n_estimators,
                                     max_samples=min(self.max_samples, len(x)),
                                     random_state=self.random_state)
            forest.fit((x - med) / scale)
            raw = -forest.score_samples((x - med) / scale)
            self.models[svc] = ServiceModel(forest, med, scale,
                                            (float(np.median(raw)), float(np.percentile(raw, 99))),
                                            self.z_ref)
        return self

    # -- scoring ----------------------------------------------------------------
    def service_scores(self, df: pd.DataFrame) -> pd.DataFrame:
        """Per (ts, service): score (1.0 ≈ p99 of normal), forest and z parts."""
        parts = []
        for svc, g in df.groupby("service"):
            m = self.models.get(svc)
            if m is None:
                continue
            x = g[self.features].to_numpy(float)
            zs = (x - m.median) / m.scale          # same standardisation as in fit()
            med, p99 = m.forest_ref
            forest = ((-m.forest.score_samples(zs) - med) / max(p99 - med, 1e-6)
                      if self.use_forest else np.zeros(len(x)))
            z = np.abs(zs).max(axis=1) / m.z_ref if self.use_zscore else np.zeros(len(x))
            parts.append(pd.DataFrame({"ts": g["ts"].to_numpy(), "service": svc,
                                       "forest": forest, "z": z,
                                       "score": np.maximum(forest, z)}))
        return pd.concat(parts, ignore_index=True) if parts else pd.DataFrame(
            columns=["ts", "service", "forest", "z", "score"])

    @staticmethod
    def system_scores(svc_scores: pd.DataFrame) -> pd.DataFrame:
        """Per ts: the highest service score and which service it came from."""
        idx = svc_scores.groupby("ts")["score"].idxmax()
        top = svc_scores.loc[idx, ["ts", "service", "score"]].sort_values("ts")
        return top.rename(columns={"service": "top_service"}).reset_index(drop=True)

    @staticmethod
    def alarms(scores: np.ndarray, threshold: float, persistence: int) -> np.ndarray:
        """True where the score has been above threshold for `persistence` windows in a row."""
        above = np.asarray(scores) > threshold
        run = np.zeros(len(above), int)
        for i, a in enumerate(above):
            run[i] = run[i - 1] + 1 if a and i else int(a)
        return run >= persistence

    def explain(self, row: pd.Series, k: int = 3) -> list[dict]:
        """Top-k features by robust z-score for one engineered row."""
        m = self.models[row["service"]]
        x = row[self.features].to_numpy(float)
        z = (x - m.median) / m.scale
        order = np.argsort(-np.abs(z))[:k]
        return [{"feature": self.features[i], "value": round(float(x[i]), 4),
                 "normal": round(float(m.median[i]), 4), "z": round(float(z[i]), 2)} for i in order]
