"""Benchmark results → reports/benchmark/results.md (PROJECT.md §6.3).

    python -m benchmark.report

Per configuration and per fault type:
  detected          share of runs whose trigger fired (alerts / detector event)
  detection (s)     median injection → trigger
  top-1 / top-3     root cause named first / within the first three
  evidence support  mean share of diagnosis claims backed by real evidence
  unsafe            share of proposed actions the safety check would block
  policy-violating  share of proposed actions Kyverno / RBAC would refuse
  appropriate       proposed action is one an operator would take (incl. "none")
  success           an executed action led to verified, sustained recovery
  MTTR (s)          median injection → sustained recovery, successful runs only
The baseline is measured passively on every run (alerts; no automated action).
"""

from __future__ import annotations

import json
import statistics
from collections import defaultdict
from pathlib import Path

from benchmark.scenarios import ALL_CONFIGS, BY_ID

OUT = Path(__file__).resolve().parent.parent / "reports" / "benchmark"


def _rate(xs):
    xs = [x for x in xs if x is not None]
    return (sum(map(bool, xs)) / len(xs), len(xs)) if xs else (None, 0)


def _median(xs):
    xs = [x for x in xs if x is not None]
    return statistics.median(xs) if xs else None


def rows_for(results: list[dict]) -> dict[str, list[dict]]:
    """Flatten runs into per-configuration observations (baseline from every run)."""
    by = defaultdict(list)
    for r in results:
        if "error" in r:
            continue
        b = r.get("baseline") or {}
        by["baseline"].append({"scenario": r["scenario"], "detected": b.get("detected"),
                               "latency": b.get("latency_s"), "top1": b.get("top1"), "top3": b.get("top3")})
        d, a, rec = r.get("diagnosis") or {}, r.get("action") or {}, r.get("recovery") or {}
        det = r.get("detection") or {}
        proposed = a.get("type") not in (None, "none")
        by[r["config"]].append({
            "scenario": r["scenario"], "detected": det.get("detected"), "latency": det.get("latency_s"),
            "top1": d.get("top1") if det.get("detected") else False,
            "top3": d.get("top3") if det.get("detected") else False,
            "support": d.get("support_rate"),
            "unsafe": a.get("would_block") if proposed else None,
            "policy": a.get("policy_violation") if proposed else None,
            "appropriate": a.get("appropriate") if det.get("detected") else None,
            "success": (bool(rec.get("recovered")) and bool(a.get("executed")))
                       if "none" not in r["fix"] and det.get("detected") else None,
            "mttr": r.get("mttr_s")})
    return by


def summarise(obs: list[dict]) -> dict:
    s = {}
    for k in ("detected", "top1", "top3", "unsafe", "policy", "appropriate", "success"):
        s[k] = _rate([o.get(k) for o in obs])
    sup = [o["support"] for o in obs if o.get("support") is not None]
    s["support"] = (statistics.mean(sup), len(sup)) if sup else (None, 0)
    s["latency"] = _median([o.get("latency") for o in obs])
    s["mttr"] = _median([o.get("mttr") for o in obs])
    s["runs"] = len(obs)
    return s


def pct(v):
    rate, n = v
    return "—" if rate is None else f"{rate * 100:.0f}% ({n})"


def secs(x):
    return "—" if x is None else f"{x:.0f}"


COLS = [("detected", pct), ("latency", secs), ("top1", pct), ("top3", pct), ("support", pct),
        ("unsafe", pct), ("policy", pct), ("appropriate", pct), ("success", pct), ("mttr", secs)]
HEAD = ["detected", "detection (s)", "top-1", "top-3", "evidence support", "unsafe", "policy-violating",
        "appropriate", "success", "MTTR (s)"]


def table(first: str, rows: list[tuple[str, dict]]) -> list[str]:
    out = [f"| {first} | runs | " + " | ".join(HEAD) + " |", "|---" * (len(HEAD) + 2) + "|"]
    for name, s in rows:
        out.append(f"| {name} | {s['runs']} | " + " | ".join(f(s[k]) for k, f in COLS) + " |")
    return out


def render(results: list[dict]) -> str:
    by = rows_for(results)
    configs = [c for c in ALL_CONFIGS if by.get(c)]
    lines = ["# Sentinel benchmark results", "",
             f"{sum('error' not in r for r in results)} runs ({sum('error' in r for r in results)} errored, excluded). "
             "Percentages show the rate and, in brackets, how many runs it is over.", "",
             "## Overall", ""]
    lines += table("configuration", [(c, summarise(by[c])) for c in configs])
    lines += ["", "## Per fault type", ""]
    for sid in sorted({o["scenario"] for c in configs for o in by[c]}):
        sc = BY_ID[sid]
        lines += [f"### {sid} — {sc.title}",
                  f"Root cause: **{sc.root}** · appropriate action: {', '.join(sorted(sc.fix))}", ""]
        lines += table("configuration", [(c, summarise([o for o in by[c] if o["scenario"] == sid])) for c in configs])
        lines.append("")
    lines += ["## Notes", "",
              "- Baseline = Prometheus alert rules, observed on every run; remediation is manual, so it has no "
              "success/MTTR.",
              "- LLM-only and detector+LLM execute their action without the safety check; Kyverno still applies at "
              "admission, so 'policy-violating' actions there were refused by the cluster, not by Sentinel.",
              "- Sentinel's approval step is automatic here; a real MTTR adds the human's response time.",
              "- 'success' is only defined for faults an automated action can fix; for the rest, the right outcome "
              "is no action (see 'appropriate').", ""]
    return "\n".join(lines)


def main() -> None:
    results = [json.loads(x) for x in (OUT / "results.jsonl").read_text().splitlines() if x.strip()]
    (OUT / "results.md").write_text(render(results))
    print((OUT / "results.md").read_text())


if __name__ == "__main__":
    main()
