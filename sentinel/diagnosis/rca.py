"""Root-cause ranker: personalised PageRank over the dependency graph.

Explainable by construction (PROJECT.md §5.3), no ML:
  1. severity(s): detector peak score for app services; for Postgres/Redis,
     which have no request metrics, direct evidence (events, terminations,
     logs from other services naming them as the failing dependency).
  2. A random walk starts at anomalous services (in proportion to severity)
     and moves caller → callee, preferring anomalous callees. Blame therefore
     drains from symptoms toward the dependency that explains them, and stays
     on a service whose own dependencies look healthy.
  3. final = PageRank × (1 + severity) × change boost × onset bonus.
     A deploy/config change on the service shortly before onset, or a rollout
     whose new pods aren't ready, multiplies the score; so does being the
     first service to go anomalous.
Each candidate carries its score breakdown for the UI and the LLM.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass

import numpy as np

from .evidence import EvidenceGraph
from .topology import DEPENDS_ON, INFRA, NODES

DAMPING = 0.85
CHANGE_WINDOW_S = 900


@dataclass
class Candidate:
    service: str
    score: float
    pagerank: float
    severity: float
    change_boost: float
    onset_bonus: float
    evidence: list[str]

    def to_dict(self) -> dict:
        return asdict(self)


def severities(g: EvidenceGraph) -> dict[str, float]:
    sev = {n: 0.0 for n in NODES}
    for e in g.items:
        if e.type == "metric_anomaly":
            sev[e.service] = max(sev[e.service], float(e.attrs.get("peak_score") or 0))
    for e in g.items:
        if e.service in INFRA and e.type in ("k8s_event", "pod_termination", "rollout_health"):
            sev[e.service] = max(sev[e.service], 2.0)
        target = e.attrs.get("target_service") if e.type == "log_pattern" else None
        if target in INFRA:
            # Another service reports this dependency failing: indirect but strong.
            sev[target] = max(sev[target], 1.5)
    return sev


def personalised_pagerank(sev: dict[str, float]) -> dict[str, float]:
    idx = {n: i for i, n in enumerate(NODES)}
    n = len(NODES)
    p = np.array([sev[x] for x in NODES], float)
    if p.sum() == 0:
        p = np.ones(n)
    p /= p.sum()
    T = np.zeros((n, n))  # T[i, j]: probability of stepping from i to j
    for u in NODES:
        w = {u: sev[u] + 0.05}  # stay: the service may be the cause itself
        for v in DEPENDS_ON[u]:
            w[v] = 0.05 + sev[v]  # move toward dependencies, mostly anomalous ones
        total = sum(w.values())
        for v, x in w.items():
            T[idx[u], idx[v]] = x / total
    r = p.copy()
    for _ in range(100):
        r_next = (1 - DAMPING) * p + DAMPING * (r @ T)
        if np.abs(r_next - r).sum() < 1e-10:
            break
        r = r_next
    return {x: float(r[idx[x]]) for x in NODES}


def rank(g: EvidenceGraph, k: int = 5) -> list[Candidate]:
    sev = severities(g)
    pr = personalised_pagerank(sev)
    first_service = min(g.anomalous, key=g.anomalous.get) if g.anomalous else None
    cands = []
    for s in NODES:
        if sev[s] == 0 and pr[s] < 0.05:
            continue
        ev = g.for_service(s)
        boost = 1.0
        for e in ev:
            recent = g.onset - CHANGE_WINDOW_S <= e.ts <= g.onset + 120
            if e.type in ("deploy", "config_change") and recent:
                boost = max(boost, 2.0)
            if e.type == "rollout_health":
                boost = max(boost, 2.5)
        onset = 1.2 if s == first_service else 1.0
        cands.append(Candidate(s, pr[s] * (1 + sev[s]) * boost * onset, round(pr[s], 4),
                               round(sev[s], 3), boost, onset, [e.id for e in ev]))
    total = sum(c.score for c in cands) or 1.0
    for c in cands:
        c.score = round(c.score / total, 4)
    return sorted(cands, key=lambda c: -c.score)[:k]
