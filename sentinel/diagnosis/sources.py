"""Where evidence comes from: the Kubernetes API and Elasticsearch.

Each method returns plain records in the shape the builders in evidence.py
expect, so tests swap in a fake with the same four methods.
"""

from __future__ import annotations

import httpx
from kubernetes import client, config

NAMESPACE = "shop"


def _ts(dt) -> float:
    return dt.timestamp() if dt else 0.0


class ClusterSources:
    def __init__(self, es_url: str, in_cluster: bool = False, context: str = "sentinel"):
        if in_cluster:
            config.load_incluster_config()
        else:
            config.load_kube_config(context=context)
        self.core = client.CoreV1Api()
        self.apps = client.AppsV1Api()
        self.es = es_url

    def replicasets(self) -> list[dict]:
        out = []
        for rs in self.apps.list_namespaced_replica_set(NAMESPACE).items:
            owner = next((o.name for o in rs.metadata.owner_references or [] if o.kind == "Deployment"), None)
            rev = (rs.metadata.annotations or {}).get("deployment.kubernetes.io/revision")
            if not owner or rev is None:
                continue
            c = rs.spec.template.spec.containers[0]
            res = c.resources.to_dict() if c.resources else {}
            out.append({
                "deployment": owner, "revision": int(rev), "created": _ts(rs.metadata.creation_timestamp),
                "desired": rs.spec.replicas or 0, "ready": rs.status.ready_replicas or 0,
                "change_cause": (rs.metadata.annotations or {}).get("kubernetes.io/change-cause", ""),
                "template": {"image": c.image, "command": c.command,
                             "env": {e.name: e.value for e in c.env or [] if e.value is not None},
                             "resources": {k: v for k, v in res.items() if v}},
            })
        return out

    def events(self, start: float, end: float) -> list[dict]:
        out = []
        for e in self.core.list_namespaced_event(NAMESPACE).items:
            first = _ts(e.first_timestamp or e.event_time or e.metadata.creation_timestamp)
            last = _ts(e.last_timestamp or e.event_time) or first
            out.append({"type": e.type, "reason": e.reason, "message": e.message or "",
                        "object_kind": e.involved_object.kind, "object_name": e.involved_object.name,
                        "first": first, "last": last, "count": e.count or 1})
        return out

    def terminations(self, start: float, end: float) -> list[dict]:
        out = []
        for p in self.core.list_namespaced_pod(NAMESPACE).items:
            for cs in p.status.container_statuses or []:
                t = cs.last_state.terminated if cs.last_state else None
                if t:
                    out.append({"pod": p.metadata.name, "container": cs.name, "reason": t.reason or "Unknown",
                                "exit_code": t.exit_code, "finished": _ts(t.finished_at),
                                "restarts": cs.restart_count})
        return out

    def log_patterns(self, start: float, end: float, base_start: float, base_end: float) -> list[dict]:
        def agg(a: float, b: float, sample: bool) -> dict:
            msg_aggs = {"first": {"min": {"field": "@timestamp"}}}
            if sample:
                msg_aggs["sample"] = {"top_hits": {"size": 1, "_source": [
                    "app.target_service", "app.error", "app.path", "app.status", "app.request_id"]}}
            q = {"size": 0, "query": {"bool": {"filter": [
                    {"range": {"@timestamp": {"gte": int(a * 1000), "lt": int(b * 1000), "format": "epoch_millis"}}},
                    {"terms": {"app.level.keyword": ["ERROR", "WARNING", "CRITICAL"]}}]}},
                 "aggs": {"svc": {"terms": {"field": "app.service.keyword", "size": 10}, "aggs": {
                     "lvl": {"terms": {"field": "app.level.keyword", "size": 3}, "aggs": {
                         "msg": {"terms": {"field": "app.message.keyword", "size": 15}, "aggs": msg_aggs}}}}}}}
            r = httpx.post(f"{self.es}/shop-logs-*/_search", json=q, timeout=30)
            r.raise_for_status()
            return r.json()["aggregations"]

        def flatten(aggs: dict) -> dict[tuple, dict]:
            out = {}
            for s in aggs["svc"]["buckets"]:
                for lv in s["lvl"]["buckets"]:
                    for m in lv["msg"]["buckets"]:
                        out[(s["key"], lv["key"], m["key"])] = m
            return out

        now, base = flatten(agg(start, end, True)), flatten(agg(base_start, base_end, False))
        out = []
        for (svc, lvl, msg), m in now.items():
            hits = m.get("sample", {}).get("hits", {}).get("hits", [])
            app = hits[0]["_source"].get("app", {}) if hits else {}
            out.append({"service": svc, "level": lvl, "message": msg, "count": m["doc_count"],
                        "baseline_count": base.get((svc, lvl, msg), {}).get("doc_count", 0),
                        "first": m["first"]["value"] / 1000,
                        "sample": {k: app.get(k) for k in ("target_service", "error", "path", "status", "request_id")
                                   if app.get(k) is not None}})
        return out
