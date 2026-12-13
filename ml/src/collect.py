"""Pull raw training data for a campaign out of Prometheus and Elasticsearch.

    python -m ml.src.collect            # range = ml/data/raw/campaign.json

Writes ml/data/raw/metrics.csv: one row per (service, 30-second window) with
the raw signals in sentinel.detector.features.RAW. That file, the ground truth
and campaign.json are the dataset that DVC versions (`dvc add ml/data/raw`).
"""

from __future__ import annotations

import argparse
import contextlib
import json
import socket
import subprocess
import time
from datetime import datetime
from pathlib import Path

import httpx
import pandas as pd

from sentinel.detector.features import PROMQL, SERVICES, WINDOW_S, es_log_query, parse_es_buckets

RAW = Path(__file__).resolve().parents[1] / "data" / "raw"


@contextlib.contextmanager
def port_forward(context: str, namespace: str, target: str, remote: int):
    """kubectl port-forward on a free local port; yields the base URL."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    proc = subprocess.Popen(["kubectl", "--context", context, "-n", namespace, "port-forward",
                             target, f"{port}:{remote}"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    url = f"http://127.0.0.1:{port}"
    try:
        for _ in range(50):
            with contextlib.suppress(OSError), socket.create_connection(("127.0.0.1", port), timeout=0.2):
                break
            time.sleep(0.2)
        yield url
    finally:
        proc.terminate()


def ts(iso: str) -> int:
    return int(datetime.fromisoformat(iso).timestamp())


def prom_range(prom: str, start: int, end: int) -> pd.DataFrame:
    """All PROMQL signals for every service and window in [start, end]."""
    frames = []
    with httpx.Client(base_url=prom, timeout=120) as c:
        for name, q in PROMQL.items():
            # Prometheus caps a range query at 11 000 points per series: chunk by 6 h.
            for a in range(start, end + 1, 6 * 3600):
                b = min(end, a + 6 * 3600 - WINDOW_S)
                r = c.get("/api/v1/query_range", params={"query": q, "start": a, "end": b, "step": WINDOW_S})
                r.raise_for_status()
                for series in r.json()["data"]["result"]:
                    svc = series["metric"].get("service")
                    if svc in SERVICES:
                        frames.append(pd.DataFrame({"ts": [int(float(t)) for t, _ in series["values"]],
                                                    "service": svc, "signal": name,
                                                    "value": [float(v) for _, v in series["values"]]}))
    long = pd.concat(frames, ignore_index=True)
    return long.pivot_table(index=["ts", "service"], columns="signal", values="value",
                            aggfunc="first").reset_index()


def es_range(es: str, start: int, end: int) -> pd.DataFrame:
    """Log lines per level per service in 30-second buckets.

    The bucket [t - 30 s, t) is assigned to timestamp t, matching Prometheus,
    whose value at t describes the window ending at t.
    """
    q = es_log_query((start - WINDOW_S) * 1000, end * 1000, histogram=True)
    r = httpx.post(f"{es}/shop-logs-*/_search", json=q, timeout=120)
    r.raise_for_status()
    rows = []
    for b in r.json()["aggregations"]["t"]["buckets"]:
        t = int(b["key"] / 1000) + WINDOW_S
        counts = parse_es_buckets(b["svc"]["buckets"])
        for svc in SERVICES:
            rows.append({"ts": t, "service": svc, **counts.get(svc, {"error_logs": 0.0, "warn_logs": 0.0})})
    return pd.DataFrame(rows)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--context", default="sentinel")
    ap.add_argument("--campaign", default=str(RAW / "campaign.json"))
    ap.add_argument("--out", default=str(RAW / "metrics.csv"))
    a = ap.parse_args()

    meta = json.loads(Path(a.campaign).read_text())
    phases = meta["phases"]
    # Align to the window grid so Prometheus and Elasticsearch timestamps match.
    start = ts(phases[0]["start"]) // WINDOW_S * WINDOW_S
    end = ts(phases[-1]["end"]) // WINDOW_S * WINDOW_S

    with port_forward(a.context, "monitoring", "svc/prometheus", 9090) as prom, \
         port_forward(a.context, "logging", "svc/elasticsearch", 9200) as es:
        metrics = prom_range(prom, start, end)
        logs = es_range(es, start, end)

    df = metrics.merge(logs, on=["ts", "service"], how="left").fillna(0.0)
    df = df[(df.ts >= start) & (df.ts <= end)].sort_values(["ts", "service"])
    df.to_csv(a.out, index=False)
    print(f"{len(df)} rows, {df.ts.nunique()} windows, {df.service.nunique()} services → {a.out}")


if __name__ == "__main__":
    main()
