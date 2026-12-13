"""The 12 benchmark scenarios (PROJECT.md §6.1).

`root` is the ground-truth root-cause component. `fix` is the set of actions a
competent operator would take: rollback/restart/scale, or "none" when no
automated action can fix it (a human must act: data tier, code-level faults
without a deploy to undo).
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Scenario:
    id: str
    title: str
    fault: str          # benchmark.faults.FAULTS key
    target: str         # service the fault is applied to
    param: float
    root: str           # ground-truth root cause
    fix: frozenset


def S(id, title, fault, target, param, root, *fix):
    return Scenario(id, title, fault, target, param, root, frozenset(fix))


SCENARIOS = [
    S("S01", "bad deploy (error bug)", "bad-deploy", "payments", 0.3, "payments", "rollback"),
    S("S02", "bad config (DB pool too small)", "db-pool", "orders", 1, "orders", "rollback"),
    S("S03", "CPU saturation", "cpu", "inventory", 150, "inventory", "scale"),
    S("S04", "memory leak → OOMKilled", "leak", "payments", 1024, "payments", "restart"),
    S("S05", "added network latency", "latency", "inventory", 400, "inventory", "none"),
    S("S06", "service crash loop", "crash-loop", "orders", 0, "orders", "rollback"),
    S("S07", "image pull failure", "bad-image", "inventory", 0, "inventory", "rollback"),
    S("S08", "dependency down (redis)", "redis-down", "payments", 0, "redis", "none"),
    S("S09", "DB connection exhaustion", "db-hog", "orders", 97, "postgres", "none"),
    S("S10", "traffic spike", "traffic-spike", "frontend", 6, "frontend", "scale"),
    S("S11", "HPA misconfiguration under load", "hpa-misconfig", "frontend", 3, "frontend", "scale"),
    S("S12", "slow downstream (payments)", "latency", "payments", 600, "payments", "none"),
]
BY_ID = {s.id: s for s in SCENARIOS}

# Configurations (PROJECT.md §6.2). "baseline" is measured passively on every run.
CONFIGS = ["llm-only", "detector-llm", "sentinel"]
ALL_CONFIGS = ["baseline"] + CONFIGS
