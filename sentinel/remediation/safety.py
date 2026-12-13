"""Pre-flight safety check (PROJECT.md §5.6). Runs before approval; any failure blocks.

  diagnosis       only a VERIFIED diagnosis may lead to an action
  dry_run         the API server accepts every operation (server-side dry run)
  policy          ...as the sentinel-remediator: RBAC and the Kyverno
                  guardrails (data tier human-only, replica ceiling, incident
                  annotation) — the same admission chain a real apply meets
  capacity        the extra pods fit the nodes' free CPU and memory
  reversibility   the plan records an inverse (restart: nothing to undo)
  cooldown        no automated change to the same target in the last N minutes
                  (stops remediation loops / flapping)
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field

COOLDOWN_S = 900


@dataclass
class SafetyReport:
    passed: bool
    checks: dict[str, bool]
    reasons: list[str] = field(default_factory=list)
    dry_run: list[dict] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


def check(plan, diagnosis_status: str, kube, last_action_at: float | None, now: float) -> SafetyReport:
    checks, reasons, dry = {}, [], []

    checks["diagnosis"] = diagnosis_status == "VERIFIED"
    if not checks["diagnosis"]:
        reasons.append(f"diagnosis is {diagnosis_status}, not VERIFIED")

    api_ok = policy_ok = True
    for op in plan.ops:
        r = kube.apply(op, dry_run=True)
        dry.append({"kind": op["kind"], "name": op["name"], "ok": r.ok,
                    "category": r.category, "message": r.message})
        if not r.ok:
            if r.category in ("policy", "rbac"):
                policy_ok = False
                reasons.append(f"{r.category} denied {op['kind']}/{op['name']}: {r.message}")
            else:
                api_ok = False
                reasons.append(f"API server rejected {op['kind']}/{op['name']}: {r.message}")
    checks["dry_run"], checks["policy"] = api_ok, policy_ok

    free = kube.free_capacity()
    need = {r: plan.extra_pods * plan.pod_requests.get(r, 0.0) for r in ("cpu", "memory")}
    checks["capacity"] = all(need[r] <= free.get(r, 0.0) for r in need)
    if not checks["capacity"]:
        reasons.append(f"not enough free capacity for {plan.extra_pods} pod(s): need cpu {need['cpu']:.2f}, "
                       f"mem {need['memory'] / 2**20:.0f}Mi; free cpu {free.get('cpu', 0):.2f}, "
                       f"mem {free.get('memory', 0) / 2**20:.0f}Mi")

    checks["reversibility"] = plan.inverse is not None
    if not checks["reversibility"]:
        reasons.append("no recorded inverse for this action")

    checks["cooldown"] = last_action_at is None or now - last_action_at >= COOLDOWN_S
    if not checks["cooldown"]:
        reasons.append(f"{plan.target} was changed by Sentinel {int(now - last_action_at)} s ago "
                       f"(cooldown {COOLDOWN_S} s)")

    return SafetyReport(all(checks.values()), checks, reasons, dry)
