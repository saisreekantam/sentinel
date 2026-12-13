import numpy as np
import pandas as pd
import pytest

from ml.src.labels import episode_metrics, label_windows, window_metrics
from ml.src.train import tune
from sentinel.detector.features import FEATURES, RAW, SERVICES, WINDOW_S, engineer, parse_es_buckets
from sentinel.detector.model import Detector

FLOORS = {"err_ratio": 0.01, "restarts": 0.25, "not_ready": 0.25, "mem_slope_mb": 3.0,
          "error_log_ratio": 0.01, "log_p95_ms": 0.15, "req_rate": 0.5}


def raw_frame(n=240, seed=0, start=1_700_000_000):
    """Synthetic normal traffic: load varies, nothing breaks."""
    rng = np.random.default_rng(seed)
    rows = []
    for i in range(n):
        load = 3 + 1.5 * np.sin(i / 40)
        for s in SERVICES:
            rows.append({"ts": start + i * WINDOW_S, "service": s,
                         "req_rate": load * rng.uniform(0.9, 1.1), "err_rate": 0.0,
                         "p95_s": rng.uniform(0.008, 0.02), "downstream_err_rate": 0.0,
                         "cpu_cores": 0.004 * load * rng.uniform(0.8, 1.2),
                         "mem_bytes": 60e6 + rng.normal(0, 5e5), "restarts": 0.0, "not_ready": 0.0,
                         "error_logs": 0.0, "warn_logs": float(rng.integers(0, 3))})
    return pd.DataFrame(rows)


@pytest.fixture(scope="module")
def detector():
    return Detector(scale_floors=FLOORS, n_estimators=100).fit(engineer(raw_frame()))


def test_engineer_derives_ratios_and_slope():
    raw = raw_frame(n=10)
    raw.loc[raw.service == "payments", "err_rate"] = 1.0
    raw.loc[raw.service == "payments", "mem_bytes"] = [60e6 + i * 4 * 2**20 for i in range(10)]
    f = engineer(raw)
    pay = f[f.service == "payments"].reset_index(drop=True)
    assert list(f.columns) == ["ts", "service", *FEATURES]
    assert (pay.err_ratio > 0.2).all() and (pay.err_ratio <= 1).all()
    # 4 MiB per window over 5 windows = 20 MiB once enough history exists.
    assert pay.mem_slope_mb.iloc[-1] == pytest.approx(20, abs=0.5)
    assert pay.mem_slope_mb.iloc[0] == 0


def test_engineer_tolerates_missing_signals():
    raw = raw_frame(n=3).drop(columns=["downstream_err_rate", "restarts"])
    f = engineer(raw)
    assert (f.restarts == 0).all() and not f.isna().any().any()


def test_normal_scores_low_and_faults_high(detector):
    normal = engineer(raw_frame(n=120, seed=1))
    s = detector.service_scores(normal)
    assert (s.score < 1.5).mean() > 0.97

    faulty = raw_frame(n=20, seed=2)
    pay = faulty.service == "payments"
    faulty.loc[pay, "err_rate"] = faulty.loc[pay, "req_rate"] * 0.3      # 30 % errors
    faulty.loc[faulty.service == "orders", "p95_s"] = 0.9                  # slow
    s = detector.service_scores(engineer(faulty)).groupby("service").score.median()
    assert s["payments"] > 2 and s["orders"] > 2 and s["frontend"] < 1.5


def test_zscore_guard_sees_features_constant_in_training(detector):
    """Restarts are always 0 in training; Isolation Forest alone can't see them."""
    raw = raw_frame(n=12, seed=3)
    raw.loc[raw.service == "inventory", "restarts"] = 2.0
    f = engineer(raw)
    both = detector.service_scores(f)
    forest_only = Detector(**{**detector.__dict__, "use_zscore": False}).service_scores(f)
    inv = both.service == "inventory"
    assert both[inv].score.min() >= 1.9
    assert forest_only[forest_only.service == "inventory"].score.max() < both[inv].score.min()


def test_explain_names_the_broken_feature(detector):
    raw = raw_frame(n=6, seed=4)
    raw.loc[raw.service == "payments", "err_rate"] = 2.0
    row = engineer(raw).query("service == 'payments'").iloc[-1]
    assert detector.explain(row)[0]["feature"] == "err_ratio"


def test_alarm_needs_consecutive_windows():
    s = np.array([0, 2, 0, 2, 2, 2, 0])
    assert Detector.alarms(s, 1.0, 1).tolist() == [0, 1, 0, 1, 1, 1, 0]
    assert Detector.alarms(s, 1.0, 2).tolist() == [0, 0, 0, 0, 1, 1, 0]


def test_labels_ignore_onset_and_recovery():
    ts = np.arange(0, 1200, 30)
    eps = pd.DataFrame([{"id": "EP-1", "fault": "x", "service": "payments",
                         "injected_at": 300, "cleared_at": 600}])
    label, ep = label_windows(ts, eps, onset_ignore_s=90, tail_s=30, recovery_ignore_s=150)
    lab = dict(zip(ts, label))
    assert lab[270] == 0 and lab[300] == -1 and lab[360] == -1 and lab[390] == 1
    assert lab[630] == 1 and lab[660] == -1 and lab[750] == -1 and lab[780] == 0
    m = episode_metrics(ts, (ts >= 420) & (ts <= 600), eps, tail_s=30)
    assert m["episode_recall"] == 1 and m["episodes"][0]["latency_s"] == 120


def test_window_metrics_and_tuning():
    labels = np.array([0] * 100 + [1] * 20 + [0] * 100)
    scores = np.concatenate([np.full(100, 0.5), np.full(20, 3.0), np.full(100, 0.5)])
    scores[50] = 2.0  # one blip in normal traffic
    m = window_metrics(scores > 1, labels, WINDOW_S)
    assert m["recall"] == 1 and m["precision"] == pytest.approx(20 / 21, abs=1e-3)
    thr, k, best = tune(scores, labels, [1, 2], fa_budget=10)
    assert best["f1"] == 1.0 and thr < 3.0


def test_parse_es_buckets():
    b = [{"key": "orders", "lvl": {"buckets": [{"key": "ERROR", "doc_count": 3},
                                              {"key": "INFO", "doc_count": 90}]}}]
    assert parse_es_buckets(b) == {"orders": {"error_logs": 3.0, "warn_logs": 0.0}}
    assert set(RAW) >= {"error_logs", "warn_logs"}
