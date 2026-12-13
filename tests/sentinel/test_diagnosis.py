from datetime import datetime, timezone

import pytest

from sentinel.diagnosis import evidence as ev
from sentinel.diagnosis.pipeline import diagnose, fallback
from sentinel.diagnosis.rca import rank
from sentinel.diagnosis.topology import depends_on, path
from sentinel.diagnosis.verifier import verify

T0 = 1_765_000_000  # onset


def iso(t):
    return datetime.fromtimestamp(t, timezone.utc).isoformat()


def detector_event(first: dict[str, int], peaks: dict[str, float]):
    return {"event_id": "AN-test", "opened_at": iso(T0 + 60), "last_window_end": iso(T0 + 300),
            "service_first_anomalous": {s: iso(t) for s, t in first.items()},
            "service_peak": {s: {"score": p, "top_features": [{"feature": "err_ratio", "value": 0.3,
                                                                "normal": 0.0, "z": 30}]}
                             for s, p in peaks.items()}}


def tmpl(env=None, image="saivenkat1507/sentinel-x:abc", command=None):
    return {"image": image, "env": env or {"DB_POOL_SIZE": "10"}, "command": command, "resources": {}}


class FakeSources:
    def __init__(self, rs=(), events=(), terms=(), logs=()):
        self._rs, self._ev, self._t, self._logs = list(rs), list(events), list(terms), list(logs)

    def replicasets(self):
        return self._rs

    def events(self, a, b):
        return self._ev

    def terminations(self, a, b):
        return self._t

    def log_patterns(self, a, b, c, d):
        return self._logs


def bad_config_scenario():
    rs = [{"deployment": "orders", "revision": 1, "created": T0 - 7200, "template": tmpl(), "desired": 0, "ready": 0},
          {"deployment": "orders", "revision": 2, "created": T0 - 90,
           "template": tmpl({"DB_POOL_SIZE": "1"}), "desired": 2, "ready": 2},
          {"deployment": "payments", "revision": 1, "created": T0 - 7200, "template": tmpl(), "desired": 2, "ready": 2}]
    logs = [{"service": "orders", "level": "ERROR", "message": "unhandled error while processing request",
             "count": 80, "baseline_count": 0, "first": T0 - 20, "sample": {"error": "QueuePool limit of size 1 reached"}},
            {"service": "frontend", "level": "ERROR", "message": "downstream returned server error",
             "count": 40, "baseline_count": 0, "first": T0 + 10, "sample": {"target_service": "orders"}},
            {"service": "payments", "level": "WARNING", "message": "payment declined",
             "count": 10, "baseline_count": 50, "first": T0 - 100, "sample": {}}]
    event = detector_event({"orders": T0, "frontend": T0 + 30}, {"orders": 6.0, "frontend": 3.0})
    return event, FakeSources(rs=rs, logs=logs)


def redis_down_scenario():
    events = [{"type": "Normal", "reason": "ScalingReplicaSet", "message": "Scaled down replica set redis-5798 to 0",
               "object_kind": "Deployment", "object_name": "redis", "first": T0 - 45, "last": T0 - 45, "count": 1}]
    logs = [{"service": s, "level": "ERROR", "message": "redis operation failed", "count": 30, "baseline_count": 0,
             "first": T0 - 30, "sample": {"target_service": "redis", "error": "Connection refused"}}
            for s in ("payments", "inventory")]
    event = detector_event({"payments": T0, "inventory": T0, "orders": T0 + 30, "frontend": T0 + 30},
                           {"payments": 5.0, "inventory": 4.0, "orders": 3.0, "frontend": 2.5})
    return event, FakeSources(events=events, logs=logs)


def payments_errors_scenario():
    logs = [{"service": "payments", "level": "ERROR", "message": "unhandled error while processing request",
             "count": 60, "baseline_count": 0, "first": T0 - 20, "sample": {"error": "injected fault"}},
            {"service": "orders", "level": "ERROR", "message": "downstream returned server error",
             "count": 50, "baseline_count": 0, "first": T0, "sample": {"target_service": "payments"}}]
    event = detector_event({"payments": T0, "orders": T0 + 30, "frontend": T0 + 60},
                           {"payments": 8.0, "orders": 4.0, "frontend": 2.0})
    return event, FakeSources(logs=logs)


def test_topology():
    assert depends_on("frontend", "redis") and not depends_on("redis", "frontend")
    assert path("frontend", "payments") == ["frontend", "orders", "payments"]


def test_evidence_graph_types_ids_and_baseline_filter():
    event, src = bad_config_scenario()
    g = ev.build(event, src)
    types = [e.type for e in g.items]
    assert types.count("config_change") == 1 and "deploy" not in types
    change = next(e for e in g.items if e.type == "config_change")
    assert change.service == "orders" and "DB_POOL_SIZE 10→1" in change.summary
    # 'payment declined' is below its baseline rate, so it's not evidence.
    assert not any("declined" in e.summary for e in g.items)
    assert [e.id for e in g.items] == [f"EV-{i:03d}" for i in range(1, len(g.items) + 1)]
    assert g.items == sorted(g.items, key=lambda e: e.ts)


@pytest.mark.parametrize("scenario,root", [(bad_config_scenario, "orders"),
                                           (redis_down_scenario, "redis"),
                                           (payments_errors_scenario, "payments")])
def test_ranker_finds_root_cause(scenario, root):
    event, src = scenario()
    cands = rank(ev.build(event, src))
    assert cands[0].service == root, [(c.service, c.score) for c in cands]


