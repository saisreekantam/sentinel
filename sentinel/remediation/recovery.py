"""Recovery verifier (PROJECT.md §5.7): a fix only counts if the affected
services return to their pre-incident range *and stay there*.

Deliberately independent of the anomaly detector (which raised the incident):
it compares raw Prometheus signals with each service's own baseline, taken
from the 20 minutes ending 5 minutes before onset.

A service is healthy when
  error ratio  ≤ max(2 × baseline, baseline + 0.02)
  p95 latency  ≤ max(1.5 × baseline, baseline + 100 ms)   (no traffic → ok)
  not-ready pods = 0
Recovered = every affected service healthy continuously for OBSERVE_S.
Failed    = not recovered within DEADLINE_S of the change.
"""

from __future__ import annotations

import math
import time
from dataclasses import asdict, dataclass, field

import httpx

from sentinel.detector.features import PROMQL

SIGNALS = ("req_rate", "err_rate", "p95_s", "not_ready")
OBSERVE_S = 180
DEADLINE_S = 600
POLL_S = 15
BASELINE_SPAN_S = 1200
BASELINE_GAP_S = 300


class PromSignals:
    def __init__(self, url: str):
        self.c = httpx.Client(base_url=url, timeout=30)

    def _query(self, q: str, t: float) -> dict[str, float]:
        r = self.c.get("/api/v1/query", params={"query": q, "time": t})
        r.raise_for_status()
        out = {}
        for s in r.json()["data"]["result"]:
            svc = s["metric"].get("service")
            if svc:
                out[svc] = float(s["value"][1])
        return out

    def at(self, t: float) -> dict[str, dict[str, float]]:
        out: dict[str, dict[str, float]] = {}
        for sig in SIGNALS:
            for svc, v in self._query(PROMQL[sig], t).items():
                out.setdefault(svc, {})[sig] = v
        return out

    def baseline(self, onset: float) -> dict[str, dict[str, float]]:
        end = onset - BASELINE_GAP_S
        out: dict[str, dict[str, float]] = {}
        for sig in SIGNALS:
            q = f"avg_over_time(({PROMQL[sig]})[{BASELINE_SPAN_S}s:30s])"
            for svc, v in self._query(q, end).items():
                out.setdefault(svc, {})[sig] = v
        return out


def _ratio(s: dict) -> float:
    req = s.get("req_rate", 0.0) or 0.0
    return (s.get("err_rate", 0.0) or 0.0) / req if req > 0 else 0.0


def health(now: dict, base: dict) -> tuple[bool, list[str]]:
    """Is one service healthy relative to its baseline? Returns (ok, problems)."""
    problems = []
    b_err, err = _ratio(base), _ratio(now)
    if err > max(2 * b_err, b_err + 0.02):
        problems.append(f"error ratio {err:.3f} (baseline {b_err:.3f})")
    b_p95, p95 = base.get("p95_s", math.nan), now.get("p95_s", math.nan)
    if not math.isnan(p95) and not math.isnan(b_p95) and p95 > max(1.5 * b_p95, b_p95 + 0.1):
        problems.append(f"p95 {p95 * 1000:.0f} ms (baseline {b_p95 * 1000:.0f} ms)")
    if (now.get("not_ready") or 0) > 0:
        problems.append(f"{int(now['not_ready'])} pod(s) not ready")
    return not problems, problems


@dataclass
class RecoveryResult:
    recovered: bool
    seconds: float                      # change → start of the healthy streak (or deadline)
    reason: str
    samples: list[dict] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


def verify_recovery(signals, services: list[str], baseline: dict, started: float,
                    clock=time.time, sleep=time.sleep,
                    observe_s: float = OBSERVE_S, deadline_s: float = DEADLINE_S,
                    poll_s: float = POLL_S) -> RecoveryResult:
    streak_start, samples, last_problems = None, [], {}
    while True:
        now = clock()
        cur = signals.at(now)
        problems = {s: health(cur.get(s, {}), baseline.get(s, {}))[1] for s in services}
        problems = {s: p for s, p in problems.items() if p}
        samples.append({"t": round(now), "healthy": not problems, "problems": problems})
        if problems:
            streak_start, last_problems = None, problems
        else:
            streak_start = streak_start or now
            if now - streak_start >= observe_s:
                return RecoveryResult(True, round(streak_start - started, 1),
                                      f"all of {services} healthy for {observe_s:.0f} s", samples[-40:])
        if problems and now - started >= deadline_s:   # a streak in progress may finish
            return RecoveryResult(False, round(now - started, 1),
                                  f"not recovered within {deadline_s:.0f} s: {last_problems}", samples[-40:])
        sleep(poll_s)
