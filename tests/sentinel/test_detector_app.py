"""The live scoring loop against fake Prometheus / Elasticsearch."""

import asyncio
import importlib
import json

import httpx
import joblib
import pytest

from sentinel.detector.features import PROMQL, SERVICES, engineer
from sentinel.detector.model import Detector
from tests.sentinel.test_detector import FLOORS, raw_frame


class FakeBackends:
    """Prometheus instant queries + ES searches; `errors` sets payments' 5xx rate."""

    def __init__(self):
        self.errors = 0.0
        self.indexed = {}

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/query":
            q = request.url.params["query"]
            name = next(n for n, expr in PROMQL.items() if expr == q)
            base = {"req_rate": 3.0, "err_rate": 0.0, "p95_s": 0.012, "downstream_err_rate": 0.0,
                    "cpu_cores": 0.012, "mem_bytes": 60e6, "restarts": 0.0, "not_ready": 0.0}[name]
            result = [{"metric": {"service": s},
                       "value": [0, str(self.errors if (name == "err_rate" and s == "payments") else base)]}
                      for s in SERVICES]
            return httpx.Response(200, json={"data": {"result": result}})
        if request.url.path.endswith("/_search"):
            return httpx.Response(200, json={"aggregations": {"svc": {"buckets": []}}})
        if request.method == "PUT":
            doc = json.loads(request.content)
            self.indexed[doc["event_id"]] = doc
            return httpx.Response(201, json={})
        return httpx.Response(404)


@pytest.fixture()
def app_module(tmp_path, monkeypatch):
    det = Detector(scale_floors=FLOORS, n_estimators=50, threshold=1.5, persistence=2)
    det.fit(engineer(raw_frame(n=200)))
    joblib.dump(det, tmp_path / "detector.joblib")
    (tmp_path / "metadata.json").write_text(json.dumps({"model_version": "7", "run_id": "r1"}))
    mod = importlib.import_module("sentinel.detector.app")
    monkeypatch.setattr(mod, "MODEL_DIR", tmp_path)
    monkeypatch.setattr(mod, "state", None)
    mod.state = mod.State()
    return mod


def test_event_opens_after_persistence_and_resolves(app_module):
    fake = FakeBackends()

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(fake.handler),
                                     base_url="http://x") as client:
            t = 1_700_000_100
            for _ in range(3):                       # normal
                await app_module.score_once(client, t); t += 30
            assert app_module.state.event is None
            fake.errors = 1.2                        # 40 % of payments requests fail
            await app_module.score_once(client, t); t += 30
            assert app_module.state.event is None    # one window isn't enough (persistence 2)
            await app_module.score_once(client, t); t += 30
            ev = app_module.state.event
            assert ev and ev["status"] == "open" and ev["top_service"] == "payments"
            assert "payments" in ev["anomalous_services"]
            top = ev["latest"][0]
            assert top["service"] == "payments" and top["top_features"][0]["feature"] == "err_ratio"
            fake.errors = 0.0
            await app_module.score_once(client, t)
            return ev["event_id"]

    eid = asyncio.run(run())
    assert app_module.state.event is None
    assert fake.indexed[eid]["status"] == "resolved"
    assert app_module.state.recent[0]["event_id"] == eid
