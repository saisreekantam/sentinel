# Sentinel

Evidence-verified root cause analysis and safe remediation for Kubernetes,
built on a complete DevOps pipeline. Project design: [PROJECT.md](PROJECT.md).

**Team:** Sreekantam Sai Venkat (IMT2023501, [@saisreekantam](https://github.com/saisreekantam)) · Aditya Reddy (IMT2023114, [@Adityareddy106](https://github.com/Adityareddy106))

**Status: all six phases built.** The shop application, CI/CD, Kubernetes
deployment, ELK logging, Vault secrets, Prometheus/Grafana monitoring, Kyverno
policies and HPA load testing (phases 1–2); the ML anomaly detector with
DVC/MLflow and a quality gate (3); evidence-verified diagnosis (4); guarded
remediation with an incident page (5); and the fault benchmark (6).
Full report (PDF): [docs/techtitan_imt2023501_report.pdf](docs/techtitan_imt2023501_report.pdf) · short text version: [docs/REPORT.md](docs/REPORT.md).

## What's here

```
apps/                     shop microservices (Python / FastAPI)
  shopcommon/             shared: JSON logging, Prometheus metrics, request ids, fault hooks
  frontend/ orders/ payments/ inventory/
  Dockerfile              one image recipe for every service (--build-arg SERVICE=…)
tests/integration/        end-to-end tests against real Postgres + Redis
docker-compose.yml        local stack; docker-compose.ci.yml exposes services for tests
ansible/                  roles: k8s_base, vault, kyverno, shop_data, elk, monitoring, shop_app
  site.yml                full platform bring-up (+ guardrail self-test)
  deploy.yml              app deploy (what Jenkins runs)
k8s/                      background traffic generator, Locust load test
Jenkinsfile               the CI/CD pipeline
scripts/                  test runner, dashboard generators, guardrail check, load test,
                          Vault login helper for Jenkins
ml/                       detector training: collect → DVC → featurize → train → evaluate → gate
Jenkinsfile.ml            the MLOps pipeline (retrain, gate, build detector, deploy)
sentinel/
  detector/               anomaly detector service (Isolation Forest + robust z-scores)
  diagnosis/              evidence graph, ranker, LLM explainer, deterministic verifier
  remediation/            planner, safety checks, executor, recovery verifier, audit store
  ui/                     incident page (FastAPI) with approve / reject
benchmark/                fault injector, 12 scenarios, baselines, runner, report
```

### The shop

| Service | Does | Depends on |
|---|---|---|
| frontend | storefront page; footer shows the running commit and build | orders, inventory |
| orders | order flow: reserve stock → charge → record; releases stock if payment fails | inventory, payments, postgres |
| payments | mock card charges, idempotent per order (declines cards ending 0000) | postgres, redis |
| inventory | catalogue and atomic stock reservations | postgres, redis (cache) |

Every service logs one JSON object per line (`service`, `level`, `git_sha`,
`request_id`, `status`, `latency_ms`, …), exposes `/metrics`, `/healthz`,
`/readyz`, `/version`, and has fault hooks (latency, error rate, CPU burn,
memory leak) read from a ConfigMap. The faults are for Sentinel's benchmark.

## Pipeline

```
git push → GitHub webhook → Jenkins
  1. unit tests (pytest, JUnit report)
  2. build 4 images tagged with the commit SHA
  3. integration tests: the new images + Postgres + Redis in a throwaway Compose project
  4. push to Docker Hub (credentials fetched from Vault with an AppRole)
  5. ansible-playbook deploy.yml → Kubernetes rolling update (maxUnavailable: 0)
  6. verify every service reports the new commit
```

Measured: a rolling update under continuous traffic served **653/653 requests
with no errors**.

## Running it

Prerequisites: Docker Desktop (give it ≥ 12 GB of memory and 8 CPUs), minikube,
Ansible with the `kubernetes.core` collection, Python 3.12 (via `uv`).

```bash
make test                 # unit tests (creates .venv)
make compose-up           # local shop at http://localhost:8088
make integration          # end-to-end tests on a fresh stack

make cluster              # minikube profile "sentinel" (6 CPU, 9 GB, metrics-server)
make images-minikube      # build images inside minikube, no registry needed
make platform             # Ansible: Vault, Kyverno, Postgres, Redis, ELK, Prometheus, Grafana, shop
make traffic              # background traffic
make shop                 # open the storefront
make kibana               # Kibana → dashboard "Sentinel Shop — Application Logs"
make grafana              # Grafana → dashboard "Sentinel Shop — Metrics"
make prometheus           # Prometheus → Alerts (the baseline alert rules)
make load-test            # Locust load test; HPA scaling recorded in reports/hpa-scaling.csv
make guardrails           # Kyverno + RBAC checks via server-side dry-runs
make vault-unseal         # after a cluster restart (deploy.yml also does this)
```

### Jenkins setup (one time)

1. Plugins: Pipeline, Git, GitHub, JUnit, Credentials Binding, Timestamper.
2. Store the Docker Hub token in Vault once:
   `cd ansible && DOCKERHUB_USERNAME=<user> DOCKERHUB_TOKEN=<token> ansible-playbook site.yml --tags vault`.
   Then add the Jenkins credential `vault-approle` (Username with password:
   username = `role_id`, password = `secret_id` from `~/.sentinel/jenkins-approle.json`).
   Jenkins never holds the Docker Hub token itself.
3. New Pipeline job → "Pipeline script from SCM" → this repo → `Jenkinsfile`.
   Tick **GitHub hook trigger for GITScm polling**.
4. GitHub repo → Settings → Webhooks → `https://<tunnel>/github-webhook/`
   (Jenkins runs locally, so expose it with ngrok or smee; `pollSCM` is the fallback).
5. Jenkins needs the `sentinel` kube context (same macOS user, so `~/.kube/config` works).

Here Jenkins runs locally on http://localhost:8090 (the incident page uses 8091).
There are two jobs: `sentinel` runs `Jenkinsfile` and `sentinel-ml` runs
`Jenkinsfile.ml`. The webhook arrives through `ngrok http 8090`.

## Logs

Filebeat (DaemonSet) → Logstash (parses the JSON into `app.*`) → Elasticsearch
(`shop-logs-*`, other pods in `k8s-logs-*`) → Kibana. Ansible imports the dashboard
automatically. It has requests and errors per service, p95 latency, status codes,
order outcomes, top error messages, the commit each service is running, and an
error log table.

Regenerate the dashboard after editing it:
`python3 scripts/gen_kibana_dashboard.py > ansible/roles/elk/files/kibana/shop-dashboard.ndjson`

## Secrets (HashiCorp Vault)

Vault runs in the cluster (namespace `vault`, file storage, Agent Injector).
The `vault` role initialises it on first run, unseals it on every run, and
generates the credentials itself, so they never pass through Ansible or Git:

| Secret | Path | Read by |
|---|---|---|
| Postgres password | `secret/shop/postgres` | Postgres, orders, payments, inventory (Kubernetes auth role `shop-db`) |
| Grafana admin password | `secret/monitoring/grafana` | Grafana (role `grafana`) |
| Docker Hub token | `secret/ci/dockerhub` | Jenkins (AppRole `jenkins`, 15-minute tokens) |

Pods get their secrets from a Vault Agent init container that renders them to
`/vault/secrets/*` (mode 0400, owned by the app user). The services read
`DATABASE_URL_FILE`. There is no Kubernetes Secret in the shop namespace.
The unseal key and root token stay on the machine in `~/.sentinel/` (mode 0600).
On a real cluster you would auto-unseal with a cloud KMS and revoke the root token.

## Metrics and alerts

Prometheus scrapes every shop pod (`/metrics`), kube-state-metrics and the
kubelet's cAdvisor. Recording rules compute per-service golden signals
(`service:http_requests:rate1m`, `service:http_errors:ratio1m`,
`service:http_latency_p95:1m`, failed downstream calls) and pod CPU/memory.
Sentinel's detector reads these in phase 3.

Nine alert rules (high error rate, p95 latency, crash loops, pods not ready,
replica mismatch, memory near limit, CPU throttling, HPA at max, target down)
each carry a one-line runbook. They are benchmark configuration 1, the
"alerts + runbook" baseline that Sentinel is compared against.

Grafana is provisioned with the Prometheus data source and the "Sentinel
Shop — Metrics" dashboard: golden signals, saturation, HPA replicas and running
versions, with deploys marked as annotations.

## Policies (Kyverno) and Sentinel's guardrails

Kyverno runs its admission controller only, scoped to the `shop` namespace.

- **Shop policies (everyone):**
  - containers must declare CPU/memory requests and a memory limit;
  - no `:latest` or untagged images;
  - app Deployments must carry the commit label and annotation that the evidence graph uses.
- **Remediation guardrails (Sentinel's `sentinel-remediator` service account only):**
  - the data tier (Postgres, Redis) is human-only;
  - at most 8 replicas, for Deployments and HPAs;
  - every change must carry `sentinel.io/incident=<id>`.

  RBAC limits the verbs on top of this: no deleting workloads, no Secrets,
  nothing outside `shop`.

Sentinel's pre-flight safety check (phase 5) submits each planned action as a
server-side dry-run, so a policy violation is caught before anything changes.
`make guardrails` runs 15 such dry-runs and checks that each is allowed, or
blocked by the expected layer.

## Detector (phase 3): MLOps

`make collect` runs a data-collection campaign: about 40 minutes of normal
traffic, then two rounds of injected faults, with the ground truth logged.
`make collect` then versions the data with DVC. `make train` runs
`dvc repro ml/dvc.yaml`:

1. validate and featurize: 12 per-service features per 1-minute window;
2. train an Isolation Forest blended with robust z-scores, then tune the
   threshold and persistence within a false-alarm budget;
3. evaluate on a held-out set.

The quality gate (`ml/src/promote.py`) registers the model as the MLflow
`champion` only if its F1 clears the floor and it does at least as well as
the current champion. `make detector` builds the detector image with the
champion model baked in and deploys it with Ansible. `Jenkinsfile.ml` runs
the same steps from CI.

Held-out test results for model v1, against a static-threshold baseline:

| | Detector | Static thresholds |
|---|---|---|
| F1 | **0.77** | 0.58 |
| Precision | 1.00 | |
| Episodes detected | 67 % | 56 % |
| Mean detection latency | **57 s** | 136 s |
| False alarms per hour | 0 | |

## Diagnosis (phase 4): evidence-verified root cause

For each detector event, Sentinel builds an **evidence graph** from:
- metric anomalies;
- deploys and config changes;
- Kubernetes events;
- pod terminations;
- error logs (from Elasticsearch).

Every item gets an ID (`EV-001`, …). A personalised PageRank over the service
dependency graph ranks the candidate root causes. A local LLM (Ollama,
`llama3.1:8b`, JSON-schema output) then writes an explanation in which every
claim must cite evidence IDs.

A **deterministic verifier** checks the answer:
- schema;
- every cited ID exists;
- cause precedes effect;
- the root is upstream of the impacted services;
- coverage;
- the proposed action is grounded in the evidence. For example, a rollback
  needs a deploy or config change; a scale-up needs saturation or a
  scaled-to-zero event.

The result is VERIFIED, PARTIAL or REJECTED. A rejected answer is retried once
and then falls back to the ranker. Run it with `make diagnose EVENT=<id>`.

## Remediation (phase 5): safe actions

Only a VERIFIED diagnosis can lead to an action: rollback, restart, or scale.
Before anything changes, the plan passes these safety checks:
1. a server-side dry-run as the `sentinel-remediator` service account, so RBAC
   and the Kyverno guardrails apply;
2. cluster capacity;
3. reversibility (an inverse patch is stored);
4. a 15-minute cooldown per service.

The action waits for approval on the incident page (`make incident-ui` →
http://localhost:8091), or runs at once with `make remediate EVENT=<id> AUTO=1`.

After it executes, an **independent recovery verifier** compares raw
Prometheus signals with a pre-incident baseline:
- error ratio;
- p95 latency;
- pods not ready.

All services must stay healthy for 3 minutes. If recovery fails, Sentinel
applies the inverse patch and escalates. Every step is written to the
Elasticsearch index `sentinel-incidents` as an audit trail.

Data-tier incidents (Redis, Postgres) are always escalated to a human.

## Benchmark (phase 6)

`benchmark/` injects real faults (`benchmark/scenarios.py`):
- bad deploy;
- bad config;
- CPU saturation;
- memory leak;
- crash loop;
- bad image;
- Redis down;
- DB connection hog;
- traffic spike;
- HPA misconfiguration.

It compares four configurations on each fault:

| Configuration | Detects with | Diagnoses with | Acts |
|---|---|---|---|
| alerts + runbook (baseline) | Prometheus alerts | first firing alert | — |
| llm-only | Prometheus alerts | LLM on raw logs and events | yes, no safety checks |
| detector-llm | ML detector | LLM on the evidence graph, unverified | yes, no safety checks |
| sentinel | ML detector | verified diagnosis | yes, after safety checks |

Each run:
1. restores a healthy snapshot;
2. waits for a steady state;
3. injects the fault;
4. measures detection time, root-cause accuracy, action correctness and
   time to recovery;
5. restores the cluster.

```bash
make bench-snapshot                               # record the healthy state once
make bench SCENARIOS=S01,S02,S03,S04,S08,S10      # resumable
make bench-report                                 # → reports/benchmark/results.md
```

Results (6 faults × 3 configurations; full tables in
[reports/benchmark/results.md](reports/benchmark/results.md)):

| | Alerts | LLM only | Detector + LLM | **Sentinel** |
|---|---|---|---|---|
| Faults detected | 17% | 33% | 67% | **83%** |
| Unsafe actions | — | 100% | 100% | **0%** |
| Genuine automatic fixes | — | 0 | 0 | **2** (bad deploy, memory leak) |

## Contributors

| Name | Roll no. | GitHub |
|---|---|---|
| Sreekantam Sai Venkat | IMT2023501 | [@saisreekantam](https://github.com/saisreekantam) |
| Aditya Reddy | IMT2023114 | [@Adityareddy106](https://github.com/Adityareddy106) |

## Demo

```bash
make incident-ui                                   # http://localhost:8091
.venv/bin/python -m benchmark.faults inject bad-deploy --service payments --param 0.3 --duration 600
# ~45 s: the detector opens an event → Diagnose → VERIFIED rollback → Approve → resolved
```
