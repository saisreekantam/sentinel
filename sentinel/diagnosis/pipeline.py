"""detector event → evidence graph → ranker → LLM → verifier (→ retry → fallback).

    python -m sentinel.diagnosis.pipeline <anomaly event id>    # diagnose one event
"""

from __future__ import annotations

import argparse
import json
import time
from dataclasses import dataclass, field

import httpx

from . import evidence as ev
from .explainer import MODEL, explain
from .rca import Candidate, rank
from .verifier import action_grounds, verify


@dataclass
class Diagnosis:
    event_id: str
    graph: ev.EvidenceGraph
    candidates: list[Candidate]
    answer: dict
    verdict: dict
    source: str                       # llm | llm-retry | fallback
    attempts: list[dict] = field(default_factory=list)
    llm_model: str = MODEL
    seconds: float = 0.0

    def to_dict(self) -> dict:
        return {"event_id": self.event_id, "source": self.source, "llm_model": self.llm_model,
                "seconds": self.seconds, "diagnosis": self.answer, "verdict": self.verdict,
                "candidates": [c.to_dict() for c in self.candidates],
                "evidence": self.graph.to_dict(), "attempts": self.attempts}


def fallback(g: ev.EvidenceGraph, cands: list[Candidate]) -> dict:
    """Deterministic diagnosis from the ranker when the LLM can't be verified."""
    top = cands[0].service if cands else "unknown"
    own = g.for_service(top)
    claims = []
    if own:
        claims.append({"text": f"{top} shows: " + "; ".join(e.summary for e in own[:3]),
                       "evidence": [e.id for e in own[:3]]})
    for s in sorted(g.anomalous):
        if s != top:
            sym = [e for e in g.for_service(s) if e.type in ("metric_anomaly", "log_pattern")][:2]
            if sym:
                claims.append({"text": f"{s} is impacted through its dependency on {top}",
                               "evidence": [e.id for e in sym]})
    action = {"type": "none", "target": f"deploy/{top}", "reason": "no reversible change found",
              "evidence": []}
    rollback = action_grounds("rollback", top, g)
    zero = [e.id for e in own if e.type == "k8s_event" and e.attrs.get("scaled_to_zero")]
    if rollback:
        action = {"type": "rollback", "target": f"deploy/{top}", "reason": f"undo {rollback[-1]}",
                  "evidence": rollback[-1:]}
    elif zero:
        action = {"type": "scale", "target": f"deploy/{top}", "reason": f"restore replicas ({zero[0]})",
                  "evidence": zero[:1]}
    return {"root_cause_service": top, "hypothesis": f"ranker top candidate: {top}",
            "claims": claims, "proposed_action": action}


def _rank(v) -> tuple:
    return (v.status == "VERIFIED", v.support_rate, sum(v.checks.values()))


def diagnose(event: dict, sources, use_llm: bool = True, model: str = MODEL) -> Diagnosis:
    t0 = time.time()
    g = ev.build(event, sources)
    cands = rank(g)
    attempts, feedback, best = [], None, None
    if use_llm:
        # One retry with the verifier's failures as feedback if the first answer
        # isn't VERIFIED; keep the better of the two; fall back if both REJECTED.
        for source in ("llm", "llm-retry"):
            try:
                answer, _ = explain(g, cands, feedback, model=model)
            except (httpx.HTTPError, json.JSONDecodeError, KeyError) as e:
                attempts.append({"source": source, "error": repr(e)})
                break
            v = verify(answer, g)
            attempts.append({"source": source, "answer": answer, "verdict": v.to_dict()})
            if v.status != "REJECTED" and (best is None or _rank(v) > _rank(best[1])):
                best = (answer, v, source)
            if v.status == "VERIFIED":
                break
            feedback = v.failures
    if best and best[1].status != "VERIFIED":
        # The ranker's own answer competes too: never ship a PARTIAL LLM answer
        # when the evidence alone already gives a VERIFIED one.
        fb = fallback(g, cands)
        fv = verify(fb, g)
        if _rank(fv) > _rank(best[1]):
            best = (fb, fv, "fallback")
    if best:
        answer, v, source = best
        return Diagnosis(event["event_id"], g, cands, answer, v.to_dict(), source,
                         attempts, model, round(time.time() - t0, 1))
    answer = fallback(g, cands)
    v = verify(answer, g)
    return Diagnosis(event["event_id"], g, cands, answer, v.to_dict(), "fallback",
                     attempts, model, round(time.time() - t0, 1))


def main() -> None:
    from benchmark.faults import Cluster  # noqa: F401  (kube config check)
    from ml.src.collect import port_forward
    from .sources import ClusterSources

    ap = argparse.ArgumentParser()
    ap.add_argument("event_id")
    ap.add_argument("--context", default="sentinel")
    ap.add_argument("--no-llm", action="store_true")
    a = ap.parse_args()
    with port_forward(a.context, "logging", "svc/elasticsearch", 9200) as es:
        event = httpx.get(f"{es}/sentinel-anomalies/_doc/{a.event_id}").json()["_source"]
        d = diagnose(event, ClusterSources(es, context=a.context), use_llm=not a.no_llm)
    print(json.dumps(d.to_dict(), indent=2, default=str))


if __name__ == "__main__":
    main()
