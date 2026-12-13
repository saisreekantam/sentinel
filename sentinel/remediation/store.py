"""Incident records (Elasticsearch index `sentinel-incidents`, one doc per
detector event). The incident UI and the Kibana dashboard read the same docs.

Status flow:
  diagnosed → awaiting_approval → executing → verifying → resolved
                                                        → rolled_back (escalated)
           → blocked (safety check failed; escalated to a human)
           → escalated (no executable action / unverified diagnosis)
           → rejected (human said no)
"""

from __future__ import annotations

import time
from datetime import datetime, timezone

import httpx

INDEX = "sentinel-incidents"
# Nested payloads (diagnosis, patch bodies, recovery samples) are stored but not
# indexed: their shapes vary (a JSON-patch "value" can be a string or a whole pod
# template), which dynamic mapping would reject.
MAPPINGS = {"properties": {
    "incident": {"type": "keyword"}, "status": {"type": "keyword"},
    "opened_at": {"type": "date"}, "resolved_at": {"type": "date"},
    "executed_at_epoch": {"type": "double"},
    "root_cause": {"type": "keyword"}, "impacted": {"type": "keyword"},
    "diagnosis_status": {"type": "keyword"}, "diagnosis_source": {"type": "keyword"},
    "support_rate": {"type": "float"}, "hypothesis": {"type": "text"}, "onset": {"type": "date"},
    "proposed_action": {"properties": {"type": {"type": "keyword"}, "target": {"type": "keyword"}}},
    "plan": {"properties": {"action": {"type": "keyword"}, "target": {"type": "keyword"},
                            "description": {"type": "text"},
                            "ops": {"type": "object", "enabled": False},
                            "inverse": {"type": "object", "enabled": False}}},
    "safety": {"properties": {"passed": {"type": "boolean"},
                              "checks": {"type": "object", "enabled": False},
                              "reasons": {"type": "text"},
                              "dry_run": {"type": "object", "enabled": False}}},
    "recovery": {"properties": {"recovered": {"type": "boolean"}, "seconds": {"type": "float"},
                                "reason": {"type": "text"},
                                "samples": {"type": "object", "enabled": False}}},
    "timeline": {"properties": {"time": {"type": "date"}, "stage": {"type": "keyword"},
                                "detail": {"type": "text"}}},
    "diagnosis": {"type": "object", "enabled": False},
}}


def now_iso(t: float | None = None) -> str:
    return datetime.fromtimestamp(t if t is not None else time.time(), timezone.utc).isoformat(timespec="seconds")


class MemoryStore:
    def __init__(self):
        self.docs: dict[str, dict] = {}

    def get(self, incident: str) -> dict | None:
        d = self.docs.get(incident)
        return None if d is None else {**d}

    def put(self, doc: dict) -> None:
        self.docs[doc["incident"]] = {**doc}

    def last_action_at(self, target: str) -> float | None:
        ts = [d["executed_at_epoch"] for d in self.docs.values()
              if d.get("plan", {}) and d["plan"].get("target") == target and d.get("executed_at_epoch")]
        return max(ts) if ts else None

    def list(self, size: int = 50) -> list[dict]:
        return sorted(self.docs.values(), key=lambda d: d.get("opened_at", ""), reverse=True)[:size]


class ESStore:
    def __init__(self, url: str):
        self.c = httpx.Client(base_url=url, timeout=30)
        if self.c.head(f"/{INDEX}").status_code == 404:
            self.c.put(f"/{INDEX}", json={"mappings": MAPPINGS}).raise_for_status()

    def get(self, incident: str) -> dict | None:
        r = self.c.get(f"/{INDEX}/_doc/{incident}")
        return r.json()["_source"] if r.status_code == 200 else None

    def put(self, doc: dict) -> None:
        self.c.put(f"/{INDEX}/_doc/{doc['incident']}", params={"refresh": "true"}, json=doc).raise_for_status()

    def last_action_at(self, target: str) -> float | None:
        r = self.c.post(f"/{INDEX}/_search", json={
            "size": 0, "query": {"term": {"plan.target": target}},
            "aggs": {"last": {"max": {"field": "executed_at_epoch"}}}})
        if r.status_code == 404:
            return None
        r.raise_for_status()
        return r.json()["aggregations"]["last"]["value"]

    def list(self, size: int = 50) -> list[dict]:
        r = self.c.post(f"/{INDEX}/_search", json={"size": size, "sort": [{"opened_at": "desc"}]})
        if r.status_code == 404:
            return []
        r.raise_for_status()
        return [h["_source"] for h in r.json()["hits"]["hits"]]
