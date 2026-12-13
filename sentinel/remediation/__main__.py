"""Operator CLI for the remediation loop (runs on the host, like the diagnosis CLI).

    python -m sentinel.remediation run <event_id> [--auto-approve] [--no-llm]
        diagnose a detector event, plan + safety-check the action; with
        --auto-approve also execute and verify recovery (benchmark mode)
    python -m sentinel.remediation approve <incident> [--by NAME]
    python -m sentinel.remediation reject  <incident> [--by NAME] [--reason TEXT]
    python -m sentinel.remediation list
"""

from __future__ import annotations

import argparse
import getpass
import json

import httpx


def main() -> None:
    from ml.src.collect import port_forward
    from sentinel.diagnosis.pipeline import diagnose
    from sentinel.diagnosis.sources import ClusterSources

    from .engine import Remediator
    from .kube import Kube
    from .recovery import PromSignals
    from .store import ESStore

    ap = argparse.ArgumentParser(prog="python -m sentinel.remediation")
    ap.add_argument("--context", default="sentinel")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("event_id")
    r.add_argument("--auto-approve", action="store_true")
    r.add_argument("--no-llm", action="store_true")
    for name in ("approve", "reject"):
        x = sub.add_parser(name)
        x.add_argument("incident")
        x.add_argument("--by", default=getpass.getuser())
        if name == "reject":
            x.add_argument("--reason", default="")
    sub.add_parser("list")
    a = ap.parse_args()

    with port_forward(a.context, "logging", "svc/elasticsearch", 9200) as es, \
         port_forward(a.context, "monitoring", "svc/prometheus", 9090) as prom:
        store = ESStore(es)
        if a.cmd == "list":
            for d in store.list():
                print(f"{d['incident']:<28} {d['status']:<18} root={d.get('root_cause')} "
                      f"action={(d.get('plan') or {}).get('description', '-')}")
            return
        eng = Remediator(Kube(a.context), store, PromSignals(prom))
        if a.cmd == "run":
            event = httpx.get(f"{es}/sentinel-anomalies/_doc/{a.event_id}").json()["_source"]
            diag = diagnose(event, ClusterSources(es, context=a.context), use_llm=not a.no_llm).to_dict()
            doc = eng.propose(diag, auto_approve=a.auto_approve)
        elif a.cmd == "approve":
            doc = eng.approve(a.incident, a.by)
        else:
            doc = eng.reject(a.incident, a.by, a.reason)
    print(json.dumps({k: doc.get(k) for k in ("incident", "status", "root_cause", "plan", "safety", "recovery")},
                     indent=2, default=str))
    for t in doc.get("timeline", []):
        print(f"  {t['time']}  {t['stage']:<18} {t['detail']}")


if __name__ == "__main__":
    main()
