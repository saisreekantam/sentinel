"""Fault injection for the Sentinel benchmark.

Every fault is a pair of actions, inject() and clear(), against the Kubernetes
API. clear() restores exactly what inject() changed, so scenarios can run back
to back from the same baseline. Each injection is appended to a ground-truth
log (JSONL), which later labels the training and evaluation data.

    python -m benchmark.faults list
    python -m benchmark.faults inject latency --service payments --param 600 --duration 180
    python -m benchmark.faults clear-all

Fault hooks (latency, errors, CPU burn, memory leak) are set through each
service's `<service>-faults` ConfigMap; the shop reloads it without a restart.
Other faults change Kubernetes objects directly (scale, image, env, HPA).
"""

from __future__ import annotations

import argparse
import copy
import json
import subprocess
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from kubernetes import client, config

NAMESPACE = "shop"
SERVICES = ["frontend", "orders", "payments", "inventory"]
DEFAULT_LOG = Path(__file__).resolve().parent.parent / "ml" / "data" / "raw" / "ground_truth.jsonl"


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass
class Episode:
    """One injected fault: what, where, when. This is the ground truth."""

    fault: str
    service: str  # the root-cause component
    params: dict
    id: str = field(default_factory=lambda: "EP-" + uuid.uuid4().hex[:8])
    injected_at: str = ""
    cleared_at: str = ""


class Cluster:
    def __init__(self, context: str = "sentinel"):
        self.context = context
        config.load_kube_config(context=context)
        self.core = client.CoreV1Api()
        self.apps = client.AppsV1Api()
        self.autoscaling = client.AutoscalingV2Api()

    # Fault hook ConfigMaps --------------------------------------------------
    def set_hooks(self, service: str, hooks: dict) -> None:
        body = {"data": {"faults.json": json.dumps(hooks)}}
        self.core.patch_namespaced_config_map(f"{service}-faults", NAMESPACE, body)

    def get_hooks(self, service: str) -> dict:
        cm = self.core.read_namespaced_config_map(f"{service}-faults", NAMESPACE)
        return json.loads((cm.data or {}).get("faults.json") or "{}")

    # Deployments -------------------------------------------------------------
    def deployment(self, name: str):
        return self.apps.read_namespaced_deployment(name, NAMESPACE)

    def patch_deployment(self, name: str, body: dict) -> None:
        self.apps.patch_namespaced_deployment(name, NAMESPACE, body)

    def scale(self, name: str, replicas: int) -> None:
        self.apps.patch_namespaced_deployment_scale(name, NAMESPACE, {"spec": {"replicas": replicas}})

    def container_env(self, name: str) -> list[dict]:
        c = self.deployment(name).spec.template.spec.containers[0]
        return [{"name": e.name, "value": e.value} for e in (c.env or []) if e.value is not None]

    def set_env(self, name: str, key: str, value: str) -> None:
        # Strategic merge on the env list, keyed by name.
        self.patch_deployment(name, {"spec": {"template": {"spec": {"containers": [
            {"name": name, "env": [{"name": key, "value": value}]}]}}}})

    def hpa(self, name: str):
        return self.autoscaling.read_namespaced_horizontal_pod_autoscaler(name, NAMESPACE)

    def patch_hpa(self, name: str, body: dict) -> None:
        self.autoscaling.patch_namespaced_horizontal_pod_autoscaler(name, NAMESPACE, body)


# --- Fault types -------------------------------------------------------------
# Each returns (inject, clear) closures. `param` is the fault's intensity.

def _hook(key: str, cast=float):
    def make(k: Cluster, service: str, param):
        before = {}

        def inject():
            before.update(k.get_hooks(service))
            k.set_hooks(service, {**before, key: cast(param)})

        def clear():
            k.set_hooks(service, before)

        return inject, clear
    return make


def _redis_down(k: Cluster, service: str, param):
    before = {}

    def inject():
        before["replicas"] = k.deployment("redis").spec.replicas
        k.scale("redis", 0)

    def clear():
        k.scale("redis", before.get("replicas", 1))

    return inject, clear


def _db_pool(k: Cluster, service: str, param):
    """Bad config: shrink the DB connection pool and its wait timeout (a rollout)."""
    before = {}

    def inject():
        env = {e["name"]: e["value"] for e in k.container_env(service)}
        before.update(pool=env.get("DB_POOL_SIZE", "10"), timeout=env.get("DB_POOL_TIMEOUT", "5"))
        k.set_env(service, "DB_POOL_SIZE", str(int(param)))
        k.set_env(service, "DB_POOL_TIMEOUT", "0.2")

    def clear():
        k.set_env(service, "DB_POOL_SIZE", before.get("pool", "10"))
        k.set_env(service, "DB_POOL_TIMEOUT", before.get("timeout", "5"))

    return inject, clear


