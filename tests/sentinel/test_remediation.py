import copy

import pytest

from sentinel.remediation import planner, safety
from sentinel.remediation.engine import Remediator
from sentinel.remediation.kube import ApplyResult, INCIDENT_ANNOTATION, _quantity, classify, pod_requests
from sentinel.remediation.recovery import health, verify_recovery
from sentinel.remediation.store import MemoryStore

T0 = 1_765_000_000.0


def template(env_pool="10", image="saivenkat1507/sentinel-orders:abc", hash_="h1"):
    return {"metadata": {"labels": {"app": "orders", "pod-template-hash": hash_}},
            "spec": {"containers": [{"name": "orders", "image": image,
                                     "env": [{"name": "DB_POOL_SIZE", "value": env_pool}],
                                     "resources": {"requests": {"cpu": "100m", "memory": "128Mi"}}}],
                     "initContainers": [{"name": "vault-agent-init",
                                         "resources": {"requests": {"cpu": "25m", "memory": "32Mi"}}}]}}


def deployment(name, replicas=2, rev=2, tmpl=None, tier="app"):
    return {"metadata": {"name": name, "generation": 3, "labels": {"tier": tier},
                         "annotations": {"deployment.kubernetes.io/revision": str(rev)}},
            "spec": {"replicas": replicas, "template": tmpl or template()},
            "status": {"observedGeneration": 3, "replicas": replicas, "updatedReplicas": replicas,
                       "availableReplicas": replicas}}


def rs(rev, tmpl):
    return {"metadata": {"annotations": {"deployment.kubernetes.io/revision": str(rev)},
                         "creationTimestamp": "2026-12-12T10:00:00Z"},
            "spec": {"template": tmpl}}


class FakeKube:
    """In-memory cluster that enforces the same guardrails as Kyverno + RBAC."""

    def __init__(self, free_cpu=2.0, free_mem=2 * 2**30):
        good, bad = template("10", hash_="h1"), template("1", hash_="h2")
        self.deps = {"orders": deployment("orders", tmpl=bad),
                     "payments": deployment("payments", rev=1),
                     "redis": deployment("redis", replicas=0, rev=1, tier="data")}
        self.rs = {"orders": [rs(1, good), rs(2, bad)], "payments": [rs(1, template())], "redis": []}
        self.hpas = {"orders": {"spec": {"minReplicas": 2, "maxReplicas": 6}},
                     "payments": {"spec": {"minReplicas": 2, "maxReplicas": 5}}}
        self.free = {"cpu": free_cpu, "memory": free_mem}
        self.applied: list[dict] = []

    def deployment(self, name):
        return copy.deepcopy(self.deps.get(name))

    def replicasets(self, name):
        return copy.deepcopy(self.rs.get(name, []))

    def hpa(self, name):
        return copy.deepcopy(self.hpas.get(name))

    def free_capacity(self):
        return dict(self.free)

    def rollout_done(self, name):
        return True, "done"

    def apply(self, op, dry_run):
        dep = self.deps.get(op["name"])
        if dep and dep["metadata"]["labels"].get("tier") == "data":
            return ApplyResult(False, "policy", "admission webhook denied: Sentinel may not modify data-tier workloads")
        body = op["body"]
        ann = (body.get("metadata", {}).get("annotations", {}) if isinstance(body, dict)
               else {o["path"].split("/")[-1].replace("~1", "/"): o["value"] for o in body
                     if o["path"].startswith("/metadata/annotations/")})
        if INCIDENT_ANNOTATION not in ann:
            return ApplyResult(False, "policy", "admission webhook denied: missing sentinel.io/incident")
        spec = body.get("spec", {}) if isinstance(body, dict) else {}
        if max(spec.get("replicas", 0), spec.get("minReplicas", 0), spec.get("maxReplicas", 0)) > 8:
            return ApplyResult(False, "policy", "admission webhook denied: replica ceiling")
        if not dry_run:
            self.applied.append(op)
            if op["kind"] == "deployment" and isinstance(body, list):
                for o in body:
                    if o["path"] == "/spec/template":
                        dep["spec"]["template"] = copy.deepcopy(o["value"])
            elif op["kind"] == "hpa":
                self.hpas[op["name"]]["spec"].update(spec)
        return ApplyResult(True)


class Clock:
    def __init__(self, t=T0):
        self.t = t

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


