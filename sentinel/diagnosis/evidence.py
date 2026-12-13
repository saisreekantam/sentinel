"""Evidence graph: typed, timestamped, ID'd evidence items for one incident.

Item types (PROJECT.md §5.2):
  metric_anomaly  a service the detector flagged (score, top features, first seen)
  deploy          a rollout that changed the image
  config_change   a rollout that changed only env / command / resources
  rollout_health  a rollout whose new pods are not becoming ready
  k8s_event       Warning events (BackOff, Unhealthy, Failed …) and scaling to zero
  pod_termination a container that died (OOMKilled, Error) in the window
  log_pattern     an ERROR/WARNING message that is new or spiking vs the baseline

Items get stable IDs (EV-001 …) in time order. The LLM may only cite these IDs;
the verifier checks every citation against this graph.

Builders take plain records (see sources.py for where they come from), so
they're testable without a cluster. The fault-hook ConfigMaps the benchmark
uses are deliberately *not* a source: they are the injection mechanism, and
reading them would leak the answer.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone

from .topology import DEPENDS_ON

_POD = re.compile(r"^(frontend|orders|payments|inventory|redis|postgres)(-|$)")


def service_of(name: str) -> str | None:
    m = _POD.match(name or "")
    return m.group(1) if m else None


def iso(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).isoformat(timespec="seconds")


@dataclass
class Evidence:
    type: str
    service: str
    ts: float              # when it started / first seen (epoch seconds)
    summary: str
    attrs: dict = field(default_factory=dict)
    id: str = ""

    def to_dict(self) -> dict:
        d = asdict(self)
        d["time"] = iso(self.ts)
        return d


@dataclass
class EvidenceGraph:
    window_start: float
    window_end: float
    onset: float                     # first anomalous window
    items: list[Evidence] = field(default_factory=list)
    anomalous: dict[str, float] = field(default_factory=dict)   # service → first anomalous ts

    def finalize(self) -> "EvidenceGraph":
        self.items.sort(key=lambda e: (e.ts, e.type, e.service))
        for i, e in enumerate(self.items, 1):
            e.id = f"EV-{i:03d}"
        return self

    def get(self, ev_id: str) -> Evidence | None:
        return next((e for e in self.items if e.id == ev_id), None)

    def for_service(self, service: str) -> list[Evidence]:
        return [e for e in self.items if e.service == service]

    def edges(self) -> list[tuple[str, str, str]]:
        """(source, relation, target) triples: dependencies + evidence → service."""
        out = [(a, "depends_on", b) for a, bs in DEPENDS_ON.items() for b in bs]
        out += [(e.id, "observed_on", e.service) for e in self.items]
        return out

    def to_dict(self) -> dict:
        return {"window_start": iso(self.window_start), "window_end": iso(self.window_end),
                "onset": iso(self.onset),
                "anomalous_services": {s: iso(t) for s, t in self.anomalous.items()},
                "items": [e.to_dict() for e in self.items], "edges": self.edges()}


# --- builders ------------------------------------------------------------------

def from_detector(event: dict) -> tuple[dict[str, float], list[Evidence]]:
    """metric_anomaly items from a detector event (sentinel-anomalies)."""
    first = {s: datetime.fromisoformat(t).timestamp()
             for s, t in event.get("service_first_anomalous", {}).items()}
    items = []
    for svc, t in first.items():
        peak = event.get("service_peak", {}).get(svc, {})
        feats = peak.get("top_features", [])
        desc = ", ".join(f"{f['feature']} {f['value']} (normal {f['normal']})" for f in feats[:3])
        items.append(Evidence("metric_anomaly", svc, t,
                              f"{svc} anomalous from {iso(t)[11:19]}; peak score {peak.get('score')}: {desc}",
                              {"peak_score": peak.get("score"), "top_features": feats}))
    return first, items


def _template_diff(old: dict, new: dict) -> tuple[str, list[str]]:
    """Kind of change and a readable list of differences between pod templates."""
    changes, kind = [], "config_change"
    if old.get("image") != new.get("image"):
        kind = "deploy"
        changes.append(f"image {old.get('image', '?').rsplit(':', 1)[-1]}→{new.get('image', '?').rsplit(':', 1)[-1]}")
    oe, ne = old.get("env", {}), new.get("env", {})
    for k in sorted(set(oe) | set(ne)):
        if oe.get(k) != ne.get(k) and k not in ("GIT_SHA", "BUILD_NUMBER"):
            changes.append(f"env {k} {oe.get(k, '∅')}→{ne.get(k, '∅')}")
    if old.get("command") != new.get("command"):
        changes.append(f"command {old.get('command') or 'default'}→{new.get('command') or 'default'}")
    if old.get("resources") != new.get("resources"):
        changes.append(f"resources {old.get('resources')}→{new.get('resources')}")
    return kind, changes


def from_rollouts(replicasets: list[dict], start: float, end: float) -> list[Evidence]:
    """deploy / config_change / rollout_health from ReplicaSet revisions.

    replicasets: {deployment, revision, created, template{image, env, command,
    resources}, desired, ready, change_cause}
    """
    items = []
    by_dep: dict[str, list[dict]] = {}
    for rs in replicasets:
        by_dep.setdefault(rs["deployment"], []).append(rs)
    for dep, revs in by_dep.items():
        revs.sort(key=lambda r: r["revision"])
        for prev, cur in zip(revs, revs[1:]):
            if not (start <= cur["created"] <= end):
                continue
            kind, changes = _template_diff(prev["template"], cur["template"])
            if not changes:
                continue
            svc = service_of(dep) or dep
            items.append(Evidence(kind, svc, cur["created"],
                                  f"{dep} rolled out revision {cur['revision']}: " + "; ".join(changes),
                                  {"deployment": dep, "revision": cur["revision"],
                                   "previous_revision": prev["revision"], "changes": changes,
                                   "change_cause": cur.get("change_cause", "")}))
            if cur.get("desired", 0) > 0 and cur.get("ready", 0) < cur["desired"] and cur is revs[-1]:
                items.append(Evidence("rollout_health", svc, cur["created"] + 1,
                                      f"{dep} revision {cur['revision']}: {cur.get('ready', 0)}/{cur['desired']} new pods ready",
                                      {"deployment": dep, "revision": cur["revision"]}))
    return items


_WARN_REASONS = {"BackOff", "Unhealthy", "Failed", "FailedScheduling", "OOMKilling", "Evicted",
                 "FailedMount", "ErrImagePull", "ImagePullBackOff", "FailedCreate"}


def from_events(events: list[dict], start: float, end: float) -> list[Evidence]:
    """k8s_event items: Warning events, and any Deployment scaled to zero.

    events: {type, reason, message, object_kind, object_name, first, last, count}
    """
    grouped: dict[tuple, dict] = {}
    # A rollout also scales its old ReplicaSet to 0; only a Deployment that
    # was scaled down without scaling another ReplicaSet up really went to zero.
    rolled = {service_of(e["object_name"]) for e in events
              if e["reason"] == "ScalingReplicaSet" and "Scaled up" in e["message"]
              and e["last"] >= start and e["first"] <= end}
    for e in events:
        svc = service_of(e["object_name"])
        if not svc or e["last"] < start or e["first"] > end:
            continue
        scaled_to_zero = (e["reason"] == "ScalingReplicaSet" and svc not in rolled
                          and re.search(r"to 0\b", e["message"]))
        if not (e["type"] == "Warning" and e["reason"] in _WARN_REASONS) and not scaled_to_zero:
            continue
        key = (svc, e["reason"])
        g = grouped.setdefault(key, {**e, "count": 0, "first": e["first"]})
        g["count"] += e.get("count", 1)
        g["first"] = min(g["first"], e["first"])
    return [Evidence("k8s_event", svc, g["first"],
                     f"{g['reason']} on {g['object_kind'].lower()} {g['object_name']} (×{g['count']}): {g['message'][:160]}",
                     {"reason": g["reason"], "count": g["count"], "object": g["object_name"],
                      "scaled_to_zero": bool(g["reason"] == "ScalingReplicaSet" and svc not in rolled
                                             and re.search(r"to 0\b", g["message"]))})
            for (svc, _), g in grouped.items()]


def from_terminations(terms: list[dict], start: float, end: float) -> list[Evidence]:
    """pod_termination items. terms: {pod, container, reason, exit_code, finished, restarts}"""
    out = []
    for t in terms:
        svc = service_of(t["pod"])
        if svc and start <= t["finished"] <= end and t["reason"] != "Completed":
            out.append(Evidence("pod_termination", svc, t["finished"],
                                f"{t['pod']} container {t['container']} terminated: {t['reason']} "
                                f"(exit {t['exit_code']}, {t['restarts']} restarts)",
                                {k: t[k] for k in ("pod", "reason", "exit_code", "restarts")}))
    return out


def from_logs(patterns: list[dict], window_s: float, baseline_s: float,
              min_count: int = 3, spike: float = 3.0) -> list[Evidence]:
    """log_pattern items: messages new or spiking compared with the baseline period.

    patterns: {service, level, message, count, baseline_count, first, sample{...}}
    Structured logging makes each message a template already (variable parts
    live in fields), so no template mining is needed for the shop's logs.
    """
    out = []
    for p in patterns:
        rate = p["count"] / window_s
        base = p.get("baseline_count", 0) / baseline_s if baseline_s else 0
        if p["count"] < min_count or rate <= spike * base:
            continue
        sample = p.get("sample", {})
        target = sample.get("target_service")
        detail = f" → {target}" if target else ""
        if sample.get("error"):
            detail += f" ({str(sample['error'])[:80]})"
        new = "new" if not p.get("baseline_count") else f"×{rate / base:.0f} vs baseline"
        out.append(Evidence("log_pattern", p["service"], p["first"],
                            f"{p['service']} {p['level']} \"{p['message']}\"{detail}: {p['count']} lines ({new})",
                            {"message": p["message"], "level": p["level"], "count": p["count"],
                             "baseline_count": p.get("baseline_count", 0), "target_service": target,
                             "sample": sample}))
    return out


def build(event: dict, sources, lookback_s: int = 900, baseline_s: int = 1500) -> EvidenceGraph:
    """Assemble the evidence graph for one detector event."""
    first, anomalies = from_detector(event)
    onset = min(first.values()) if first else datetime.fromisoformat(event["opened_at"]).timestamp()
    end = datetime.fromisoformat(event.get("last_window_end") or event["opened_at"]).timestamp()
    start = onset - lookback_s
    g = EvidenceGraph(start, end, onset, anomalies, first)
    g.items += from_rollouts(sources.replicasets(), start, end)
    g.items += from_events(sources.events(start, end), start, end)
    g.items += from_terminations(sources.terminations(start, end), start, end)
    # Logs: from just before onset (symptoms), compared with a quiet baseline before that.
    log_start = onset - 120
    g.items += from_logs(sources.log_patterns(log_start, end, log_start - baseline_s, log_start),
                         window_s=max(end - log_start, 60), baseline_s=baseline_s)
    return g.finalize()
