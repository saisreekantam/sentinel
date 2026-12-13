"""Incident page + JSON API.

Runs on the operator's machine next to the local LLM (Ollama), like the CLI:

    make incident-ui        # → http://localhost:8091

  GET  /                              the page
  GET  /api/events                    recent detector events (+ whether diagnosed)
  POST /api/events/{id}/diagnose      diagnose → plan → safety check (background)
  GET  /api/incidents                 incident list
  GET  /api/incidents/{id}            full incident record (the audit trail)
  POST /api/incidents/{id}/approve    {"by": name} → execute → verify recovery (background)
  POST /api/incidents/{id}/reject     {"by": name, "reason": text}
  GET  /api/jobs                      what's running in the background

One background job at a time: every job touches the cluster, and the
remediation loop is meant to make one change, then watch it.
"""

from __future__ import annotations

import logging
import threading
import traceback
from pathlib import Path
from typing import Callable

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel

log = logging.getLogger("sentinel.ui")
STATIC = Path(__file__).parent / "static"


class Decision(BaseModel):
    by: str = "operator"
    reason: str = ""


class Jobs:
    """At most one background job; its state is shown on the page."""

    def __init__(self, run_inline: bool = False):
        self.lock = threading.Lock()
        self.current: dict | None = None
        self.last: dict | None = None
        self.run_inline = run_inline       # tests: run synchronously

    def start(self, kind: str, target: str, fn: Callable[[], None]) -> dict:
        with self.lock:
            if self.current:
                raise HTTPException(409, f"busy: {self.current['kind']} {self.current['target']}")
            self.current = {"kind": kind, "target": target, "state": "running"}

        def run():
            job = self.current
            try:
                fn()
                job["state"] = "done"
            except Exception as e:     # shown on the page, the server keeps running
                log.error("%s %s failed: %s", kind, target, traceback.format_exc())
                job.update(state="failed", error=f"{type(e).__name__}: {e}")
            finally:
                with self.lock:
                    self.last, self.current = job, None

        if self.run_inline:
            run()
        else:
            threading.Thread(target=run, daemon=True).start()
        return {"started": kind, "target": target}

    def to_dict(self) -> dict:
        return {"current": self.current, "last": self.last}


def create_app(store, remediator, events, diagnose_event: Callable[[dict], dict],
               run_inline: bool = False) -> FastAPI:
    """store: incident store; remediator: engine.Remediator;
    events: object with list(size) / get(id) over sentinel-anomalies;
    diagnose_event: detector event → Diagnosis.to_dict()."""
    app = FastAPI(title="Sentinel incidents")
    jobs = Jobs(run_inline)

    @app.get("/")
    def index():
        return FileResponse(STATIC / "index.html")

    @app.get("/healthz")
    def healthz():
        return {"ok": True}

    @app.get("/api/jobs")
    def get_jobs():
        return jobs.to_dict()

    @app.get("/api/events")
    def list_events(size: int = 30):
        known = {d["incident"]: d["status"] for d in store.list(200)}
        return [{**{k: e.get(k) for k in ("event_id", "status", "opened_at", "resolved_at", "peak_score",
                                          "top_service", "anomalous_services", "model_version")},
                 "incident_status": known.get(e["event_id"])} for e in events.list(size)]

    @app.post("/api/events/{event_id}/diagnose", status_code=202)
    def diagnose(event_id: str):
        event = events.get(event_id)
        if event is None:
            raise HTTPException(404, f"no detector event {event_id}")
        existing = store.get(event_id)
        if existing and existing.get("status") not in ("escalated", "blocked", "rejected"):
            raise HTTPException(409, f"{event_id} already has an incident ({existing['status']})")
        return jobs.start("diagnose", event_id, lambda: remediator.propose(diagnose_event(event)))

    @app.get("/api/incidents")
    def list_incidents(size: int = 50):
        keep = ("incident", "status", "opened_at", "root_cause", "diagnosis_status", "support_rate",
                "impacted", "proposed_action")
        return [{**{k: d.get(k) for k in keep},
                 "action": (d.get("plan") or {}).get("description")} for d in store.list(size)]

    @app.get("/api/incidents/{incident}")
    def get_incident(incident: str):
        d = store.get(incident)
        if d is None:
            raise HTTPException(404, f"no incident {incident}")
        return d

    def _pending(incident: str) -> None:
        d = store.get(incident)
        if d is None:
            raise HTTPException(404, f"no incident {incident}")
        if d.get("status") != "awaiting_approval":
            raise HTTPException(409, f"{incident} is {d.get('status')}, not awaiting approval")

    @app.post("/api/incidents/{incident}/approve", status_code=202)
    def approve(incident: str, body: Decision):
        _pending(incident)
        return jobs.start("remediate", incident, lambda: remediator.approve(incident, body.by))

    @app.post("/api/incidents/{incident}/reject")
    def reject(incident: str, body: Decision):
        _pending(incident)
        return remediator.reject(incident, body.by, body.reason)

    return app


class ESEvents:
    def __init__(self, url: str):
        import httpx

        self.c = httpx.Client(base_url=url, timeout=30)

    def list(self, size: int = 30) -> list[dict]:
        r = self.c.post("/sentinel-anomalies/_search",
                        json={"size": size, "sort": [{"opened_at": "desc"}],
                              "_source": {"excludes": ["latest"]}})
        if r.status_code == 404:
            return []
        r.raise_for_status()
        return [h["_source"] for h in r.json()["hits"]["hits"]]

    def get(self, event_id: str) -> dict | None:
        r = self.c.get(f"/sentinel-anomalies/_doc/{event_id}")
        return r.json()["_source"] if r.status_code == 200 else None


def main() -> None:
    import argparse
    import contextlib

    import uvicorn

    from ml.src.collect import port_forward
    from sentinel.diagnosis.pipeline import diagnose
    from sentinel.diagnosis.sources import ClusterSources
    from sentinel.remediation.engine import Remediator
    from sentinel.remediation.kube import Kube
    from sentinel.remediation.recovery import PromSignals
    from sentinel.remediation.store import ESStore

    ap = argparse.ArgumentParser()
    ap.add_argument("--context", default="sentinel")
    ap.add_argument("--port", type=int, default=8091)
    ap.add_argument("--no-llm", action="store_true")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO)
    with contextlib.ExitStack() as stack:
        es = stack.enter_context(port_forward(a.context, "logging", "svc/elasticsearch", 9200))
        prom = stack.enter_context(port_forward(a.context, "monitoring", "svc/prometheus", 9090))
        sources, store = ClusterSources(es, context=a.context), ESStore(es)
        app = create_app(store, Remediator(Kube(a.context), store, PromSignals(prom)), ESEvents(es),
                         lambda ev: diagnose(ev, sources, use_llm=not a.no_llm).to_dict())
        uvicorn.run(app, host="127.0.0.1", port=a.port)


if __name__ == "__main__":
    main()
