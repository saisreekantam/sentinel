"""Planner: a verified diagnosis's proposed action → concrete, reversible operations.

  rollback  `kubectl rollout undo`: replace the pod template with the previous
            revision's (JSON patch, so env vars added by the bad revision go
            away too). Inverse: put the current template back.
  restart   `kubectl rollout restart`: bump a pod-template annotation.
            Nothing to undo (same spec, fresh pods).
  scale     HPA-managed Deployment: raise minReplicas (×1.5, at least +1),
            and maxReplicas if needed. Otherwise set spec.replicas (a
            Deployment scaled to 0 goes back to 1). Inverse: old values.

Every operation carries the sentinel.io/incident annotation (Kyverno
requires it, and it is the audit link from the object back to the incident).
Planning only reads the cluster; nothing is changed here.
"""

from __future__ import annotations

import copy
import math
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone

from .kube import INCIDENT_ANNOTATION

CEILING = 8   # same as the Kyverno replica ceiling; the planner never proposes more


@dataclass
class Plan:
    incident: str
    action: str                       # rollback | restart | scale
    target: str                       # deployment name
    description: str
    ops: list[dict]
    inverse: list[dict] | None        # None = cannot be reversed
    extra_pods: int = 1               # pods that must be scheduled while applying
    pod_requests: dict = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


class PlanError(Exception):
    """The action can't be turned into operations (reason is shown to the human)."""


def _ann(incident: str, action: str) -> dict:
    return {INCIDENT_ANNOTATION: incident, "sentinel.io/action": action}


def _escape(key: str) -> str:
    return key.replace("~", "~0").replace("/", "~1")


def _revision(obj: dict) -> int:
    return int((obj.get("metadata", {}).get("annotations") or {}).get("deployment.kubernetes.io/revision", 0))


def _clean_template(t: dict) -> dict:
    t = copy.deepcopy(t)
    (t.get("metadata", {}).get("labels") or {}).pop("pod-template-hash", None)
    return t


def _json_annotations(incident: str, action: str) -> list[dict]:
    return [{"op": "add", "path": f"/metadata/annotations/{_escape(k)}", "value": v}
            for k, v in _ann(incident, action).items()]


def plan_rollback(incident: str, dep: dict, replicasets: list[dict]) -> Plan:
    name = dep["metadata"]["name"]
    current = _revision(dep)
    older = sorted((rs for rs in replicasets if 0 < _revision(rs) < current), key=_revision)
    if not older:
        raise PlanError(f"{name} has no earlier revision to roll back to (current revision {current})")
    prev = older[-1]
    target_t = _clean_template(prev["spec"]["template"])
    current_t = _clean_template(dep["spec"]["template"])
    if target_t == current_t:
        raise PlanError(f"revision {_revision(prev)} of {name} has the same pod template as the current one")
    return Plan(
        incident, "rollback", name,
        f"roll back deployment/{name} from revision {current} to revision {_revision(prev)}",
        ops=[{"kind": "deployment", "name": name,
              "body": _json_annotations(incident, "rollback")
              + [{"op": "replace", "path": "/spec/template", "value": target_t}]}],
        inverse=[{"kind": "deployment", "name": name,
                  "body": _json_annotations(incident, "undo-rollback")
                  + [{"op": "replace", "path": "/spec/template", "value": current_t}]}],
        notes=[f"previous revision {_revision(prev)} created {prev['metadata'].get('creationTimestamp')}"])


def plan_restart(incident: str, dep: dict, now: datetime | None = None) -> Plan:
    name = dep["metadata"]["name"]
    stamp = (now or datetime.now(timezone.utc)).isoformat(timespec="seconds")
    return Plan(
        incident, "restart", name, f"rolling restart of deployment/{name}",
        ops=[{"kind": "deployment", "name": name,
              "body": {"metadata": {"annotations": _ann(incident, "restart")},
                       "spec": {"template": {"metadata": {"annotations": {
                           "kubectl.kubernetes.io/restartedAt": stamp}}}}}}],
        inverse=[],   # nothing to undo
        notes=["a restart changes no configuration, so it has no inverse"])


def plan_scale(incident: str, dep: dict, hpa: dict | None) -> Plan:
    name = dep["metadata"]["name"]
    current = int(dep.get("spec", {}).get("replicas") or 0)
    if hpa:
        old_min = int(hpa["spec"].get("minReplicas") or 1)
        old_max = int(hpa["spec"]["maxReplicas"])
        new_min = max(old_min + 1, math.ceil(max(current, old_min) * 1.5))
        new_max = max(old_max, new_min)
        notes = []
        if new_min > CEILING:
            new_min, new_max = CEILING, max(old_max, CEILING)
            notes.append(f"capped at the replica ceiling {CEILING}")
        if new_min <= old_min:
            raise PlanError(f"{name} is already at the replica ceiling ({old_min})")
        return Plan(
            incident, "scale", name,
            f"raise hpa/{name} minReplicas {old_min}→{new_min} (max {old_max}→{new_max})",
            ops=[{"kind": "hpa", "name": name,
                  "body": {"metadata": {"annotations": _ann(incident, "scale")},
                           "spec": {"minReplicas": new_min, "maxReplicas": new_max}}}],
            inverse=[{"kind": "hpa", "name": name,
                      "body": {"metadata": {"annotations": _ann(incident, "undo-scale")},
                               "spec": {"minReplicas": old_min, "maxReplicas": old_max}}}],
            extra_pods=max(new_min - current, 0), notes=notes)
    target = 1 if current == 0 else min(CEILING, current * 2)
    if target <= current:
        raise PlanError(f"{name} is already at the replica ceiling ({current})")
    return Plan(
        incident, "scale", name, f"scale deployment/{name} {current}→{target} replicas",
        ops=[{"kind": "deployment", "name": name,
              "body": {"metadata": {"annotations": _ann(incident, "scale")}, "spec": {"replicas": target}}}],
        inverse=[{"kind": "deployment", "name": name,
                  "body": {"metadata": {"annotations": _ann(incident, "undo-scale")}, "spec": {"replicas": current}}}],
        extra_pods=target - current)


def plan(incident: str, action: dict, kube) -> Plan:
    """action: the diagnosis's proposed_action {type, target: "deploy/<name>"}."""
    from .kube import pod_requests

    atype = action.get("type")
    name = str(action.get("target", "")).split("/")[-1]
    dep = kube.deployment(name)
    if dep is None:
        raise PlanError(f"deployment/{name} not found (only Deployments are remediated)")
    if atype == "rollback":
        p = plan_rollback(incident, dep, kube.replicasets(name))
    elif atype == "restart":
        p = plan_restart(incident, dep)
    elif atype == "scale":
        p = plan_scale(incident, dep, kube.hpa(name))
    else:
        raise PlanError(f"action '{atype}' is not executable")
    p.pod_requests = pod_requests(dep["spec"]["template"])
    return p