def _bad_image(k: Cluster, service: str, param):
    """Deploy an image tag that doesn't exist. maxUnavailable=0 keeps old pods serving."""
    before = {}

    def inject():
        c = k.deployment(service).spec.template.spec.containers[0]
        before["image"] = c.image
        repo = c.image.rsplit(":", 1)[0]
        k.patch_deployment(service, {"spec": {"template": {"spec": {"containers": [
            {"name": service, "image": f"{repo}:does-not-exist"}]}}}})

    def clear():
        k.patch_deployment(service, {"spec": {"template": {"spec": {"containers": [
            {"name": service, "image": before["image"]}]}}}})

    return inject, clear


def _crash_loop(k: Cluster, service: str, param):
    """A rollout whose new pods exit immediately (bad start command)."""
    def inject():
        k.patch_deployment(service, {"spec": {"template": {"spec": {"containers": [
            {"name": service, "command": ["sh", "-c", "echo 'fatal: missing config' >&2; exit 1"]}]}}}})

    def clear():
        # JSON patch: remove the override so the image's own command runs again.
        # Nothing to remove if a remediation (rollback) already did it.
        if not k.deployment(service).spec.template.spec.containers[0].command:
            return
        k.apps.api_client.call_api(
            f"/apis/apps/v1/namespaces/{NAMESPACE}/deployments/{service}", "PATCH",
            body=[{"op": "remove", "path": "/spec/template/spec/containers/0/command"}],
            header_params={"Content-Type": "application/json-patch+json"},
            auth_settings=["BearerToken"], response_type="object")

    return inject, clear


def _hpa_cap(k: Cluster, service: str, param):
    """HPA misconfiguration: cap max replicas (usually combined with load)."""
    before = {}

    def inject():
        h = k.hpa(service)
        before.update(min=h.spec.min_replicas, max=h.spec.max_replicas)
        k.patch_hpa(service, {"spec": {"minReplicas": 1, "maxReplicas": int(param)}})

    def clear():
        k.patch_hpa(service, {"spec": {"minReplicas": before["min"], "maxReplicas": before["max"]}})

    return inject, clear


def _traffic_spike(k: Cluster, service: str, param):
    """Multiply background traffic (scales the traffic generator)."""
    before = {}

    def inject():
        before["replicas"] = k.deployment("traffic-generator").spec.replicas
        k.scale("traffic-generator", int(param))

    def clear():
        k.scale("traffic-generator", before.get("replicas", 1))

    return inject, clear


def _bad_deploy(k: Cluster, service: str, param):
    """A buggy release: a new image tag whose build fails a fraction of requests.

    The "new build" is the current image re-tagged inside minikube (no registry
    push), rolled out with the bug switched on through FAULT_ERROR_RATE. To
    Sentinel it is indistinguishable from a real deploy: new image, new revision.
    """
    before = {}

    def inject():
        c = k.deployment(service).spec.template.spec.containers[0]
        before["image"] = c.image
        bad = f"{c.image}-r{uuid.uuid4().hex[:4]}"
        subprocess.run(["minikube", "-p", k.context, "ssh", "--", "docker", "tag", c.image, bad], check=True,
                       capture_output=True)
        k.patch_deployment(service, {"spec": {"template": {"spec": {"containers": [
            {"name": service, "image": bad, "env": [{"name": "FAULT_ERROR_RATE", "value": str(param)}]}]}}}})

    def clear():
        k.patch_deployment(service, {"spec": {"template": {"spec": {"containers": [
            {"name": service, "image": before["image"],
             "env": [{"name": "FAULT_ERROR_RATE", "$patch": "delete"}]}]}}}})

    return inject, clear


_HOG = """
psql -U shop -d shop -qAtc "DO \\$\\$ BEGIN IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'dbhog')
  THEN CREATE ROLE dbhog LOGIN; END IF; END \\$\\$; GRANT CONNECT ON DATABASE shop TO dbhog;" >/dev/null
cat > /tmp/db-hog.sh <<'SH'
echo $$ >> /tmp/db-hog.pids
while true; do
  PGAPPNAME=db-hog psql -U dbhog -d shop -qAtc "select pg_sleep({hold})" >/dev/null 2>&1
  sleep 1
done
SH
for i in $(seq {n}); do setsid sh /tmp/db-hog.sh >/dev/null 2>&1 < /dev/null & done
sleep 5
psql -U shop -d shop -qAtc "select count(pg_terminate_backend(pid)) from pg_stat_activity
  where datname = 'shop' and usename = 'shop' and pid <> pg_backend_pid()"
"""
_UNHOG = """
[ -f /tmp/db-hog.pids ] && kill $(cat /tmp/db-hog.pids) 2>/dev/null; rm -f /tmp/db-hog.pids /tmp/db-hog.sh
for i in 1 2 3 4 5 6 7 8 9 10; do
  psql -U shop -d shop -qAtc "select count(pg_terminate_backend(pid)) from pg_stat_activity
    where application_name = 'db-hog'" && break
  sleep 2
done
"""


