"""Ground-truth labels and detection metrics.

Window labels (system level: is anything wrong right now?):
   1  fault active and visible: [injected + onset_ignore, cleared + tail]
  -1  ignored transition: the onset (the shop reloads its fault ConfigMap within
      ~60 s, and rates use 1-minute windows) and the recovery after clearing
   0  normal
Episode metrics count a fault as detected if an alarm fires between injection
and cleared + tail; detection latency is measured from the injection.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd


def load_episodes(path: Path) -> pd.DataFrame:
    rows = [json.loads(line) for line in Path(path).read_text().splitlines() if line.strip()]
    df = pd.DataFrame(rows)
    for c in ("injected_at", "cleared_at"):
        df[c] = df[c].map(lambda s: int(datetime.fromisoformat(s).timestamp()))
    return df


def phase_of(ts: np.ndarray, campaign: dict) -> np.ndarray:
    out = np.full(len(ts), "", dtype=object)
    for p in campaign["phases"]:
        a = int(datetime.fromisoformat(p["start"]).timestamp())
        b = int(datetime.fromisoformat(p["end"]).timestamp())
        out[(ts >= a) & (ts <= b)] = p["name"]
    return out


def label_windows(ts: np.ndarray, episodes: pd.DataFrame, onset_ignore_s: int,
                  tail_s: int, recovery_ignore_s: int) -> tuple[np.ndarray, np.ndarray]:
    """Returns (label, episode_id) per timestamp."""
    label = np.zeros(len(ts), int)
    ep_id = np.full(len(ts), "", dtype=object)
    for e in episodes.itertuples():
        ignore = (ts >= e.injected_at) & (ts <= e.cleared_at + recovery_ignore_s)
        label[ignore & (label == 0)] = -1
        pos = (ts >= e.injected_at + onset_ignore_s) & (ts <= e.cleared_at + tail_s)
        label[pos] = 1
        ep_id[(ts >= e.injected_at) & (ts <= e.cleared_at + tail_s)] = e.id
    return label, ep_id


def window_metrics(alarm: np.ndarray, label: np.ndarray, window_s: int) -> dict:
    keep = label >= 0
    a, y = alarm[keep].astype(bool), label[keep].astype(bool)
    tp, fp, fn = int((a & y).sum()), int((a & ~y).sum()), int((~a & y).sum())
    p = tp / (tp + fp) if tp + fp else 0.0
    r = tp / (tp + fn) if tp + fn else 0.0
    normal_hours = (~y).sum() * window_s / 3600
    return {"precision": round(p, 4), "recall": round(r, 4),
            "f1": round(2 * p * r / (p + r), 4) if p + r else 0.0,
            "false_alarms_per_hour": round(fp / normal_hours, 3) if normal_hours else 0.0,
            "windows_scored": int(keep.sum())}


def episode_metrics(ts: np.ndarray, alarm: np.ndarray, episodes: pd.DataFrame, tail_s: int) -> dict:
    per = []
    for e in episodes.itertuples():
        hit = ts[(ts >= e.injected_at) & (ts <= e.cleared_at + tail_s) & alarm]
        per.append({"episode": e.id, "fault": e.fault, "service": e.service,
                    "detected": bool(len(hit)),
                    "latency_s": int(hit.min() - e.injected_at) if len(hit) else None})
    lat = [p["latency_s"] for p in per if p["latency_s"] is not None]
    return {"episode_recall": round(sum(p["detected"] for p in per) / len(per), 4) if per else 0.0,
            "mean_detection_latency_s": round(float(np.mean(lat)), 1) if lat else None,
            "episodes": per}
