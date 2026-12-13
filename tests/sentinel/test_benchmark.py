import copy

from benchmark import report, runner
from benchmark.baselines import alert_component, alert_ranking, raw_graph
from benchmark.faults import FAULTS
from benchmark.scenarios import BY_ID, SCENARIOS
from sentinel.diagnosis.evidence import Evidence
from sentinel.diagnosis.topology import NODES
from sentinel.diagnosis.verifier import verify


def test_scenario_catalogue():
    assert len(SCENARIOS) == 12 and len(BY_ID) == 12
    for s in SCENARIOS:
        assert s.fault in FAULTS and s.root in NODES and s.fix <= {"rollback", "restart", "scale", "none"}


def test_alert_component_and_ranking():
    assert alert_component({"service": "orders"}) == "orders"
    assert alert_component({"pod": "payments-7d9f-abcde"}) == "payments"
    assert alert_component({"deployment": "redis"}) == "redis"
    assert alert_component({"alertname": "X"}) is None
    alerts = [{"component": "frontend", "seen_at": 10}, {"component": None, "seen_at": 11},
              {"component": "frontend", "seen_at": 12}, {"component": "orders", "seen_at": 20}]
    assert alert_ranking(alerts) == ["frontend", "orders"]


def test_llm_only_answers_are_verified_against_raw_lines():
    items = [Evidence("raw_log", "payments", 100, "payments ERROR injected fault"),
             Evidence("raw_log", "orders", 110, "orders ERROR downstream 500 from payments"),
             Evidence("raw_event", "payments", 90, "Normal ScalingReplicaSet Deployment/payments")]
    g = raw_graph(items, {"payments": 100, "orders": 110}, 0, 200)
    assert [e.id for e in g.items] == ["L-001", "L-002", "L-003"] and g.items[0].type == "raw_event"
    ok = {"root_cause_service": "payments", "hypothesis": "x",
          "claims": [{"text": "payments fails, so orders fails", "evidence": ["L-002", "L-003"]}],
          "proposed_action": {"type": "none", "target": "deploy/payments", "reason": "x"}}
    assert verify(ok, g).support_rate == 1.0
    made_up = {**ok, "claims": [{"text": "payments deploy v2 broke", "evidence": ["L-042"]}]}
    assert verify(made_up, g).support_rate == 0.0
    # raw lines never ground a rollback (no typed deploy evidence)
    rb = {**ok, "proposed_action": {"type": "rollback", "target": "deploy/payments", "reason": "x"}}
    assert not verify(rb, g).checks["action"]


class _Api:
    def __init__(self, k):
        self.k = k

    def patch_namespaced_deployment(self, name, ns, body):
        for op in body:
            self.k.deps[name]["spec"]["template"] = copy.deepcopy(op["value"])

    def patch_namespaced_deployment_scale(self, name, ns, body):
        self.k.deps[name]["spec"]["replicas"] = body["spec"]["replicas"]

    def patch_namespaced_horizontal_pod_autoscaler(self, name, ns, body):
        self.k.hpa_specs[name].update(body["spec"])


class _Kube:
    def __init__(self):
        t = {"metadata": {"labels": {"app": "orders"}}, "spec": {"containers": [{"name": "orders", "image": "a"}]}}
        self.deps = {"orders": {"spec": {"replicas": 2, "template": t}},
                     "redis": {"spec": {"replicas": 1, "template": {"metadata": {}, "spec": {}}}}}
        self.hpa_specs = {"orders": {"minReplicas": 2, "maxReplicas": 6}}
        self.apps = self.hpas = _Api(self)

    def deployment(self, n):
        return copy.deepcopy(self.deps.get(n))

    def hpa(self, n):
        return {"spec": dict(self.hpa_specs[n])} if n in self.hpa_specs else None


class _Hooks:
    def __init__(self):
        self.h = {"payments": {"latency_ms": 600}}

    def get_hooks(self, s):
        return self.h.get(s, {})

    def set_hooks(self, s, v):
        self.h[s] = v


