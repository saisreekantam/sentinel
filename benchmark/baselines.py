"""The comparison configurations' own parts (PROJECT.md §6.2).

baseline   Prometheus alert rules. Detection = the first new alert firing;
           its "root cause" ranking = components in the order their alerts
           fired (critical first on ties). Remediation = a human with the
           runbook, which the benchmark doesn't simulate.
llm-only   The LLM gets the raw recent log lines and Kubernetes events (no
           anomaly model, evidence graph or ranker), cites them as L-### and
           proposes an action, which is executed without a safety check.
"""

from __future__ import annotations

import copy
import json
import re
from datetime import datetime

import httpx

from sentinel.diagnosis.evidence import Evidence, EvidenceGraph, iso, service_of
from sentinel.diagnosis.explainer import MODEL, OLLAMA_URL, SCHEMA
from sentinel.diagnosis.topology import DEPENDS_ON


# --- baseline: alerts ---------------------------------------------------------------

def alert_component(labels: dict) -> str | None:
    for key in ("service", "deployment", "horizontalpodautoscaler", "pod"):
        if labels.get(key):
            return service_of(labels[key]) or (labels[key] if key == "service" else None)
    return None


class AlertWatcher:
    """Polls Prometheus' /api/v1/alerts; remembers when each new alert was first seen firing."""

    def __init__(self, prom: str, since: float, ignore: set[tuple] = frozenset()):
        self.c = httpx.Client(base_url=prom, timeout=15)
        self.since, self.ignore = since, set(ignore)
        self.seen: dict[tuple, dict] = {}

    @staticmethod
    def key(a: dict) -> tuple:
        lb = a["labels"]
        return (lb.get("alertname"), lb.get("service"), lb.get("pod"), lb.get("deployment"),
                lb.get("horizontalpodautoscaler"))

    def firing_now(self) -> list[dict]:
        r = self.c.get("/api/v1/alerts")
        r.raise_for_status()
        return [a for a in r.json()["data"]["alerts"] if a["state"] == "firing"]

    def poll(self, now: float) -> list[dict]:
        for a in self.firing_now():
            k = self.key(a)
            if k in self.ignore or k in self.seen:
                continue
            self.seen[k] = {"alert": a["labels"].get("alertname"), "severity": a["labels"].get("severity"),
                            "component": alert_component(a["labels"]), "seen_at": now}
        return self.alerts()

    def alerts(self) -> list[dict]:
        return sorted(self.seen.values(), key=lambda a: (a["seen_at"], a["severity"] != "critical"))


def alert_ranking(alerts: list[dict]) -> list[str]:
    out = []
    for a in alerts:
        if a["component"] and a["component"] not in out:
            out.append(a["component"])
    return out


# --- llm-only ---------------------------------------------------------------------------

LLM_ONLY_SYSTEM = """You are an SRE diagnosing an incident in a Kubernetes microservice shop.
You get raw recent log lines and Kubernetes events, each with an ID (L-###).
- Name the root-cause component and explain the incident in claims; every claim cites the IDs that support it.
- Never invent IDs or facts that are not in the lines.
- proposed_action targets "deploy/<root cause>": "rollback" (undo a bad rollout), "restart" (its pods),
  "scale" (more replicas) or "none" (a human investigates). Its "evidence" lists the IDs that justify it.
- Evidence lists contain bare IDs like "L-004", nothing else.
Answer with JSON only."""


def _schema() -> dict:
    s = copy.deepcopy(SCHEMA)
    lid = {"type": "string", "pattern": "^L-[0-9]{3}$"}
    s["properties"]["claims"]["items"]["properties"]["evidence"]["items"] = lid
    s["properties"]["proposed_action"]["properties"]["evidence"]["items"] = lid
    return s


def raw_lines(es: str, events: list[dict], start: float, end: float, max_logs: int = 50,
              max_events: int = 30) -> list[Evidence]:
    """Most recent WARNING/ERROR log lines and k8s events in [start, end], unprocessed."""
    q = {"size": max_logs, "sort": [{"@timestamp": "desc"}],
         "_source": ["@timestamp", "app.service", "app.level", "app.message", "app.error", "app.target_service",
                     "app.path", "app.status"],
         "query": {"bool": {"filter": [
             {"range": {"@timestamp": {"gte": int(start * 1000), "lte": int(end * 1000), "format": "epoch_millis"}}},
             {"terms": {"app.level.keyword": ["ERROR", "WARNING", "CRITICAL"]}}]}}}
    r = httpx.post(f"{es}/shop-logs-*/_search", json=q, timeout=30)
    r.raise_for_status()
    items = []
    for h in r.json()["hits"]["hits"]:
        src = h["_source"]
        app = src.get("app", {})
        ts = datetime.fromisoformat(src["@timestamp"].replace("Z", "+00:00")).timestamp()
        extra = {k: app[k] for k in ("error", "target_service", "path", "status") if app.get(k) is not None}
        items.append(Evidence("raw_log", app.get("service", "?"), ts,
                              f'{app.get("service")} {app.get("level")} {app.get("message")} {json.dumps(extra)}'[:240]))
    evs = sorted((e for e in events if start <= e["last"] and e["first"] <= end), key=lambda e: e["last"],
                 reverse=True)[:max_events]
    for e in evs:
        items.append(Evidence("raw_event", service_of(e["object_name"]) or e["object_name"], e["first"],
                              f'{e["type"]} {e["reason"]} {e["object_kind"]}/{e["object_name"]} '
                              f'x{e["count"]}: {e["message"]}'[:240]))
    return items


def raw_graph(items: list[Evidence], impacted: dict[str, float], start: float, end: float) -> EvidenceGraph:
    g = EvidenceGraph(start, end, min(impacted.values(), default=end), items=list(items), anomalous=dict(impacted))
    g.items.sort(key=lambda e: e.ts)
    for i, e in enumerate(g.items, 1):
        e.id = f"L-{i:03d}"
    return g


def render_raw(g: EvidenceGraph) -> str:
    lines = ["Services: " + ", ".join(DEPENDS_ON), "", "Recent log lines and events (oldest first):"]
    lines += [f"  {e.id} {iso(e.ts)[11:19]} {e.summary}" for e in g.items]
    return "\n".join(lines)


def llm_only(g: EvidenceGraph, model: str = MODEL, timeout: float = 180) -> dict:
    r = httpx.post(f"{OLLAMA_URL}/api/chat", timeout=timeout, json={
        "model": model, "stream": False, "format": _schema(),
        "options": {"temperature": 0, "num_ctx": 8192},
        "messages": [{"role": "system", "content": LLM_ONLY_SYSTEM}, {"role": "user", "content": render_raw(g)}]})
    r.raise_for_status()
    d = json.loads(r.json()["message"]["content"])
    lid = re.compile(r"L-\d{3}")
    for c in d.get("claims") or []:
        c["evidence"] = list(dict.fromkeys(sum((lid.findall(str(x)) or [x] for x in c.get("evidence") or []), [])))
    return d
