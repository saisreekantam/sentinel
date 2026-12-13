"""Deterministic evidence verifier for an LLM diagnosis (PROJECT.md §5.5).

Checks, against the evidence graph — never against the LLM's own words:
  schema        root cause is a known component; claims cite evidence IDs;
                the action is on the whitelist and targets the root cause
  existence     every cited ID exists; a claim is *supported* only if all its
                citations exist and at least one is about the root cause or a
                service that depends on it
  temporal      the earliest cited evidence on the root cause is not later
                than the first symptoms of the other impacted services
                (one detector window of slack)
  dependency    every impacted service depends (transitively) on the root cause
  coverage      every impacted service is covered by a supported claim
  action        the proposed action is grounded in evidence on the root cause:
                rollback ← a deploy / config_change / rollout_health item;
                scale    ← the root was scaled to zero, or it is saturated
                           (cpu / latency / not-ready anomaly);
                restart  ← pod-level evidence (terminations, events, anomaly);
                none     ← always allowed

VERIFIED: every check passes and every claim is supported.
REJECTED: the root cause is unknown / not upstream of the impact, or fewer
          than half the claims are supported.
PARTIAL:  anything in between (shown with warnings).
Evidence support rate = supported claims / all claims (headline metric).
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field

from .evidence import EvidenceGraph
from .topology import NODES, depends_on

ACTIONS = {"rollback", "restart", "scale", "none"}
SLACK_S = 60
SATURATION = {"cpu_cores", "cpu_per_req", "log_p95_ms", "not_ready"}
ACTION_RULES = {
    "rollback": "rollback needs a recent deploy, config change or failed rollout of it",
    "scale": "scale needs it scaled to zero or saturated (cpu / latency / not-ready)",
    "restart": "restart needs pod-level evidence (terminations, k8s events, metric anomaly)",
}


def action_grounds(atype: str, root: str | None, g: EvidenceGraph) -> list[str]:
    """IDs of evidence on the root cause that justify the action type."""
    own = g.for_service(root) if root else []
    if atype == "rollback":
        return [e.id for e in own if e.type in ("deploy", "config_change", "rollout_health")]
    if atype == "scale":
        return [e.id for e in own
                if (e.type == "k8s_event" and e.attrs.get("scaled_to_zero"))
                or (e.type == "metric_anomaly"
                    and {f.get("feature") for f in e.attrs.get("top_features", [])[:3]} & SATURATION)]
    if atype == "restart":
        return [e.id for e in own if e.type in ("pod_termination", "k8s_event", "metric_anomaly")]
    return []


@dataclass
class Verdict:
    status: str
    support_rate: float
    checks: dict[str, bool]
    failures: list[str] = field(default_factory=list)
    supported_claims: list[int] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


def verify(d: dict, g: EvidenceGraph) -> Verdict:
    failures: list[str] = []
    root = d.get("root_cause_service")
    claims = d.get("claims") or []
    impacted = sorted(g.anomalous) or sorted({e.service for e in g.items if e.type == "metric_anomaly"})

    # schema
    schema_ok = root in NODES and isinstance(claims, list) and len(claims) > 0
    if root not in NODES:
        failures.append(f"root cause '{root}' is not a component of the system")
    if not claims:
        failures.append("no claims")
    action = d.get("proposed_action") or {}
    if action.get("type", "none") not in ACTIONS:
        schema_ok = False
        failures.append(f"action '{action.get('type')}' is not allowed (allowed: {sorted(ACTIONS)})")
    elif action.get("type") not in (None, "none") and root and root not in str(action.get("target", "")):
        schema_ok = False
        failures.append(f"action targets '{action.get('target')}', not the root cause '{root}'")

    # existence (per claim)
    supported = []
    for i, c in enumerate(claims):
        ids = c.get("evidence") or []
        missing = [x for x in ids if g.get(x) is None]
        if not ids:
            failures.append(f"claim {i + 1} cites no evidence")
            continue
        if missing:
            failures.append(f"claim {i + 1} cites unknown evidence {missing}")
            continue
        relevant = [x for x in ids if root in NODES and depends_on(g.get(x).service, root)]
        if not relevant:
            failures.append(f"claim {i + 1}: none of {ids} is about {root} or a service depending on it")
            continue
        supported.append(i)
    existence_ok = len(supported) == len(claims) and bool(claims)

    # dependency path
    dep_ok = root in NODES and all(depends_on(s, root) for s in impacted)
    if root in NODES and not dep_ok:
        bad = [s for s in impacted if not depends_on(s, root)]
        failures.append(f"{bad} do not depend on {root}, so it can't explain them")

    # temporal order
    temporal_ok = True
    cited_on_root = [g.get(x) for i in supported for x in claims[i]["evidence"]
                     if g.get(x) and g.get(x).service == root]
    if cited_on_root:
        t_cause = min(e.ts for e in cited_on_root)
        early = [s for s in impacted if s != root and g.anomalous.get(s, float("inf")) < t_cause - SLACK_S]
        if early:
            temporal_ok = False
            failures.append(f"{early} were anomalous before the cited cause on {root}")
    else:
        temporal_ok = False
        failures.append(f"no supported claim cites evidence on {root} itself")

    # coverage
    covered = set()
    for i in supported:
        c = claims[i]
        covered |= {g.get(x).service for x in c["evidence"]}
        covered |= {s for s in impacted if s in c.get("text", "")}
    missing_cov = [s for s in impacted if s not in covered]
    coverage_ok = not missing_cov
    if missing_cov:
        failures.append(f"impacted services not explained by any supported claim: {missing_cov}")

    # action grounding
    # (if the action cites evidence, at least one citation must be a grounding item)
    atype = action.get("type", "none")
    action_ok = True
    if atype in ACTION_RULES:
        grounds = action_grounds(atype, root, g)
        cited = action.get("evidence")
        if not grounds:
            action_ok = False
            failures.append(f"action '{atype}' is not supported by any evidence on {root}: {ACTION_RULES[atype]}")
        elif cited and not set(cited) & set(grounds):
            action_ok = False
            failures.append(f"action '{atype}' cites {cited}, but only {grounds} justify it")

    rate = round(len(supported) / len(claims), 3) if claims else 0.0
    checks = {"schema": schema_ok, "existence": existence_ok, "temporal": temporal_ok,
              "dependency": dep_ok, "coverage": coverage_ok, "action": action_ok}
    if all(checks.values()):
        status = "VERIFIED"
    elif root not in NODES or not dep_ok or rate < 0.5:
        status = "REJECTED"
    else:
        status = "PARTIAL"
    return Verdict(status, rate, checks, failures, supported)