class Signals:
    """Unhealthy (errors on orders) until `fix_at`, healthy after; optional relapse."""

    def __init__(self, fix_at, relapse_at=None):
        self.fix_at, self.relapse_at = fix_at, relapse_at

    def baseline(self, onset):
        return {s: {"req_rate": 3.0, "err_rate": 0.0, "p95_s": 0.05, "not_ready": 0} for s in ("orders", "frontend")}

    def at(self, t):
        bad = t < self.fix_at or (self.relapse_at is not None and t >= self.relapse_at)
        err = 1.0 if bad else 0.0
        return {s: {"req_rate": 3.0, "err_rate": err, "p95_s": 0.06, "not_ready": 0} for s in ("orders", "frontend")}


def diagnosis(action="rollback", target="orders", status="VERIFIED", event="AN-1"):
    return {"event_id": event, "source": "llm",
            "diagnosis": {"root_cause_service": target, "hypothesis": "x", "claims": [],
                          "proposed_action": {"type": action, "target": f"deploy/{target}", "reason": "x"}},
            "verdict": {"status": status, "support_rate": 1.0},
            "evidence": {"onset": "2025-12-06T05:46:40+00:00",
                         "anomalous_services": {"orders": "x", "frontend": "y"}}}


def engine(kube=None, signals=None, clock=None):
    clock = clock or Clock()
    kube, store = kube or FakeKube(), MemoryStore()
    return Remediator(kube, store, signals or Signals(T0 + 60), clock=clock, sleep=clock.sleep,
                      recovery_kw={"observe_s": 180, "deadline_s": 600, "poll_s": 15}), kube, store, clock


# --- units ---------------------------------------------------------------------------

def test_quantities_and_pod_requests():
    assert _quantity("100m") == pytest.approx(0.1) and _quantity("128Mi") == 128 * 2**20 and _quantity("2") == 2
    assert pod_requests(template()) == {"cpu": pytest.approx(0.1), "memory": 128 * 2**20}
    assert classify(400, "admission webhook \"validate.kyverno.svc\" denied") == "policy"
    assert classify(403, "forbidden: cannot patch") == "rbac"


def test_rollback_plan_restores_previous_template_exactly():
    k = FakeKube()
    p = planner.plan("AN-1", {"type": "rollback", "target": "deploy/orders"}, k)
    replace = [o for o in p.ops[0]["body"] if o["path"] == "/spec/template"][0]["value"]
    assert replace["spec"]["containers"][0]["env"] == [{"name": "DB_POOL_SIZE", "value": "10"}]
    assert "pod-template-hash" not in replace["metadata"]["labels"]
    undo = [o for o in p.inverse[0]["body"] if o["path"] == "/spec/template"][0]["value"]
    assert undo["spec"]["containers"][0]["env"][0]["value"] == "1"
    assert {"op": "add", "path": "/metadata/annotations/sentinel.io~1incident", "value": "AN-1"} in p.ops[0]["body"]


def test_rollback_without_history_cannot_be_planned():
    with pytest.raises(planner.PlanError, match="no earlier revision"):
        planner.plan("AN-1", {"type": "rollback", "target": "deploy/payments"}, FakeKube())


def test_scale_plan_uses_hpa_and_respects_ceiling():
    k = FakeKube()
    p = planner.plan("AN-1", {"type": "scale", "target": "deploy/orders"}, k)
    assert p.ops[0]["kind"] == "hpa" and p.ops[0]["body"]["spec"] == {"minReplicas": 3, "maxReplicas": 6}
    assert p.inverse[0]["body"]["spec"] == {"minReplicas": 2, "maxReplicas": 6} and p.extra_pods == 1
    k.hpas["orders"]["spec"] = {"minReplicas": 7, "maxReplicas": 8}
    k.deps["orders"]["spec"]["replicas"] = 7
    p = planner.plan("AN-1", {"type": "scale", "target": "deploy/orders"}, k)
    assert p.ops[0]["body"]["spec"]["minReplicas"] == 8
    k.hpas["orders"]["spec"]["minReplicas"] = 8
    with pytest.raises(planner.PlanError, match="ceiling"):
        planner.plan("AN-1", {"type": "scale", "target": "deploy/orders"}, k)


def test_health_thresholds():
    base = {"req_rate": 3, "err_rate": 0.0, "p95_s": 0.05, "not_ready": 0}
    assert health({"req_rate": 3, "err_rate": 0.03, "p95_s": 0.1}, base)[0]          # ratio 0.01, +50 ms: ok
    assert not health({"req_rate": 3, "err_rate": 0.3, "p95_s": 0.05}, base)[0]
    assert not health({"req_rate": 3, "err_rate": 0, "p95_s": 0.6}, base)[0]
    assert not health({"req_rate": 3, "err_rate": 0, "p95_s": 0.05, "not_ready": 1}, base)[0]
    assert health({"req_rate": 0, "p95_s": float("nan")}, base)[0]                   # no traffic


