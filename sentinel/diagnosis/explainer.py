"""LLM explainer: ranked candidates + evidence → a cited diagnosis (strict JSON).

The model sees only the dependency graph, the ranker's candidates with their
score breakdowns, and the evidence items (ID, type, service, time, summary),
never raw log dumps. It runs locally through Ollama, so no data leaves the
machine and nothing costs money. Ollama's structured output (`format` = JSON
schema) constrains the reply to the schema below.
"""

from __future__ import annotations

import json
import os
import re

import httpx

from .evidence import EvidenceGraph, iso
from .rca import Candidate
from .topology import DEPENDS_ON

OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://localhost:11434")
MODEL = os.environ.get("SENTINEL_LLM", "llama3.1:8b")

EV_ID = {"type": "string", "pattern": "^EV-[0-9]{3}$"}
_ID = re.compile(r"EV-\d{3}")

SCHEMA = {
    "type": "object",
    "properties": {
        "root_cause_service": {"type": "string", "enum": list(DEPENDS_ON)},
        "hypothesis": {"type": "string"},
        "claims": {"type": "array", "minItems": 1, "items": {
            "type": "object",
            "properties": {"text": {"type": "string"},
                           "evidence": {"type": "array", "minItems": 1, "items": EV_ID}},
            "required": ["text", "evidence"]}},
        "proposed_action": {"type": "object", "properties": {
            "type": {"type": "string", "enum": ["rollback", "restart", "scale", "none"]},
            "target": {"type": "string"},
            "reason": {"type": "string"},
            "evidence": {"type": "array", "items": EV_ID}},
            "required": ["type", "target", "reason", "evidence"]},
    },
    "required": ["root_cause_service", "hypothesis", "claims", "proposed_action"],
}

SYSTEM = """You are an SRE diagnosing an incident in a Kubernetes microservice shop.
Rules:
- Use ONLY the evidence items given. Every claim must cite the IDs (EV-###) that support it.
- Never invent IDs, numbers, versions or events that are not in the evidence.
- The root cause must be a component that every impacted service depends on (see the dependency graph).
- The cause comes before its symptoms: check the times.
- Prefer the ranker's top candidate unless the evidence clearly points elsewhere; say why if you disagree.
- Make one claim per impacted service explaining how the root cause reaches it.
- proposed_action, targeted as "deploy/<root cause>", must be justified by evidence on the root cause:
  "rollback" ONLY if there is a deploy, config_change or rollout_health item for it;
  "scale" if it was scaled to 0 or is saturated (cpu, latency, not-ready);
  "restart" for crashing / stuck pods; otherwise "none" (a human investigates).
  Its "evidence" lists the IDs that justify the action; its reason states only what they say.
- Evidence lists contain bare IDs like "EV-004", nothing else.
Answer with JSON only."""


def render_prompt(g: EvidenceGraph, cands: list[Candidate], feedback: list[str] | None = None) -> str:
    lines = ["Dependency graph (caller -> callees):"]
    lines += [f"  {a} -> {', '.join(b) or '(none)'}" for a, b in DEPENDS_ON.items()]
    lines += ["", "Impacted services (first anomalous):"]
    lines += [f"  {s}: {iso(t)}" for s, t in sorted(g.anomalous.items(), key=lambda x: x[1])]
    if cands:
        lines += ["", "Ranked root-cause candidates (personalised PageRank; higher = more likely):"]
    for c in cands:
        lines.append(f"  {c.service}: score {c.score} (pagerank {c.pagerank}, severity {c.severity}, "
                     f"change boost x{c.change_boost}, first-anomalous bonus x{c.onset_bonus}); "
                     f"evidence {', '.join(c.evidence) or 'none'}")
    lines += ["", "Evidence:"]
    lines += [f"  {e.id} [{e.type}] {e.service} @ {iso(e.ts)[11:19]}: {e.summary}" for e in g.items]
    if feedback:
        lines += ["", "Your previous answer failed verification. Fix these problems:"]
        lines += [f"  - {f}" for f in feedback]
    return "\n".join(lines)


def explain(g: EvidenceGraph, cands: list[Candidate], feedback: list[str] | None = None,
            model: str = MODEL, timeout: float = 180) -> tuple[dict, str]:
    """Returns (diagnosis JSON, prompt)."""
    prompt = render_prompt(g, cands, feedback)
    r = httpx.post(f"{OLLAMA_URL}/api/chat", timeout=timeout, json={
        "model": model, "stream": False, "format": SCHEMA,
        "options": {"temperature": 0, "num_ctx": 8192},
        "messages": [{"role": "system", "content": SYSTEM}, {"role": "user", "content": prompt}]})
    r.raise_for_status()
    return normalise(json.loads(r.json()["message"]["content"])), prompt


def normalise(d: dict) -> dict:
    """Pull bare IDs out of citations like "EV-004 [log_pattern] ...". Any text
    that doesn't contain an ID is kept as-is so the verifier rejects it."""
    def ids(xs):
        out = []
        for x in xs or []:
            found = _ID.findall(str(x))
            out += found or [x]
        return list(dict.fromkeys(out))
    for c in d.get("claims") or []:
        c["evidence"] = ids(c.get("evidence"))
    if isinstance(d.get("proposed_action"), dict):
        d["proposed_action"]["evidence"] = ids(d["proposed_action"].get("evidence"))
    return d
