"""Kubernetes access for the remediation loop.

Two identities:
  * reads (state, capacity, rollout progress) use the operator's kube context;
  * every write, dry-run or real, is sent *as* the sentinel-remediator
    ServiceAccount (impersonation), so RBAC and the Kyverno guardrails judge
    exactly the request Sentinel would make in-cluster.

An operation is plain data, so plans can be stored, shown and approved later:
  {"kind": "deployment" | "hpa", "name": ..., "body": ...}
A list body is sent as a JSON patch, a dict body as a strategic merge patch
(the client picks the content type from the body).
"""

from __future__ import annotations

import json
from dataclasses import dataclass

NAMESPACE = "shop"
REMEDIATOR = "system:serviceaccount:sentinel:sentinel-remediator"
INCIDENT_ANNOTATION = "sentinel.io/incident"


@dataclass
class ApplyResult:
    ok: bool
    category: str = ""        # "" | rbac | policy | invalid | api
    message: str = ""


def classify(status: int, message: str) -> str:
    m = message.lower()
    if "admission webhook" in m or "kyverno" in m or "blocked due to" in m or "policy" in m:
        return "policy"
    if status == 403:
        return "rbac"
    if status in (400, 409, 422):
        return "invalid"
    return "api"


def _quantity(q: str | None) -> float:
    """CPU in cores / memory in bytes from a Kubernetes quantity string."""
    if not q:
        return 0.0
    q = str(q)
    units = {"m": 1e-3, "Ki": 2**10, "Mi": 2**20, "Gi": 2**30, "Ti": 2**40,
             "k": 1e3, "M": 1e6, "G": 1e9, "T": 1e12}
    for u in sorted(units, key=len, reverse=True):
        if q.endswith(u):
            return float(q[: -len(u)]) * units[u]
    return float(q)


def pod_requests(template: dict) -> dict[str, float]:
    """Effective requests of one pod: max(sum of containers, largest init container)."""
    spec = template.get("spec", {})

    def req(c, r):
        return _quantity(((c.get("resources") or {}).get("requests") or {}).get(r))

    out = {}
    for r in ("cpu", "memory"):
        main = sum(req(c, r) for c in spec.get("containers", []))
        init = max([req(c, r) for c in spec.get("initContainers", []) or []] or [0.0])
        out[r] = max(main, init)
    return out


class Kube:
    """Thin wrapper over the official client; FakeKube in the tests mirrors it."""

    def __init__(self, context: str = "sentinel"):
        from kubernetes import client, config

        config.load_kube_config(context=context)
        self._client = client
        self.api = client.ApiClient()
        self.apps = client.AppsV1Api(self.api)
        self.core = client.CoreV1Api(self.api)
        self.hpas = client.AutoscalingV2Api(self.api)
        # Separate ApiClient for the remediator identity.
        cfg = client.Configuration.get_default_copy()
        as_sa = client.ApiClient(cfg, header_name="Impersonate-User", header_value=REMEDIATOR)
        self.as_apps = client.AppsV1Api(as_sa)
        self.as_hpas = client.AutoscalingV2Api(as_sa)

    def _dict(self, obj) -> dict:
        return self.api.sanitize_for_serialization(obj)

    # --- reads ----------------------------------------------------------------
    def deployment(self, name: str) -> dict | None:
        try:
            return self._dict(self.apps.read_namespaced_deployment(name, NAMESPACE))
        except self._client.ApiException as e:
            if e.status == 404:
                return None
            raise

    def replicasets(self, name: str) -> list[dict]:
        rs = self.apps.list_namespaced_replica_set(NAMESPACE, label_selector=f"app={name}").items
        return [self._dict(r) for r in rs]

    def hpa(self, name: str) -> dict | None:
        try:
            return self._dict(self.hpas.read_namespaced_horizontal_pod_autoscaler(name, NAMESPACE))
        except self._client.ApiException as e:
            if e.status == 404:
                return None
            raise

    def free_capacity(self) -> dict[str, float]:
        """Allocatable minus requests of scheduled, unfinished pods, summed over nodes."""
        alloc = {"cpu": 0.0, "memory": 0.0}
        for n in self.core.list_node().items:
            for r in alloc:
                alloc[r] += _quantity(n.status.allocatable.get(r))
        for p in self.core.list_pod_for_all_namespaces().items:
            if p.status.phase in ("Succeeded", "Failed") or not p.spec.node_name:
                continue
            for r, v in pod_requests({"spec": self._dict(p.spec)}).items():
                alloc[r] -= v
        return alloc

    def rollout_done(self, name: str) -> tuple[bool, str]:
        d = self.deployment(name) or {}
        spec, st = d.get("spec", {}), d.get("status", {})
        want = spec.get("replicas", 0)
        if st.get("observedGeneration", 0) < d.get("metadata", {}).get("generation", 0):
            return False, "waiting for the controller to observe the change"
        for key in ("updatedReplicas", "availableReplicas"):
            if (st.get(key) or 0) < want:
                return False, f"{key} {st.get(key) or 0}/{want}"
        if (st.get("replicas") or 0) > want:
            return False, f"old replicas terminating ({st.get('replicas')}/{want})"
        return True, f"{want}/{want} updated and available"

    # --- writes (as the remediator) ------------------------------------------------
    def apply(self, op: dict, dry_run: bool) -> ApplyResult:
        kw = {"dry_run": "All"} if dry_run else {}
        body = op["body"]
        try:
            if op["kind"] == "deployment":
                self.as_apps.patch_namespaced_deployment(op["name"], NAMESPACE, body, **kw)
            elif op["kind"] == "hpa":
                self.as_hpas.patch_namespaced_horizontal_pod_autoscaler(op["name"], NAMESPACE, body, **kw)
            else:
                return ApplyResult(False, "invalid", f"unknown op kind {op['kind']}")
        except self._client.ApiException as e:
            try:
                msg = json.loads(e.body).get("message", e.reason)
            except (TypeError, ValueError):
                msg = str(e.reason)
            return ApplyResult(False, classify(e.status, msg), msg)
        return ApplyResult(True)
