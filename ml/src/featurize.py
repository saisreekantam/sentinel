"""DVC stage `featurize`: raw signals → model features + labels + split.

Output ml/data/processed/features.csv.gz: ts, service, *FEATURES, phase
(normal / validation / test), label (system level), episode.
"""

from __future__ import annotations

import json
from pathlib import Path

import yaml

from ml.src.labels import label_windows, load_episodes, phase_of
from sentinel.detector.features import RAW, SERVICES, engineer

ROOT = Path(__file__).resolve().parents[1]


def validate(raw) -> None:
    """Fail the pipeline early on a broken dataset instead of training on it."""
    missing = [c for c in RAW if c not in raw.columns]
    assert not missing, f"raw data is missing signals: {missing}"
    assert set(raw.service.unique()) == set(SERVICES), f"services: {sorted(raw.service.unique())}"
    per_ts = raw.groupby("ts").service.nunique()
    gaps = (per_ts < len(SERVICES)).mean()
    assert gaps < 0.05, f"{gaps:.1%} of windows lack a service"
    assert (raw[RAW] >= 0).all().all(), "negative signal values"


def main() -> None:
    import pandas as pd

    params = yaml.safe_load((ROOT / "params.yaml").read_text())["label"]
    raw = pd.read_csv(ROOT / "data/raw/metrics.csv")
    validate(raw)
    campaign = json.loads((ROOT / "data/raw/campaign.json").read_text())
    episodes = load_episodes(ROOT / "data/raw/ground_truth.jsonl")

    df = engineer(raw)
    ts = df["ts"].to_numpy()
    df["phase"] = phase_of(ts, campaign)
    df["label"], df["episode"] = label_windows(ts, episodes, **params)
    df = df[df.phase != ""]

    out = ROOT / "data/processed/features.csv.gz"
    out.parent.mkdir(parents=True, exist_ok=True)
    df.to_csv(out, index=False)
    counts = df.drop_duplicates("ts").groupby(["phase", "label"]).size().to_dict()
    print(f"{len(df)} rows → {out}; windows by (phase, label): {counts}")


if __name__ == "__main__":
    main()
