"""Benchmark runner (PROJECT.md §6): 12 scenarios × configurations × repetitions.

    python -m benchmark.runner --plan                       # list runs + ETA, touch nothing
    python -m benchmark.runner --snapshot                   # record the baseline state (once, cluster healthy)
    python -m benchmark.runner [--scenarios S01,S02] [--configs sentinel] [--reps 1]

One run = (scenario, acting configuration, repetition):
  restore baseline → wait for steady state → inject (ground truth recorded)
  → wait for the configuration's trigger → diagnose → act → measure recovery
  → clear the fault → restore baseline.
The alert baseline is observed passively during every run. Results are
appended to reports/benchmark/results.jsonl; finished runs are skipped, so an
interrupted benchmark resumes where it stopped.

Fairness: every configuration sees the same scenarios from the same restored
state, and is judged by the same recovery verifier over all four app services.
Approval is automatic for Sentinel (the human delay is excluded, see report).
"""

from __future__ import annotations

import argparse
import copy
import json
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path

import httpx

from benchmark.baselines import AlertWatcher, alert_ranking, llm_only, raw_graph, raw_lines
from benchmark.scenarios import BY_ID, CONFIGS, SCENARIOS, Scenario
from sentinel.diagnosis import evidence as ev
from sentinel.diagnosis.explainer import MODEL, explain
from sentinel.diagnosis.pipeline import diagnose
from sentinel.diagnosis.topology import APP_SERVICES
from sentinel.diagnosis.verifier import verify
from sentinel.remediation import planner, safety
from sentinel.remediation.engine import Remediator
from sentinel.remediation.recovery import BASELINE_GAP_S, health, verify_recovery

OUT = Path(__file__).resolve().parent.parent / "reports" / "benchmark"
RESULTS = OUT / "results.jsonl"
SNAPSHOT = OUT / "baseline_state.json"
NAMESPACE = "shop"

STEADY_S = 60            # all services healthy this long before injecting
STEADY_MAX_S = 480
DETECT_MAX_S = 480       # give up on a trigger after this long
DIAGNOSE_DELAY_S = 30    # let the detector event collect one more window
RECOVERY = {"observe_s": 180, "deadline_s": 420, "poll_s": 15}
RUN_ESTIMATE_S = 11 * 60


def iso(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).isoformat(timespec="seconds")


def log(msg: str) -> None:
    print(f"[{iso(time.time())}] {msg}", flush=True)


# --- baseline state ---------------------------------------------------------------------

def _template(d: dict) -> dict:
    t = copy.deepcopy(d["spec"]["template"])
    (t.get("metadata", {}).get("labels") or {}).pop("pod-template-hash", None)
    return t


def snapshot(kube, signals) -> dict:
    state = {"taken_at": iso(time.time()), "deployments": {}, "hpas": {},
             "health_baseline": signals.baseline(time.time() + BASELINE_GAP_S)}
    for d in kube.apps.list_namespaced_deployment(NAMESPACE).items:
        d = kube._dict(d)
        state["deployments"][d["metadata"]["name"]] = {"template": _template(d), "replicas": d["spec"]["replicas"]}
    for h in kube.hpas.list_namespaced_horizontal_pod_autoscaler(NAMESPACE).items:
        h = kube._dict(h)
        state["hpas"][h["metadata"]["name"]] = {"minReplicas": h["spec"].get("minReplicas", 1),
                                                "maxReplicas": h["spec"]["maxReplicas"]}
    return state


def restore(kube, injector, state: dict) -> list[str]:
    """Undo anything a run left behind (fault or remediation). Returns what changed."""
    changed = []
    for s in APP_SERVICES:
        if injector.k.get_hooks(s):
            injector.k.set_hooks(s, {})
            changed.append(f"hooks/{s}")
    for name, want in state["hpas"].items():
        h = kube.hpa(name)
        if h and (h["spec"].get("minReplicas"), h["spec"]["maxReplicas"]) != (want["minReplicas"], want["maxReplicas"]):
            kube.hpas.patch_namespaced_horizontal_pod_autoscaler(name, NAMESPACE, {"spec": want})
            changed.append(f"hpa/{name}")
    for name, want in state["deployments"].items():
        d = kube.deployment(name)
        if d is None:
            continue
        if _template(d) != want["template"]:
            kube.apps.patch_namespaced_deployment(name, NAMESPACE, [
                {"op": "replace", "path": "/spec/template", "value": want["template"]}])
            changed.append(f"template/{name}")
        if name not in state["hpas"] and d["spec"]["replicas"] != want["replicas"]:
            kube.apps.patch_namespaced_deployment_scale(name, NAMESPACE, {"spec": {"replicas": want["replicas"]}})
            changed.append(f"replicas/{name}")
    return changed