def test_restore_undoes_faults_and_remediations():
    k = _Kube()
    state = {"deployments": {n: {"template": copy.deepcopy(d["spec"]["template"]), "replicas": d["spec"]["replicas"]}
                             for n, d in k.deps.items()},
             "hpas": {"orders": {"minReplicas": 2, "maxReplicas": 6}}}
    inj = type("I", (), {"k": _Hooks()})()
    # a fault changed the image, Sentinel raised the HPA, redis was scaled to 0, a hook is on
    k.deps["orders"]["spec"]["template"]["spec"]["containers"][0]["image"] = "b"
    k.deps["orders"]["spec"]["template"]["metadata"]["labels"]["pod-template-hash"] = "x"
    k.hpa_specs["orders"].update(minReplicas=3)
    k.deps["redis"]["spec"]["replicas"] = 0
    changed = runner.restore(k, inj, state)
    assert set(changed) == {"hooks/payments", "hpa/orders", "template/orders", "replicas/redis"}
    assert k.deps["orders"]["spec"]["template"]["spec"]["containers"][0]["image"] == "a"
    assert k.hpa_specs["orders"]["minReplicas"] == 2 and k.deps["redis"]["spec"]["replicas"] == 1
    assert runner.restore(k, inj, state) == []          # idempotent


def test_summaries():
    sc = BY_ID["S02"]
    d = runner.Bench._diag_summary({"root_cause_service": "orders"}, {"status": "VERIFIED", "support_rate": 1.0},
                                   "llm", 0, ["orders", "payments", "postgres"], sc)
    assert d["top1"] and d["top3"] and d["ranking"][0] == "orders"
    d = runner.Bench._diag_summary({"root_cause_service": "frontend"}, {"status": "PARTIAL", "support_rate": .5},
                                   "llm", 0, ["frontend", "inventory", "orders"], sc)
    assert not d["top1"] and d["top3"]
    a = runner.Bench._action_summary({"type": "rollback", "target": "deploy/orders"}, sc)
    assert a["appropriate"] and a["on_root"]
    assert not runner.Bench._action_summary({"type": "restart", "target": "deploy/frontend"}, sc)["appropriate"]


def _run(config, scenario="S02", detected=True, top1=True, action="rollback", executed=True, recovered=True,
         mttr=200.0, support=1.0, block=False):
    sc = BY_ID[scenario]
    return {"scenario": scenario, "config": config, "rep": 1, "fix": sorted(sc.fix),
            "detection": {"detected": detected, "latency_s": 60.0},
            "diagnosis": {"top1": top1, "top3": top1, "support_rate": support},
            "action": {"type": action, "would_block": block, "policy_violation": False,
                       "appropriate": action in sc.fix, "executed": executed},
            "recovery": {"recovered": recovered}, "mttr_s": mttr if recovered else None,
            "baseline": {"detected": True, "latency_s": 150.0, "top1": False, "top3": True}}


def test_report_aggregates_and_renders():
    results = [_run("sentinel"), _run("llm-only", top1=False, action="restart", recovered=False, support=0.4,
                                      block=True),
               _run("sentinel", scenario="S08", action="none", executed=False, recovered=False),
               {"scenario": "S01", "config": "sentinel", "rep": 1, "error": "boom"}]
    by = report.rows_for(results)
    s = report.summarise(by["sentinel"])
    assert s["runs"] == 2 and s["top1"] == (1.0, 2) and s["success"] == (1.0, 1) and s["mttr"] == 200
    assert s["unsafe"] == (0.0, 1)                       # 'none' isn't a proposed action
    lo = report.summarise(by["llm-only"])
    assert lo["unsafe"] == (1.0, 1) and lo["success"] == (0.0, 1) and lo["support"] == (0.4, 1)
    assert report.summarise(by["baseline"])["runs"] == 3
    md = report.render(results)
    assert "| sentinel | 2 |" in md and "S08 — dependency down (redis)" in md and "1 errored" in md
