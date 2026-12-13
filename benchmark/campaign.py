"""Data-collection campaign for the anomaly detector.

    python -m benchmark.campaign --normal-min 40 --rounds 2

Timeline (all times recorded in ml/data/campaign.json):
  1. normal  : background traffic only. Training data (the model sees only normal).
  2. round 1 : every fault once, in shuffled order. Validation (threshold tuning).
  3. round 2 : every fault again, new order. Test (final metrics, quality gate).
Each fault is held for --hold seconds, then cleared, then --recover seconds of
quiet so the next one starts from a steady state. Ground truth goes to
ml/data/ground_truth.jsonl.
"""

from __future__ import annotations

import argparse
import json
import random
import time
from pathlib import Path

from benchmark.faults import DEFAULT_LOG, Injector, now, reset_baseline

DATA = Path(__file__).resolve().parent.parent / "ml" / "data" / "raw"

# (fault, target service, intensity). Faults visible only as Kubernetes events
# (bad-image) are left to the evidence graph, not the metrics detector.
SCENARIOS = [
    ("latency", "payments", 600),
    ("latency", "inventory", 400),
    ("errors", "orders", 0.2),
    ("errors", "payments", 0.3),
    ("cpu", "inventory", 150),
    ("leak", "payments", 512),
    ("redis-down", "payments", 0),
    ("db-pool", "orders", 1),
    ("crash-loop", "inventory", 0),
]


def log(msg: str) -> None:
    print(f"[{now()}] {msg}", flush=True)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--context", default="sentinel")
    ap.add_argument("--normal-min", type=float, default=40)
    ap.add_argument("--rounds", type=int, default=2)
    ap.add_argument("--hold", type=int, default=150)
    ap.add_argument("--recover", type=int, default=180)
    ap.add_argument("--seed", type=int, default=7)
    a = ap.parse_args()

    DATA.mkdir(parents=True, exist_ok=True)
    meta_path = DATA / "campaign.json"
    meta = {"started_at": now(), "hold_s": a.hold, "recover_s": a.recover, "phases": []}

    def save():
        meta_path.write_text(json.dumps(meta, indent=2))

    reset_baseline(a.context)
    inj = Injector(a.context, DEFAULT_LOG)
    rng = random.Random(a.seed)

    phase = {"name": "normal", "start": now()}
    log(f"normal traffic for {a.normal_min} min")
    time.sleep(a.normal_min * 60)
    phase["end"] = now()
    meta["phases"].append(phase); save()

    for r in range(1, a.rounds + 1):
        order = SCENARIOS[:]
        rng.shuffle(order)
        phase = {"name": "validation" if r == 1 else "test", "start": now(), "episodes": []}
        for fault, service, param in order:
            try:
                ep = inj.inject(fault, service, param)
                log(f"round {r}: {ep.id} {fault} on {service} ({param})")
                time.sleep(a.hold)
            finally:
                inj.clear_all()
            phase["episodes"].append(ep.id)
            log(f"round {r}: {ep.id} cleared; recovering {a.recover}s")
            time.sleep(a.recover)
        phase["end"] = now()
        meta["phases"].append(phase); save()

    meta["finished_at"] = now(); save()
    log("campaign finished")


if __name__ == "__main__":
    main()
