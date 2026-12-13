"""Live anomaly detector.

Every 30 s, aligned to the same window grid as training:
  1. instant-query the PROMQL signals and count log lines in Elasticsearch,
  2. engineer features with the same code as training (short history kept for
     the memory-growth feature),
  3. score each service with the champion model baked into the image,
  4. track an incident: an anomaly *event* opens when the system score stays
     above the tuned threshold for `persistence` windows, is updated while it
     lasts and is resolved when it drops. Events go to Elasticsearch
     (index sentinel-anomalies) for the evidence graph (phase 4).

HTTP: /healthz /readyz /metrics /status /anomalies
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import sys
import time
import uuid
from collections import deque
from datetime import datetime, timezone
from pathlib import Path

import httpx
import joblib
import pandas as pd
from fastapi import FastAPI, Response
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, Histogram, generate_latest

from .features import PROMQL, SERVICES, WINDOW_S, engineer, es_log_query, parse_es_buckets

PROM_URL = os.environ.get("PROM_URL", "http://prometheus.monitoring:9090")
ES_URL = os.environ.get("ES_URL", "http://elasticsearch.logging:9200")
MODEL_DIR = Path(os.environ.get("MODEL_DIR", "/app/model"))
INDEX = os.environ.get("ANOMALY_INDEX", "sentinel-anomalies")
LAG_S = int(os.environ.get("SCORE_LAG_S", "10"))  # let the last scrape land before scoring

logging.basicConfig(stream=sys.stdout, level=logging.INFO, format="%(message)s")
log = logging.getLogger("detector")


def jlog(msg: str, **fields) -> None:
    log.info(json.dumps({"@timestamp": datetime.now(timezone.utc).isoformat(), "level": "INFO",
                         "service": "sentinel-detector", "message": msg, **fields}))


SCORE = Gauge("sentinel_anomaly_score", "Anomaly score per service (1.0 ≈ p99 of normal)", ["service"])
SYSTEM = Gauge("sentinel_system_anomaly_score", "Highest service score")
ALARM = Gauge("sentinel_alarm", "1 while an anomaly event is open")
INFO = Gauge("sentinel_detector_model_info", "Model in use", ["model_version", "run_id", "git_sha"])
EVENTS = Counter("sentinel_anomaly_events_total", "Anomaly events opened")
ERRORS = Counter("sentinel_scoring_errors_total", "Scoring cycles that failed")
DURATION = Histogram("sentinel_scoring_duration_seconds", "Time to score one window")


class State:
    def __init__(self) -> None:
        self.detector = joblib.load(MODEL_DIR / "detector.joblib")
        meta_path = MODEL_DIR / "metadata.json"
        self.meta = json.loads(meta_path.read_text()) if meta_path.exists() else {}
        self.history: deque[pd.DataFrame] = deque(maxlen=8)  # raw windows (all services)
        self.run = 0                 # consecutive windows above threshold
        self.event: dict | None = None
        self.recent: deque[dict] = deque(maxlen=50)
        self.last: dict = {}
        self.last_ok = 0.0
        INFO.labels(str(self.meta.get("model_version", "dev")), self.meta.get("run_id", ""),
                    self.meta.get("git_sha", "")).set(1)


state: State | None = None


async def fetch_window(client: httpx.AsyncClient, t: int) -> pd.DataFrame:
    rows = {s: {"ts": t, "service": s} for s in SERVICES}

    async def prom(name: str, q: str):
        r = await client.get(f"{PROM_URL}/api/v1/query", params={"query": q, "time": t})
        r.raise_for_status()
        for series in r.json()["data"]["result"]:
            s = series["metric"].get("service")
            if s in rows:
                rows[s][name] = float(series["value"][1])

    await asyncio.gather(*(prom(n, q) for n, q in PROMQL.items()))
    r = await client.post(f"{ES_URL}/shop-logs-*/_search",
                          json=es_log_query((t - WINDOW_S) * 1000, t * 1000, histogram=False))
    r.raise_for_status()
    for s, counts in parse_es_buckets(r.json()["aggregations"]["svc"]["buckets"]).items():
        if s in rows:
            rows[s].update(counts)
    return pd.DataFrame(rows.values())


async def index_event(client: httpx.AsyncClient, ev: dict) -> None:
    with contextlib.suppress(httpx.HTTPError):
        await client.put(f"{ES_URL}/{INDEX}/_doc/{ev['event_id']}", json=ev)


async def score_once(client: httpx.AsyncClient, t: int) -> None:
    det = state.detector
    raw = await fetch_window(client, t)
    state.history.append(raw)
    feats = engineer(pd.concat(state.history, ignore_index=True))
    now_rows = feats[feats.ts == t]
    svc = det.service_scores(now_rows)
    for r in svc.itertuples():
        SCORE.labels(r.service).set(round(r.score, 4))
    top = svc.loc[svc.score.idxmax()]
    SYSTEM.set(round(float(top.score), 4))
    state.run = state.run + 1 if top.score > det.threshold else 0
    iso = datetime.fromtimestamp(t, timezone.utc).isoformat()

    services = []
    for r in svc.sort_values("score", ascending=False).itertuples():
        row = now_rows[now_rows.service == r.service].iloc[0]
        services.append({"service": r.service, "score": round(r.score, 3),
                         "forest": round(r.forest, 3), "z": round(r.z, 3),
                         "anomalous": bool(r.score > det.threshold),
                         "top_features": det.explain(row)})
    state.last = {"window_end": iso, "system_score": round(float(top.score), 3),
                  "threshold": det.threshold, "services": services}

    if state.run >= det.persistence and state.event is None:
        state.event = {"event_id": "AN-" + uuid.uuid4().hex[:10], "status": "open",
                       "@timestamp": iso, "opened_at": iso,
                       "first_window_end": iso, "model_version": state.meta.get("model_version", "dev"),
                       "threshold": det.threshold, "peak_score": 0.0}
        EVENTS.inc()
        jlog("anomaly event opened", event_id=state.event["event_id"], top_service=top.service,
             score=round(float(top.score), 3))
    if state.event is not None:
        ev = state.event
        ev.update(last_window_end=iso, top_service=top.service if top.score >= ev["peak_score"]
                  else ev.get("top_service"), peak_score=max(ev["peak_score"], round(float(top.score), 3)),
                  anomalous_services=sorted({s["service"] for s in services if s["anomalous"]}
                                            | set(ev.get("anomalous_services", []))),
                  latest=services)
        # When each service first went anomalous: the verifier's temporal-order check uses it.
        first = ev.setdefault("service_first_anomalous", {})
        peak = ev.setdefault("service_peak", {})
        for s in services:
            if s["anomalous"]:
                first.setdefault(s["service"], iso)
            if s["score"] >= peak.get(s["service"], {}).get("score", 0):
                peak[s["service"]] = {"score": s["score"], "at": iso, "top_features": s["top_features"]}
        if state.run == 0:  # back under the threshold
            ev.update(status="resolved", resolved_at=iso)
            jlog("anomaly event resolved", event_id=ev["event_id"])
            state.recent.appendleft(ev)
            state.event = None
        await index_event(client, ev)
    ALARM.set(1 if state.event else 0)


async def loop() -> None:
    async with httpx.AsyncClient(timeout=10) as client:
        while True:
            t = int((time.time() - LAG_S) // WINDOW_S * WINDOW_S)
            start = time.perf_counter()
            try:
                await score_once(client, t)
                state.last_ok = time.time()
            except Exception as e:  # keep scoring next window
                ERRORS.inc()
                jlog("scoring failed", error=repr(e))
            DURATION.observe(time.perf_counter() - start)
            nxt = (t + WINDOW_S + LAG_S) - time.time()
            await asyncio.sleep(max(1.0, nxt))


@contextlib.asynccontextmanager
async def lifespan(_: FastAPI):
    global state
    state = State()
    jlog("detector started", model_version=state.meta.get("model_version", "dev"),
         threshold=state.detector.threshold, persistence=state.detector.persistence)
    task = asyncio.create_task(loop())
    yield
    task.cancel()


app = FastAPI(title="sentinel-detector", lifespan=lifespan)


@app.get("/healthz")
def healthz():
    return {"status": "ok"}


@app.get("/readyz")
def readyz(response: Response):
    fresh = state is not None and time.time() - state.last_ok < 3 * WINDOW_S
    if not fresh:
        response.status_code = 503
    return {"ready": fresh}


@app.get("/metrics")
def metrics():
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


@app.get("/status")
def status():
    return {"model": state.meta, "threshold": state.detector.threshold,
            "persistence": state.detector.persistence, "open_event": state.event, "last": state.last}


@app.get("/anomalies")
def anomalies():
    return {"open": state.event, "recent": list(state.recent)}
