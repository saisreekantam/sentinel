"""The remediation loop: propose (plan + safety) → approve/reject → execute →
verify recovery → resolved, or undo + escalate. Every step is appended to the
incident's timeline and saved, so the record is the audit trail.
"""

from __future__ import annotations

import time
from datetime import datetime

from . import planner, safety
from .recovery import verify_recovery
from .store import now_iso

ROLLOUT_TIMEOUT_S = 240


class Remediator:
    def __init__(self, kube, store, signals, clock=time.time, sleep=time.sleep, recovery_kw: dict | None = None,
                 recovery_services: list[str] | None = None):
        self.kube, self.store, self.signals = kube, store, signals
        self.clock, self.sleep = clock, sleep
        self.recovery_kw = recovery_kw or {}
        self.recovery_services = recovery_services   # None: the incident's impacted services

    # --- helpers ---------------------------------------------------------------
    def _log(self, doc: dict, stage: str, detail: str, **extra) -> dict:
        doc.setdefault("timeline", []).append({"time": now_iso(self.clock()), "stage": stage,
                                               "detail": detail, **extra})
        self.store.put(doc)
        return doc

    def _status(self, doc: dict, status: str, detail: str, **extra) -> dict:
        doc["status"] = status
        return self._log(doc, status, detail, **extra)

    # --- 1. propose --------------------------------------------------------------
    def propose(self, diagnosis: dict, auto_approve: bool = False, approver: str = "auto") -> dict:
        """diagnosis: Diagnosis.to_dict() from sentinel.diagnosis.pipeline."""
        d, verdict = diagnosis["diagnosis"], diagnosis["verdict"]
        ev = diagnosis["evidence"]
        doc = {"incident": diagnosis["event_id"], "opened_at": now_iso(self.clock()),
               "root_cause": d.get("root_cause_service"), "hypothesis": d.get("hypothesis"),
               "diagnosis_source": diagnosis.get("source"), "diagnosis_status": verdict["status"],
               "support_rate": verdict["support_rate"], "proposed_action": d.get("proposed_action"),
               "impacted": sorted(ev.get("anomalous_services", {})), "onset": ev.get("onset"),
               "diagnosis": diagnosis}
        self._status(doc, "diagnosed", f"{verdict['status']} diagnosis via {diagnosis.get('source')}: "
                                       f"root cause {doc['root_cause']}")
        action = d.get("proposed_action") or {}
        if action.get("type", "none") == "none":
            return self._status(doc, "escalated", "no executable action proposed; a human investigates")

        try:
            p = planner.plan(doc["incident"], action, self.kube)
        except planner.PlanError as e:
            return self._status(doc, "escalated", f"cannot plan {action.get('type')}: {e}")
        doc["plan"] = p.to_dict()
        self._log(doc, "planned", p.description)

        report = safety.check(p, verdict["status"], self.kube,
                              self.store.last_action_at(p.target), self.clock())
        doc["safety"] = report.to_dict()
        if not report.passed:
            return self._status(doc, "blocked", "safety check failed: " + "; ".join(report.reasons))
        self._status(doc, "awaiting_approval", "safety check passed; waiting for approval")
        return self.approve(doc["incident"], approver) if auto_approve else doc

    # --- 2. decide -----------------------------------------------------------------
    def reject(self, incident: str, by: str, reason: str = "") -> dict:
        doc = self.store.get(incident)
        if not doc or doc.get("status") != "awaiting_approval":
            raise ValueError(f"{incident} is not awaiting approval")
        return self._status(doc, "rejected", f"rejected by {by}" + (f": {reason}" if reason else ""))

    def approve(self, incident: str, by: str) -> dict:
        doc = self.store.get(incident)
        if not doc or doc.get("status") != "awaiting_approval":
            raise ValueError(f"{incident} is not awaiting approval")
        self._log(doc, "approved", f"approved by {by}")
        # Re-check right before acting: the cluster may have changed since the proposal.
        p = planner.Plan(**doc["plan"])
        report = safety.check(p, doc["diagnosis_status"], self.kube,
                              self.store.last_action_at(p.target), self.clock())
        if not report.passed:
            doc["safety"] = report.to_dict()
            return self._status(doc, "blocked", "safety re-check at approval failed: " + "; ".join(report.reasons))
        return self._execute(doc, p)

    # --- 3. execute + verify -------------------------------------------------------
    def _apply_all(self, ops: list[dict]) -> str | None:
        for op in ops:
            r = self.kube.apply(op, dry_run=False)
            if not r.ok:
                return f"{op['kind']}/{op['name']}: {r.category} {r.message}"
        return None

    def _wait_rollout(self, name: str) -> tuple[bool, str]:
        start = self.clock()
        while True:
            done, msg = self.kube.rollout_done(name)
            if done or self.clock() - start > ROLLOUT_TIMEOUT_S:
                return done, msg
            self.sleep(5)

    def _execute(self, doc: dict, p: planner.Plan) -> dict:
        self._status(doc, "executing", p.description)
        started = self.clock()
        doc["executed_at_epoch"] = started
        err = self._apply_all(p.ops)
        if err:
            return self._status(doc, "escalated", f"apply failed: {err}")
        done, msg = self._wait_rollout(p.target)
        self._log(doc, "rolled_out" if done else "rollout_stuck", msg)

        services = self.recovery_services or list(doc["impacted"]) or [p.target]
        onset = datetime.fromisoformat(doc["onset"]).timestamp() if doc.get("onset") else None
        base = self.signals.baseline(onset) if onset else {}
        self._status(doc, "verifying", f"watching {services} against their pre-incident baseline")
        res = verify_recovery(self.signals, services, base, started, clock=self.clock, sleep=self.sleep,
                              **self.recovery_kw)
        doc["recovery"] = res.to_dict()
        if res.recovered:
            doc["resolved_at"] = now_iso(self.clock())
            return self._status(doc, "resolved", f"recovered {res.seconds:.0f} s after the change; {res.reason}")

        if not p.inverse:
            return self._status(doc, "escalated", f"{res.reason}; nothing to undo, escalated to a human")
        err = self._apply_all(p.inverse)
        if err:
            return self._status(doc, "escalated", f"{res.reason}; undo FAILED ({err}); escalated to a human")
        self._wait_rollout(p.target)
        return self._status(doc, "rolled_back", f"{res.reason}; change undone, escalated to a human")
