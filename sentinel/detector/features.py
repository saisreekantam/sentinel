"""Feature definitions shared by offline training and the live detector.

The same PromQL runs as a range query (training data, step = WINDOW_S) and as
an instant query (live scoring), and the same `engineer()` turns raw signals
into model features. One code path means no training/serving skew.

A row is one service at one timestamp t, describing the window (t - 30 s, t].
"""

from __future__ import annotations

import math

import pandas as pd

WINDOW_S = 30
SERVICES = ["frontend", "orders", "payments", "inventory"]
NS = 'namespace="shop"'
# kube-state-metrics and cAdvisor label pods, not services: map pod → service.
_SVC = 'label_replace({q}, "service", "$1", "pod", "(frontend|orders|payments|inventory)-.*")'

# Raw signals per service. Missing series (e.g. no 5xx at all) mean 0.
PROMQL: dict[str, str] = {
    "req_rate": "sum by (service) (rate(http_requests_total[1m]))",
    "err_rate": 'sum by (service) (rate(http_requests_total{status=~"5.."}[1m]))',
    "p95_s": "histogram_quantile(0.95, sum by (service, le) (rate(http_request_duration_seconds_bucket[1m])))",
    "downstream_err_rate": 'sum by (service) (rate(downstream_requests_total{outcome=~"5..|error|timeout"}[1m]))',
    "cpu_cores": "avg by (service) ("
    + _SVC.format(q=f'rate(container_cpu_usage_seconds_total{{{NS}, container=""}}[1m])') + ")",
    "mem_bytes": "max by (service) ("
    + _SVC.format(q=f'container_memory_working_set_bytes{{{NS}, container=""}}') + ")",
    "restarts": "sum by (service) ("
    + _SVC.format(q=f"increase(kube_pod_container_status_restarts_total{{{NS}}}[2m])") + ")",
    "not_ready": "sum by (service) ("
    + _SVC.format(q=f'kube_pod_status_ready{{{NS}, condition="false"}}') + ")",
}
# From Elasticsearch: log lines per level in the window.
LOG_LEVELS = {"error_logs": "ERROR", "warn_logs": "WARNING"}
RAW = list(PROMQL) + list(LOG_LEVELS)

# What the model sees. Ratios and logs keep load-driven variation from looking
# anomalous: twice the traffic is normal, twice the error *ratio* is not.
FEATURES = [
    "req_rate", "err_ratio", "log_p95_ms", "downstream_err_rate", "cpu_cores",
    "cpu_per_req", "mem_mb", "mem_slope_mb", "restarts", "not_ready",
    "error_log_ratio", "warn_logs",
]
MEM_SLOPE_WINDOWS = 5  # memory growth over 2.5 minutes (leaks)


def engineer(raw: pd.DataFrame) -> pd.DataFrame:
    """raw: columns [ts, service, *RAW], any order. Returns ts, service, *FEATURES.

    Rows are sorted by (service, ts); mem_slope_mb needs earlier windows, so
    the live detector passes a short history and keeps the last row.
    """
    df = raw.sort_values(["service", "ts"]).copy()
    for c in RAW:
        # A signal with no series at all (e.g. no 5xx anywhere) arrives as a missing column.
        df[c] = pd.to_numeric(df[c], errors="coerce").fillna(0.0) if c in df else 0.0
    req = df["req_rate"]
    df["err_ratio"] = (df["err_rate"] / req.where(req > 0)).fillna(0.0).clip(0, 1)
    df["log_p95_ms"] = (df["p95_s"] * 1000).clip(lower=0).map(lambda v: math.log1p(v))
    df["cpu_per_req"] = df["cpu_cores"] / (req + 0.1)
    df["mem_mb"] = df["mem_bytes"] / 2**20
    df["mem_slope_mb"] = (
        df.groupby("service")["mem_mb"].diff(MEM_SLOPE_WINDOWS).fillna(0.0)
    )
    # Log lines per request handled in the window (≈ req_rate × 30 s requests).
    df["error_log_ratio"] = df["error_logs"] / (req * WINDOW_S + 1)
    return df[["ts", "service", *FEATURES]].reset_index(drop=True)


def es_log_query(start_ms: int, end_ms: int, histogram: bool) -> dict:
    """Elasticsearch query: log lines per service and level in [start, end)."""
    aggs = {"svc": {"terms": {"field": "app.service.keyword", "size": 10},
                    "aggs": {"lvl": {"terms": {"field": "app.level.keyword", "size": 10}}}}}
    if histogram:
        aggs = {"t": {"date_histogram": {"field": "@timestamp", "fixed_interval": f"{WINDOW_S}s",
                                         "min_doc_count": 0,
                                         "extended_bounds": {"min": start_ms, "max": end_ms - 1}},
                      "aggs": aggs}}
    return {"size": 0, "query": {"range": {"@timestamp": {
        "gte": start_ms, "lt": end_ms, "format": "epoch_millis"}}}, "aggs": aggs}


def parse_es_buckets(svc_buckets: list[dict]) -> dict[str, dict[str, float]]:
    """{service: {error_logs: n, warn_logs: n}} from a 'svc' terms aggregation."""
    out: dict[str, dict[str, float]] = {}
    for b in svc_buckets:
        levels = {x["key"]: x["doc_count"] for x in b["lvl"]["buckets"]}
        out[b["key"]] = {name: float(levels.get(lvl, 0)) for name, lvl in LOG_LEVELS.items()}
    return out