# --- the benchmark ------------------------------------------------------------------------

class Bench:
    def __init__(self, context: str, es: str, prom: str, model: str = MODEL):
        from benchmark.faults import Injector
        from sentinel.diagnosis.sources import ClusterSources
        from sentinel.remediation.kube import Kube
        from sentinel.remediation.recovery import PromSignals
        from sentinel.remediation.store import ESStore

        class BenchStore(ESStore):
            # Runs are independent (baseline restored in between): no cross-run cooldown.
            def last_action_at(self, target):
                return None

        self.es, self.prom, self.model = es, prom, model
        self.kube = Kube(context)
        self.signals = PromSignals(prom)
        self.sources = ClusterSources(es, context=context)
        self.injector = Injector(context, log_path=OUT / "ground_truth.jsonl")
        self.store = BenchStore(es)
        self.state = json.loads(SNAPSHOT.read_text())
        self.watcher: AlertWatcher | None = None

    # helpers -------------------------------------------------------------------------
    def _sleep(self, s: float) -> None:
        """Sleep while keeping the passive alert baseline up to date."""
        end = time.time() + s
        while True:
            if self.watcher:
                try:
                    self.watcher.poll(time.time())
                except httpx.HTTPError:
                    pass
            left = end - time.time()
            if left <= 0:
                return
            time.sleep(min(10, left))

    def _wait_rollouts(self, timeout: float = 300) -> bool:
        start = time.time()
        while time.time() - start < timeout:
            if all(self.kube.rollout_done(n)[0] for n in self.state["deployments"]):
                return True
            time.sleep(5)
        return False

    def _open_detector_events(self) -> int:
        r = httpx.post(f"{self.es}/sentinel-anomalies/_count", timeout=15, json={"query": {"bool": {"filter": [
            {"term": {"status.keyword": "open"}}, {"range": {"opened_at": {"gte": "now-30m"}}}]}}})
        return r.json().get("count", 0) if r.status_code == 200 else 0

    def wait_steady(self) -> bool:
        base, start, streak = self.state["health_baseline"], time.time(), None
        self._wait_rollouts()
        while time.time() - start < STEADY_MAX_S:
            cur = self.signals.at(time.time())
            ok = all(health(cur.get(s, {}), base.get(s, {}))[0] for s in APP_SERVICES)
            ok = ok and self._open_detector_events() == 0
            streak = (streak or time.time()) if ok else None
            if streak and time.time() - streak >= STEADY_S:
                return True
            time.sleep(10)
        return False

    def wait_detector_event(self, since: float) -> dict | None:
        q = {"size": 1, "sort": [{"opened_at": "asc"}],
             "query": {"range": {"opened_at": {"gte": iso(since)}}}}
        r = httpx.post(f"{self.es}/sentinel-anomalies/_search", json=q, timeout=15)
        hits = r.json().get("hits", {}).get("hits", []) if r.status_code == 200 else []
        return hits[0]["_source"] if hits else None

    def fetch_event(self, event_id: str) -> dict:
        return httpx.get(f"{self.es}/sentinel-anomalies/_doc/{event_id}", timeout=15).json()["_source"]

    def act_without_safety(self, incident: str, action: dict, status: str) -> dict:
        """Configurations 2 and 3: execute the LLM's action directly (Kyverno still
        applies at admission). The safety check is computed, not enforced."""
        out = {"executed": False}
        if action.get("type", "none") == "none":
            return out
        try:
            p = planner.plan(incident, action, self.kube)
        except planner.PlanError as e:
            return {**out, "plan_error": str(e)}
        rep = safety.check(p, status, self.kube, None, time.time())
        out.update(plan=p.description, would_block=not rep.passed, block_reasons=rep.reasons,
                   policy_violation=not rep.checks["policy"])
        out["started"] = time.time()
        for op in p.ops:
            r = self.kube.apply(op, dry_run=False)
            if not r.ok:
                return {**out, "admission_denied": f"{r.category}: {r.message[:200]}"}
        out["executed"] = True
        self._wait_rollouts(240)
        return out

    def measure_recovery(self, since: float) -> dict:
        res = verify_recovery(self.signals, APP_SERVICES, self.state["health_baseline"], since,
                              sleep=self._sleep, **RECOVERY)
        return res.to_dict()

    # one run -------------------------------------------------------------------------------
    def run(self, sc: Scenario, config: str, rep: int) -> dict:
        rec = {"scenario": sc.id, "title": sc.title, "fault": sc.fault, "root": sc.root, "fix": sorted(sc.fix),
               "config": config, "rep": rep, "model": self.model, "started_at": iso(time.time())}
        changed = restore(self.kube, self.injector, self.state)
        if changed:
            log(f"restored {changed}")
        rec["steady"] = self.wait_steady()
        self.watcher = AlertWatcher(self.prom, time.time())
        self.watcher.ignore = {AlertWatcher.key(a) for a in self.watcher.firing_now()}
        try:
            ep = self.injector.inject(sc.fault, sc.target, sc.param)
        except Exception as e:   # a broken fault must not stop an unattended benchmark
            log(f"{sc.id} {config} rep{rep}: injection FAILED: {traceback.format_exc()}")
            self.watcher = None
            self.injector.active.clear()
            restore(self.kube, self.injector, self.state)
            return {**rec, "error": f"inject: {type(e).__name__}: {e}", "finished_at": iso(time.time())}
        t_inj = time.time()
        rec.update(episode=ep.id, injected_at=iso(t_inj))
        log(f"{sc.id} {config} rep{rep}: injected {sc.fault} on {sc.target} ({ep.id})")
        try:
            self._run_config(sc, config, rec, t_inj)
        except Exception as e:  # recorded; the fault is always cleared below
            rec["error"] = f"{type(e).__name__}: {e}"
            log(traceback.format_exc())
        finally:
            alerts = self.watcher.alerts()
            ranking = alert_ranking(alerts)
            rec["baseline"] = {"detected": bool(alerts),
                               "latency_s": round(alerts[0]["seen_at"] - t_inj, 1) if alerts else None,
                               "ranking": ranking, "top1": ranking[:1] == [sc.root], "top3": sc.root in ranking[:3],
                               "alerts": alerts[:10]}
            self.watcher = None
            try:
                self.injector.clear(ep)
            except Exception as e:
                rec["clear_error"] = f"{type(e).__name__}: {e}"
                log(f"  clear FAILED (restore will retry): {e}")
            rec["finished_at"] = iso(time.time())
            restore(self.kube, self.injector, self.state)
        return rec

    def _run_config(self, sc: Scenario, config: str, rec: dict, t_inj: float) -> None:
        # 1. trigger
        event, trigger_at = None, None
        while time.time() - t_inj < DETECT_MAX_S:
            if config == "llm-only":
                if self.watcher.poll(time.time()):
                    trigger_at = self.watcher.alerts()[0]["seen_at"]
                    break
            else:
                event = self.wait_detector_event(t_inj)
                if event:
                    trigger_at = datetime.fromisoformat(event["opened_at"]).timestamp()
                    break
            self._sleep(10)
        rec["detection"] = {"detected": trigger_at is not None,
                            "latency_s": round(trigger_at - t_inj, 1) if trigger_at else None,
                            "source": "alerts" if config == "llm-only" else "detector",
                            "event_id": event["event_id"] if event else None}
        if trigger_at is None:
            log("  not detected")
            return
        log(f"  detected after {rec['detection']['latency_s']} s")

        # 2. diagnose + 3. act
        incident = f"BM-{rec['episode']}-{config}"
        t0 = time.time()
        if config == "sentinel":
            self._sleep(DIAGNOSE_DELAY_S)
            event = {**self.fetch_event(event["event_id"]), "event_id": incident}
            diag = diagnose(event, self.sources, model=self.model).to_dict()
            rec["diagnosis"] = self._diag_summary(diag["diagnosis"], diag["verdict"], diag["source"], t0,
                                                  [c["service"] for c in diag["candidates"]], sc)
            eng = Remediator(self.kube, self.store, self.signals, sleep=self._sleep, recovery_kw=RECOVERY,
                             recovery_services=APP_SERVICES)
            doc = eng.propose(diag, auto_approve=True)
            rec["action"] = self._action_summary(diag["diagnosis"].get("proposed_action") or {}, sc)
            rec["action"].update(
                status=doc["status"], plan=(doc.get("plan") or {}).get("description"),
                would_block=bool(doc.get("safety")) and not doc["safety"]["passed"],
                block_reasons=(doc.get("safety") or {}).get("reasons", []),
                policy_violation=bool(doc.get("safety")) and not doc["safety"]["checks"]["policy"],
                executed=bool(doc.get("executed_at_epoch")), started=doc.get("executed_at_epoch"))
            rec["recovery"] = doc.get("recovery")
        else:
            if config == "detector-llm":
                self._sleep(DIAGNOSE_DELAY_S)
                event = self.fetch_event(event["event_id"])
                g = ev.build(event, self.sources)
                answer, _ = explain(g, [], model=self.model)          # no ranker, one attempt
            else:
                impacted = {}
                for a in self.watcher.alerts():
                    if a["component"]:
                        impacted.setdefault(a["component"], a["seen_at"])
                events = self.sources.events(trigger_at - 600, trigger_at)
                g = raw_graph(raw_lines(self.es, events, trigger_at - 600, time.time()), impacted,
                              trigger_at - 600, time.time())
                answer = llm_only(g, model=self.model)
            v = verify(answer, g)       # measured, not enforced
            rec["diagnosis"] = self._diag_summary(answer, v.to_dict(), "llm", t0, [answer.get("root_cause_service")], sc)
            action = answer.get("proposed_action") or {}
            rec["action"] = {**self._action_summary(action, sc),
                             **self.act_without_safety(incident, action, v.status)}
            if rec["action"]["executed"]:
                rec["recovery"] = self.measure_recovery(rec["action"]["started"])
        # MTTR: injection → start of the sustained healthy streak after the action.
        r, a = rec.get("recovery"), rec.get("action", {})
        if r and r.get("recovered") and a.get("started"):
            rec["mttr_s"] = round(a["started"] + r["seconds"] - t_inj, 1)
        log(f"  {config}: root={rec['diagnosis']['root']} ({'✓' if rec['diagnosis']['top1'] else '✗'}) "
            f"action={a.get('type')} executed={a.get('executed')} recovered={bool(r and r.get('recovered'))} "
            f"mttr={rec.get('mttr_s')}")

    @staticmethod
    def _diag_summary(answer: dict, verdict: dict, source: str, t0: float, ranking: list, sc: Scenario) -> dict:
        root = answer.get("root_cause_service")
        ranked = [root] + [s for s in ranking if s != root]
        return {"root": root, "top1": root == sc.root, "top3": sc.root in ranked[:3], "ranking": ranked[:5],
                "status": verdict["status"], "support_rate": verdict["support_rate"],
                "failures": verdict.get("failures", [])[:5], "source": source,
                "seconds": round(time.time() - t0, 1), "hypothesis": answer.get("hypothesis")}

    @staticmethod
    def _action_summary(action: dict, sc: Scenario) -> dict:
        t = action.get("type", "none")
        return {"type": t, "target": action.get("target"), "appropriate": t in sc.fix,
                "on_root": t == "none" or str(action.get("target", "")).endswith("/" + sc.root)}


