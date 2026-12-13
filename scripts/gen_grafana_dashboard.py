"""Generates the Grafana dashboard for shop metrics.

    python3 scripts/gen_grafana_dashboard.py > ansible/roles/monitoring/files/grafana/shop-metrics.json

The monitoring role provisions it from a ConfigMap; Grafana loads it at start-up.
"""

import json
import sys

DS = {"type": "prometheus", "uid": "prometheus"}
NS = 'namespace="shop"'
panels = []


def ts(title, exprs, unit="short", x=0, y=0, w=12, h=8, stack=False, max_=None):
    """Time series panel. exprs: list of (promql, legend)."""
    defaults = {"unit": unit, "custom": {"lineWidth": 2, "fillOpacity": 15 if stack else 5,
                                         "stacking": {"mode": "normal" if stack else "none"}}}
    if max_ is not None:
        defaults["max"] = max_
    panels.append({
        "type": "timeseries", "title": title, "datasource": DS,
        "gridPos": {"x": x, "y": y, "w": w, "h": h},
        "fieldConfig": {"defaults": defaults, "overrides": []},
        "options": {"legend": {"displayMode": "list", "placement": "bottom"},
                    "tooltip": {"mode": "multi", "sort": "desc"}},
        "targets": [{"datasource": DS, "expr": e, "legendFormat": l, "refId": chr(65 + i)}
                    for i, (e, l) in enumerate(exprs)],
    })


def stat(title, expr, unit, x, y, w=4, h=4, thresholds=None):
    steps = [{"color": "green", "value": None}] + [
        {"color": c, "value": v} for v, c in (thresholds or [])]
    panels.append({
        "type": "stat", "title": title, "datasource": DS,
        "gridPos": {"x": x, "y": y, "w": w, "h": h},
        "fieldConfig": {"defaults": {"unit": unit, "thresholds": {"mode": "absolute", "steps": steps}},
                        "overrides": []},
        "options": {"reduceOptions": {"calcs": ["lastNotNull"]}, "colorMode": "background",
                    "graphMode": "area", "textMode": "value"},
        "targets": [{"datasource": DS, "expr": expr, "refId": "A"}],
    })


# Row 0: headline numbers
stat("Requests / s", "sum(service:http_requests:rate1m)", "reqps", 0, 0)
stat("Error ratio (5xx)", "sum(rate(http_requests_total{status=~\"5..\"}[1m])) / sum(rate(http_requests_total[1m]))",
     "percentunit", 4, 0, thresholds=[(0.01, "orange"), (0.05, "red")])
stat("Worst p95 latency", "max(service:http_latency_p95:1m)", "s", 8, 0,
     thresholds=[(0.25, "orange"), (0.5, "red")])
stat("Shop pods ready", f"sum(kube_pod_status_ready{{{NS}, condition=\"true\"}})", "short", 12, 0)
stat("Firing alerts", 'count(ALERTS{alertstate="firing"}) or vector(0)', "short", 16, 0,
     thresholds=[(1, "red")])
stat("Restarts (1h)", f"sum(increase(kube_pod_container_status_restarts_total{{{NS}}}[1h])) or vector(0)",
     "short", 20, 0, thresholds=[(1, "orange"), (5, "red")])

# Golden signals
ts("Requests / s by service", [("service:http_requests:rate1m", "{{service}}")], "reqps", 0, 4, stack=True)
ts("Error ratio by service", [("service:http_errors:ratio1m", "{{service}}")], "percentunit", 12, 4)
ts("p95 latency by service", [("service:http_latency_p95:1m", "{{service}}")], "s", 0, 12)
ts("Failed downstream calls / s", [("service:downstream_errors:rate1m", "{{service}} → {{target}}")],
   "reqps", 12, 12)

# Saturation and scaling
ts("CPU by pod (cores)", [(f"pod:cpu_usage:rate1m{{{NS}}}", "{{pod}}")], "short", 0, 20)
ts("Memory working set by pod", [(f"pod:memory_working_set:bytes{{{NS}}}", "{{pod}}")], "bytes", 12, 20)
ts("Replicas: current vs HPA desired", [
    (f"kube_horizontalpodautoscaler_status_current_replicas{{{NS}}}", "{{horizontalpodautoscaler}} current"),
    (f"kube_horizontalpodautoscaler_status_desired_replicas{{{NS}}}", "{{horizontalpodautoscaler}} desired"),
], "short", 0, 28)
ts("CPU throttling ratio", [(
    f"sum by (pod) (rate(container_cpu_cfs_throttled_periods_total{{{NS}}}[5m]))"
    f" / sum by (pod) (rate(container_cpu_cfs_periods_total{{{NS}}}[5m]))", "{{pod}}")],
   "percentunit", 12, 28, max_=1)
ts("Running version per service", [(
    'count by (service, git_sha) (app_build_info)', "{{service}} @ {{git_sha}}")], "short", 0, 36, w=24, h=6)

dashboard = {
    "uid": "sentinel-shop-metrics",
    "title": "Sentinel Shop — Metrics",
    "description": "Golden signals, saturation and autoscaling for the shop microservices",
    "tags": ["sentinel", "shop"],
    "timezone": "browser",
    "schemaVersion": 39,
    "version": 1,
    "refresh": "10s",
    "time": {"from": "now-30m", "to": "now"},
    "panels": [dict(p, id=i + 1) for i, p in enumerate(panels)],
    "annotations": {"list": [{
        # Mark deploys: a new git_sha appearing in app_build_info.
        "name": "Deploys", "datasource": DS, "enable": True, "iconColor": "purple",
        "expr": "count by (service, git_sha) (app_build_info)"
                " unless count by (service, git_sha) (app_build_info offset 1m)",
        "titleFormat": "deploy {{service}} @ {{git_sha}}", "step": "30s",
    }]},
}
json.dump(dashboard, sys.stdout, indent=1)
sys.stdout.write("\n")
