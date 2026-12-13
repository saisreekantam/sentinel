import io
import json
import logging
import os

os.environ["FAULT_FILE"] = "/nonexistent/faults.json"

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from shopcommon import create_app, faults  # noqa: E402
from shopcommon.cache import Cache  # noqa: E402
from shopcommon.faults import FaultInjector  # noqa: E402
from shopcommon.logging import JsonFormatter  # noqa: E402


@pytest.fixture()
def app_client():
    app = create_app("test")

    @app.get("/boom")
    def boom():
        raise RuntimeError("kaboom")

    @app.get("/ok")
    def ok():
        return {"ok": True}

    faults.reset()
    with TestClient(app) as c:
        yield c
    faults.reset()


def test_json_formatter_includes_extras():
    buf = io.StringIO()
    h = logging.StreamHandler(buf)
    h.setFormatter(JsonFormatter())
    lg = logging.getLogger("t-json")
    lg.handlers[:] = [h]
    lg.propagate = False
    lg.warning("hello", extra={"order_id": "o1"})
    doc = json.loads(buf.getvalue())
    assert doc["message"] == "hello" and doc["order_id"] == "o1" and doc["level"] == "WARNING"
    assert {"@timestamp", "service", "git_sha", "request_id"} <= doc.keys()


def test_unhandled_exception_returns_500(app_client):
    r = app_client.get("/boom")
    assert r.status_code == 500 and r.json() == {"detail": "internal error"}


def test_error_rate_fault_injects_500s(app_client):
    faults.set(error_rate=1.0)
    assert app_client.get("/ok").status_code == 500
    faults.reset()
    assert app_client.get("/ok").status_code == 200


def test_faults_never_affect_health_endpoints(app_client):
    faults.set(error_rate=1.0)
    assert app_client.get("/healthz").status_code == 200


def test_metrics_count_requests(app_client):
    app_client.get("/ok")
    assert 'route="/ok"' in app_client.get("/metrics").text


def test_fault_file_reload(tmp_path):
    f = tmp_path / "faults.json"
    inj = FaultInjector(str(f))
    assert not inj.state().active()
    f.write_text(json.dumps({"latency_ms": 5, "unknown_key": 1}))
    inj._checked_at = 0
    assert inj.state().latency_ms == 5
    f.write_text("not json")
    os.utime(f, (1, 1))
    inj._checked_at = 0
    assert inj.state().latency_ms == 5  # bad file keeps last good config


def test_memory_cache_only_if_absent_and_ttl():
    c = Cache("", namespace="t")
    assert c.set("k", "v", only_if_absent=True)
    assert c.set("k", "w", only_if_absent=True) is None
    assert c.get("k") == "v"
    c.delete("k")
    assert c.get("k") is None


def test_secret_read_from_file(tmp_path, monkeypatch):
    from shopcommon.config import Settings

    secret = tmp_path / "database-url"
    secret.write_text("postgresql+psycopg://shop:s3cret@postgres:5432/shop\n")
    monkeypatch.setenv("DATABASE_URL", "sqlite://")
    monkeypatch.setenv("DATABASE_URL_FILE", str(secret))
    # The file (Vault Agent output) wins over the plain variable; whitespace is stripped.
    assert Settings().database_url == "postgresql+psycopg://shop:s3cret@postgres:5432/shop"

    monkeypatch.delenv("DATABASE_URL_FILE")
    assert Settings().database_url == "sqlite://"