def _db_hog(k: Cluster, service: str, param):
    """DB connection exhaustion: a rogue client takes every non-reserved
    Postgres connection slot, and existing app connections are cut. The shop
    services (superuser) are left fighting over the 3 reserved slots.
    Root cause: postgres. The sleeps end by themselves after `hold` seconds."""
    def run(script):
        subprocess.run(["kubectl", "--context", k.context, "-n", NAMESPACE, "exec", "postgres-0",
                        "-c", "postgres", "--", "sh", "-c", script], check=True, capture_output=True)

    def inject():
        run(_HOG.replace("{n}", str(int(param))).replace("{hold}", "900"))

    def clear():
        run(_UNHOG)

    return inject, clear


def _hpa_misconfig(k: Cluster, service: str, param):
    """HPA misconfiguration under load: HPA capped at 1 replica while traffic
    triples. Root cause: the service whose HPA is capped."""
    cap, spike = _hpa_cap(k, service, 1), _traffic_spike(k, service, param)

    def inject():
        cap[0]()
        spike[0]()

    def clear():
        spike[1]()
        cap[1]()

    return inject, clear


FAULTS = {
    # name: (factory, default param, description)
    "latency": (_hook("latency_ms", int), 600, "add latency (ms) to every request"),
    "errors": (_hook("error_rate"), 0.3, "fail a fraction of requests with HTTP 500"),
    "cpu": (_hook("cpu_burn_ms", int), 120, "burn CPU (ms) on every request"),
    "leak": (_hook("leak_kb_per_request", int), 256, "leak memory (KB) per request"),
    "redis-down": (_redis_down, 0, "scale Redis to zero (dependency down)"),
    "db-pool": (_db_pool, 1, "bad config: DB pool size N, 200 ms pool timeout"),
    "bad-image": (_bad_image, 0, "roll out a nonexistent image tag"),
    "crash-loop": (_crash_loop, 0, "roll out pods that exit at start"),
    "hpa-cap": (_hpa_cap, 1, "cap the HPA at N replicas"),
    "traffic-spike": (_traffic_spike, 6, "scale the traffic generator to N replicas"),
    "bad-deploy": (_bad_deploy, 0.3, "roll out a new image tag with a bug failing a fraction N of requests"),
    "db-hog": (_db_hog, 97, "a rogue client holds N Postgres connections (exhaustion)"),
    "hpa-misconfig": (_hpa_misconfig, 3, "HPA capped at 1 replica while traffic runs at N× (generator replicas)"),
}


class Injector:
    def __init__(self, context: str = "sentinel", log_path: Path = DEFAULT_LOG):
        self.k = Cluster(context)
        self.log_path = log_path
        self.active: list[tuple[Episode, callable]] = []

    def inject(self, fault: str, service: str, param=None) -> Episode:
        factory, default, _ = FAULTS[fault]
        param = default if param is None else param
        # Faults whose root cause isn't the named service.
        root = {"redis-down": "redis", "db-hog": "postgres"}.get(fault, service)
        ep = Episode(fault=fault, service=root, params={"param": param, "target": service})
        do, undo = factory(self.k, service, param)
        do()
        ep.injected_at = now()
        self.active.append((ep, undo))
        return ep

    def clear(self, ep: Episode) -> None:
        for i, (e, undo) in enumerate(self.active):
            if e.id == ep.id:
                undo()
                e.cleared_at = now()
                self._record(e)
                del self.active[i]
                return

    def clear_all(self) -> None:
        for ep, _ in list(reversed(self.active)):
            self.clear(ep)

    def _record(self, ep: Episode) -> None:
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        with self.log_path.open("a") as f:
            f.write(json.dumps(asdict(ep)) + "\n")


def reset_baseline(context: str = "sentinel") -> None:
    """Best-effort reset: all fault hooks off, Redis and the traffic generator at 1."""
    k = Cluster(context)
    for s in SERVICES:
        k.set_hooks(s, {})
    k.scale("redis", 1)
    k.scale("traffic-generator", 1)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--context", default="sentinel")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list")
    sub.add_parser("clear-all", help="reset hooks, Redis and traffic to the baseline")
    p = sub.add_parser("inject", help="inject, wait, clear, record ground truth")
    p.add_argument("fault", choices=FAULTS)
    p.add_argument("--service", default="payments", choices=SERVICES)
    p.add_argument("--param", type=float)
    p.add_argument("--duration", type=int, default=180, help="seconds before clearing")
    p.add_argument("--log", type=Path, default=DEFAULT_LOG, help="ground-truth JSONL to append to")
    a = ap.parse_args()

    if a.cmd == "list":
        for name, (_, default, desc) in FAULTS.items():
            print(f"  {name:14} {desc} (default {default})")
    elif a.cmd == "clear-all":
        reset_baseline(a.context)
        print("baseline restored")
    else:
        inj = Injector(a.context, log_path=a.log)
        ep = inj.inject(a.fault, a.service, a.param)
        print(f"{ep.id}: {a.fault} on {ep.service} at {ep.injected_at}; clearing in {a.duration}s")
        try:
            time.sleep(a.duration)
        finally:
            inj.clear(ep)
            print(f"{ep.id}: cleared at {ep.cleared_at}")


if __name__ == "__main__":
    main()