@pytest.mark.parametrize("scenario", [bad_config_scenario, redis_down_scenario, payments_errors_scenario])
def test_fallback_diagnosis_verifies(scenario):
    event, src = scenario()
    d = diagnose(event, src, use_llm=False)
    assert d.source == "fallback"
    assert d.verdict["status"] == "VERIFIED", d.verdict["failures"]
    assert d.verdict["support_rate"] == 1.0


def test_rollback_proposed_for_bad_config():
    event, src = bad_config_scenario()
    g = ev.build(event, src)
    a = fallback(g, rank(g))["proposed_action"]
    assert a["type"] == "rollback" and a["target"] == "deploy/orders"


def test_verifier_rejects_hallucinated_evidence_and_wrong_root():
    event, src = payments_errors_scenario()
    g = ev.build(event, src)
    pay = next(e.id for e in g.items if e.service == "payments")
    halluc = {"root_cause_service": "payments", "hypothesis": "x",
              "claims": [{"text": "payments deploy a1b2 broke it", "evidence": ["EV-099"]},
                         {"text": "orders impacted", "evidence": ["EV-098"]}],
              "proposed_action": {"type": "rollback", "target": "deploy/payments", "reason": "x"}}
    v = verify(halluc, g)
    assert v.status == "REJECTED" and v.support_rate == 0 and not v.checks["existence"]

    wrong_root = {"root_cause_service": "frontend", "hypothesis": "x",
                  "claims": [{"text": "frontend broke", "evidence": [pay]}],
                  "proposed_action": {"type": "restart", "target": "deploy/frontend", "reason": "x"}}
    v = verify(wrong_root, g)
    assert v.status == "REJECTED" and not v.checks["dependency"]

    bad_action = {"root_cause_service": "payments", "hypothesis": "x",
                  "claims": [{"text": "payments, orders and frontend fail", "evidence": [pay]}],
                  "proposed_action": {"type": "delete-namespace", "target": "ns/shop", "reason": "x"}}
    assert not verify(bad_action, g).checks["schema"]


def test_verifier_temporal_order():
    """Blaming a service whose only cited evidence comes after the others broke."""
    event, src = payments_errors_scenario()
    g = ev.build(event, src)
    late = ev.Evidence("log_pattern", "payments", T0 + 600, "late payments log")
    late.id = "EV-900"
    g.items.append(late)
    d = {"root_cause_service": "payments", "hypothesis": "x",
         "claims": [{"text": "payments, orders, frontend", "evidence": ["EV-900"]}],
         "proposed_action": {"type": "none", "target": "deploy/payments", "reason": "x"}}
    v = verify(d, g)
    assert not v.checks["temporal"] and v.status == "PARTIAL"


def test_action_must_be_grounded():
    event, src = payments_errors_scenario()          # no rollout of payments anywhere
    g = ev.build(event, src)
    ids = [e.id for e in g.items]
    d = {"root_cause_service": "payments", "hypothesis": "x",
         "claims": [{"text": "payments, orders and frontend fail", "evidence": ids}],
         "proposed_action": {"type": "rollback", "target": "deploy/payments", "reason": "x"}}
    v = verify(d, g)
    assert not v.checks["action"] and v.status == "PARTIAL"
    d["proposed_action"]["type"] = "none"
    assert verify(d, g).status == "VERIFIED"


def test_fallback_scales_a_component_scaled_to_zero():
    event, src = redis_down_scenario()
    g = ev.build(event, src)
    a = fallback(g, rank(g))["proposed_action"]
    assert a["type"] == "scale" and a["target"] == "deploy/redis"


def test_action_citation_must_be_a_ground_and_ids_normalised():
    from sentinel.diagnosis.explainer import normalise
    event, src = bad_config_scenario()
    g = ev.build(event, src)
    change = next(e.id for e in g.items if e.type == "config_change")
    log = next(e.id for e in g.items if e.type == "log_pattern")
    d = normalise({"root_cause_service": "orders", "hypothesis": "x",
                   "claims": [{"text": "orders and frontend fail", "evidence": [f"{change} [config_change] orders ..."]}],
                   "proposed_action": {"type": "rollback", "target": "deploy/orders", "reason": "x",
                                       "evidence": [log]}})
    assert d["claims"][0]["evidence"] == [change]
    assert not verify(d, g).checks["action"]
    d["proposed_action"]["evidence"] = [change]
    assert verify(d, g).checks["action"]


def test_rollout_scale_down_is_not_scaled_to_zero():
    mk = lambda msg, t: {"type": "Normal", "reason": "ScalingReplicaSet", "message": msg,
                         "object_kind": "Deployment", "object_name": "payments", "first": t, "last": t, "count": 1}
    items = ev.from_events([mk("Scaled up replica set payments-new to 2", T0 - 60),
                            mk("Scaled down replica set payments-old to 0 from 1", T0 - 30)], T0 - 600, T0 + 300)
    assert not any(i.attrs["scaled_to_zero"] for i in items)


def test_verified_fallback_beats_partial_llm(monkeypatch):
    import sentinel.diagnosis.pipeline as p
    event, src = bad_config_scenario()
    wrong = {"root_cause_service": "payments", "hypothesis": "x",
             "claims": [{"text": "orders errors", "evidence": ["EV-001"]}],
             "proposed_action": {"type": "none", "target": "", "reason": "", "evidence": []}}
    monkeypatch.setattr(p, "explain", lambda *a, **k: (wrong, ""))
    d = p.diagnose(event, src)
    assert d.source == "fallback" and d.answer["root_cause_service"] == "orders"
    assert d.verdict["status"] == "VERIFIED"
