from fastapi.testclient import TestClient

from sentinel.ui.app import create_app
from test_remediation import T0, Clock, FakeKube, Signals, diagnosis
from sentinel.remediation.engine import Remediator
from sentinel.remediation.store import MemoryStore


class FakeEvents:
    def __init__(self, *ids):
        self.events = {i: {"event_id": i, "status": "resolved", "opened_at": "2026-12-12T19:00:00+00:00",
                           "peak_score": 6.1, "top_service": "orders", "anomalous_services": ["orders"]}
                       for i in ids}

    def list(self, size=30):
        return list(self.events.values())[:size]

    def get(self, i):
        return self.events.get(i)


def client(action="rollback", target="orders", fix_at=T0 + 60):
    clock, store, kube = Clock(), MemoryStore(), FakeKube()
    eng = Remediator(kube, store, Signals(fix_at), clock=clock, sleep=clock.sleep,
                     recovery_kw={"observe_s": 180, "deadline_s": 600, "poll_s": 15})
    app = create_app(store, eng, FakeEvents("AN-1", "AN-2"),
                     lambda ev: diagnosis(action, target, event=ev["event_id"]), run_inline=True)
    return TestClient(app), kube


def test_page_and_event_list():
    c, _ = client()
    assert c.get("/").status_code == 200 and "Sentinel" in c.get("/").text
    ev = c.get("/api/events").json()
    assert [e["event_id"] for e in ev] == ["AN-1", "AN-2"] and ev[0]["incident_status"] is None


def test_diagnose_approve_resolve():
    c, kube = client()
    assert c.post("/api/events/AN-1/diagnose").status_code == 202
    d = c.get("/api/incidents/AN-1").json()
    assert d["status"] == "awaiting_approval" and d["safety"]["passed"] and kube.applied == []
    assert c.get("/api/events").json()[0]["incident_status"] == "awaiting_approval"
    # can't diagnose the same event twice while it is pending
    assert c.post("/api/events/AN-1/diagnose").status_code == 409
    assert c.post("/api/incidents/AN-1/approve", json={"by": "sai"}).status_code == 202
    d = c.get("/api/incidents/AN-1").json()
    assert d["status"] == "resolved" and len(kube.applied) == 1
    assert any(t["stage"] == "approved" and "sai" in t["detail"] for t in d["timeline"])
    assert c.get("/api/jobs").json()["last"]["state"] == "done"
    # a decided incident can't be approved again
    assert c.post("/api/incidents/AN-1/approve", json={"by": "sai"}).status_code == 409


def test_reject_and_blocked():
    c, kube = client()
    c.post("/api/events/AN-1/diagnose")
    r = c.post("/api/incidents/AN-1/reject", json={"by": "sai", "reason": "planned maintenance"})
    assert r.json()["status"] == "rejected" and kube.applied == []
    c2, kube2 = client("scale", "redis")
    c2.post("/api/events/AN-2/diagnose")
    d = c2.get("/api/incidents/AN-2").json()
    assert d["status"] == "blocked" and "data-tier" in " ".join(d["safety"]["reasons"])
    assert c2.post("/api/incidents/AN-2/approve", json={"by": "sai"}).status_code == 409


def test_unknown_ids():
    c, _ = client()
    assert c.post("/api/events/nope/diagnose").status_code == 404
    assert c.get("/api/incidents/nope").status_code == 404