def test_recovery_needs_a_sustained_healthy_streak():
    c = Clock()
    sig = Signals(fix_at=T0 + 60, relapse_at=T0 + 120)   # brief recovery, then relapse
    r = verify_recovery(sig, ["orders"], sig.baseline(0), T0, clock=c, sleep=c.sleep,
                        observe_s=180, deadline_s=600, poll_s=15)
    assert not r.recovered and "not recovered" in r.reason
    c = Clock()
    sig = Signals(fix_at=T0 + 60)
    r = verify_recovery(sig, ["orders", "frontend"], sig.baseline(0), T0, clock=c, sleep=c.sleep,
                        observe_s=180, deadline_s=600, poll_s=15)
    assert r.recovered and r.seconds == 60


# --- safety ----------------------------------------------------------------------------

def test_data_tier_is_blocked_by_policy_and_escalated():
    eng, k, store, _ = engine()
    doc = eng.propose(diagnosis("scale", "redis"), auto_approve=True)
    assert doc["status"] == "blocked" and not doc["safety"]["checks"]["policy"]
    assert "data-tier" in doc["safety"]["reasons"][0] and k.applied == []


@pytest.mark.parametrize("setup,check", [
    (lambda k: None, "diagnosis"),
    (lambda k: k.free.update(cpu=0.01), "capacity"),
])
def test_safety_blocks(setup, check):
    eng, k, store, _ = engine()
    setup(k)
    status = "PARTIAL" if check == "diagnosis" else "VERIFIED"
    doc = eng.propose(diagnosis("scale", "orders", status=status), auto_approve=True)
    assert doc["status"] == "blocked" and not doc["safety"]["checks"][check] and k.applied == []


def test_cooldown_blocks_a_second_change_to_the_same_target():
    eng, k, store, clock = engine()
    assert eng.propose(diagnosis("rollback", "orders", event="AN-1"), auto_approve=True)["status"] == "resolved"
    doc = eng.propose(diagnosis("scale", "orders", event="AN-2"), auto_approve=True)
    assert doc["status"] == "blocked" and not doc["safety"]["checks"]["cooldown"]
    clock.t += safety.COOLDOWN_S
    assert eng.propose(diagnosis("scale", "orders", event="AN-3"))["status"] == "awaiting_approval"


def test_no_action_escalates():
    eng, k, _, _ = engine()
    doc = eng.propose(diagnosis("none", "payments"))
    assert doc["status"] == "escalated" and "plan" not in doc


# --- full loop ---------------------------------------------------------------------------

def test_manual_approval_then_execute_and_resolve():
    eng, k, store, clock = engine(signals=Signals(fix_at=T0 + 90))
    doc = eng.propose(diagnosis("rollback", "orders"))
    assert doc["status"] == "awaiting_approval" and k.applied == []
    doc = eng.approve("AN-1", "sai")
    assert doc["status"] == "resolved" and len(k.applied) == 1
    assert k.deps["orders"]["spec"]["template"]["spec"]["containers"][0]["env"][0]["value"] == "10"
    stages = [t["stage"] for t in doc["timeline"]]
    assert stages == ["diagnosed", "planned", "awaiting_approval", "approved", "executing",
                      "rolled_out", "verifying", "resolved"]
    with pytest.raises(ValueError):
        eng.approve("AN-1", "sai")


def test_reject():
    eng, k, store, _ = engine()
    eng.propose(diagnosis("rollback", "orders"))
    assert eng.reject("AN-1", "sai", "maintenance window")["status"] == "rejected" and k.applied == []


def test_failed_recovery_undoes_the_change():
    eng, k, store, _ = engine(signals=Signals(fix_at=float("inf")))
    doc = eng.propose(diagnosis("rollback", "orders"), auto_approve=True)
    assert doc["status"] == "rolled_back" and len(k.applied) == 2
    # the undo put the bad revision back, exactly as it was
    assert k.deps["orders"]["spec"]["template"]["spec"]["containers"][0]["env"][0]["value"] == "1"
    assert not doc["recovery"]["recovered"]


def test_failed_restart_escalates_without_undo():
    eng, k, store, _ = engine(signals=Signals(fix_at=float("inf")))
    doc = eng.propose(diagnosis("restart", "orders"), auto_approve=True)
    assert doc["status"] == "escalated" and len(k.applied) == 1