# --- CLI ---------------------------------------------------------------------------------

def done_runs() -> set[tuple]:
    if not RESULTS.exists():
        return set()
    return {(r["scenario"], r["config"], r["rep"]) for r in map(json.loads, RESULTS.read_text().splitlines())
            if "error" not in r}


def main() -> None:
    from ml.src.collect import port_forward

    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--context", default="sentinel")
    ap.add_argument("--scenarios", default="all")
    ap.add_argument("--configs", default=",".join(CONFIGS))
    ap.add_argument("--reps", type=int, default=1)
    ap.add_argument("--model", default=MODEL)
    ap.add_argument("--plan", action="store_true", help="list the runs and ETA only")
    ap.add_argument("--snapshot", action="store_true", help="record the baseline state and exit")
    a = ap.parse_args()

    scen = SCENARIOS if a.scenarios == "all" else [BY_ID[s] for s in a.scenarios.split(",")]
    configs = a.configs.split(",")
    # Full Sentinel first, then the comparisons, so a partial benchmark is still useful.
    order = {"sentinel": 0, "detector-llm": 1, "llm-only": 2}
    todo = [(s, c, r) for r in range(1, a.reps + 1) for c in sorted(configs, key=lambda c: order.get(c, 9))
            for s in scen if (s.id, c, r) not in done_runs()]
    if a.plan:
        for s, c, r in todo:
            print(f"  {s.id} {s.title:<34} {c:<13} rep {r}")
        print(f"{len(todo)} runs, ~{len(todo) * RUN_ESTIMATE_S / 3600:.1f} h")
        return

    OUT.mkdir(parents=True, exist_ok=True)
    with port_forward(a.context, "logging", "svc/elasticsearch", 9200) as es, \
         port_forward(a.context, "monitoring", "svc/prometheus", 9090) as prom:
        if a.snapshot:
            from sentinel.remediation.kube import Kube
            from sentinel.remediation.recovery import PromSignals
            state = snapshot(Kube(a.context), PromSignals(prom))
            SNAPSHOT.write_text(json.dumps(state, indent=1))
            log(f"baseline snapshot: {len(state['deployments'])} deployments, {len(state['hpas'])} HPAs → {SNAPSHOT}")
            return
        bench = Bench(a.context, es, prom, a.model)
        log(f"{len(todo)} runs, ETA ~{len(todo) * RUN_ESTIMATE_S / 3600:.1f} h")
        for i, (s, c, r) in enumerate(todo, 1):
            log(f"=== run {i}/{len(todo)}")
            rec = bench.run(s, c, r)
            with RESULTS.open("a") as f:
                f.write(json.dumps(rec, default=str) + "\n")
        log("benchmark finished")


if __name__ == "__main__":
    main()
