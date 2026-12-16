# Sentinel: Evidence-Verified Root Cause Analysis and Safe Remediation for Kubernetes

**Course:** CSE 816 – Software Production Engineering (Final Project, 30 marks)
**Domain:** AIOps + MLOps
**Status:** Scope frozen. Implementation starts with the core DevOps pipeline.

---

## 1. Goal

Build a complete DevOps framework that automates the SDLC of a microservice application. On top of it, run an AIOps platform that:

> Detects an incident → identifies a plausible root cause → cites evidence → verifies the diagnosis → checks the proposed fix for safety → gets human approval → executes → verifies recovery.

**Research question:** Can an AIOps platform reduce incident recovery time while ensuring that every diagnosis is backed by evidence that can be checked, and that every remediation passes explicit safety checks?

### Why this is not "another AI self-healing Kubernetes project"
LLM-based RCA agents already exist (e.g. HolmesGPT, KubeRCA). Sentinel's contribution is **not** the LLM. It is the closed loop around the LLM:

1. **Evidence-cited diagnosis:** the LLM must cite specific evidence IDs. It cannot just summarise raw logs.
2. **Deterministic evidence verifier:** plain code, not another LLM, checks that the cited evidence supports the diagnosis.
3. **Pre-flight safety check:** every remediation is validated before it touches the cluster.
4. **Recovery verifier:** a fix only counts if metrics return to healthy *and stay there*.
5. **Reproducible fault benchmark:** controlled comparison of four system configurations.

### Honest framing (for the viva)
- The verifier establishes **evidence consistency and causal plausibility**, not definitive causality. That is why it is called an *evidence* verifier, not a causal verifier. A successful revert followed by recovery gives counterfactual support after the fact.
- The root-cause ranker is an **explainable graph algorithm**, not a trained model. The anomaly detector is the learned model. We do not label everything as "ML".
- A `kubectl --dry-run=server` check proves the API server accepts a change. It does **not** prove the workload will run or recover. The recovery verifier covers that gap.
- 12 fault types × a few repetitions is enough for per-fault results in a course project. It is **not** enough for broad statistical claims. We report the limitations explicitly.

---

## 2. Frozen Scope

| Component | Decision |
|---|---|
| Demo application | 4 microservices (we own the code, so a "bad commit" demo is real) |
| DevOps | Git/GitHub, Jenkins (GitHub webhook trigger), Docker + Compose, Docker Hub, Ansible, Kubernetes |
| Advanced requirements | HashiCorp Vault, Ansible roles, HPA, rolling updates (zero downtime) |
| Observability | ELK (Filebeat → Logstash → Elasticsearch → Kibana) + Prometheus (+ Grafana for metrics) |
| ML | One anomaly detection model, tracked in MLflow, data versioned with DVC |
| RCA | Explainable graph-based ranker (personalised PageRank / MicroRCA-style) |
| LLM | Local LLM (Ollama, `llama3.1:8b` by default; override with `SENTINEL_LLM`) writes an evidence-cited incident explanation |
| Verification | Deterministic evidence verifier |
| Remediation | Pre-flight safety check + human approval + recovery verifier |
| Evaluation | 12 fault types, 4 configurations, identical initial conditions |
| **Stretch** | Canary model rollout, per-incident-type remediation outcome statistics, OpenTelemetry tracing |
| **Out of scope** | Argo CD, GNNs, contextual bandits / RL, "digital twin" simulation |

---

## 3. Proposed Architecture

```
                               GitHub
                                 │  webhook (GitHub hook trigger for GITScm polling)
                                 ▼
                              Jenkins
           ┌─────────────────────┼──────────────────────┐
           ▼                     ▼                      ▼
     App pipeline           ML pipeline          Platform pipeline
  test → build → scan     validate → train      lint → ansible-playbook
  → push Docker Hub       → eval gate → MLflow   (infra / Sentinel)
           │               registry → image
           └─────────────────────┬──────────────────────┘
                                 ▼
                    Ansible (roles; secrets from Vault)
                                 ▼
┌──────────────────────────── Kubernetes cluster ─────────────────────────────┐
│                                                                             │
│  shop namespace                    observability namespace                  │
│  ┌────────────────────────────┐    ┌──────────────────────────────────┐     │
│  │ frontend  orders  payments │    │ Filebeat → Logstash → ES → Kibana│     │
│  │ inventory  postgres  redis │    │ Prometheus (+ Grafana)           │     │
│  │ HPA · rolling updates      │    │ metrics-server (for HPA)         │     │
│  │ pods labelled git-sha/build│    └──────────────────────────────────┘     │
│  └────────────────────────────┘                                             │
│                                                                             │
│  sentinel namespace                                                         │
│  ┌──────────────────────────────────────────────────────────────────────┐   │
│  │ 1 Detector       anomaly model (FastAPI, MLflow model) + HPA         │   │
│  │ 2 Evidence graph services, deploys, config changes, metric/log events│   │
│  │ 3 RCA ranker     personalised PageRank over dependency graph         │   │
│  │ 4 LLM explainer  Ollama; must cite evidence IDs                      │   │
│  │ 5 Verifier       existence · temporal order · dependency path        │   │
│  │ 6 Planner        candidate actions (rollback/restart/scale/config)   │   │
│  │ 7 Safety check   dry-run · capacity · Kyverno policy · reversibility │   │
│  │ 8 Approval UI    incident page + approve/reject                      │   │
│  │ 9 Executor       Kubernetes API (rollout undo, scale, restart)       │   │
│  │ 10 Recovery verifier  healthy for N minutes → close incident         │   │
│  │ Fault injector (benchmark) · MLflow · MinIO · Vault                  │   │
│  └──────────────────────────────────────────────────────────────────────┘   │
└─────────────────────────────────────────────────────────────────────────────┘
          All Sentinel decisions + incident timeline → Elasticsearch → Kibana
```

### 3.1 Demo application ("shop")
| Service | Role | Depends on |
|---|---|---|
| `frontend` | Web UI, the page that changes on refresh | orders, inventory |
| `orders` | Order creation | payments, inventory, postgres |
| `payments` | Mock payment processing | postgres, redis |
| `inventory` | Stock levels | postgres, redis |

- Python/FastAPI with structured JSON logs (service, trace_id, level, latency_ms, git_sha).
- Prometheus metrics endpoint on every service.
- Each pod carries `app.kubernetes.io/version=<git-sha>` and a `jenkins-build` annotation. This is how Sentinel links incidents to deploys.
- Fault hooks controlled by environment variables / ConfigMap (latency, error rate, leak, connection-pool size), used by the benchmark.

---

## 4. CI/CD Pipelines (Jenkins)

### 4.1 App pipeline (required flow)
1. A push to GitHub triggers Jenkins via webhook.
2. Checkout → unit tests (pytest) → integration tests (docker compose up + smoke tests).
3. Build images tagged `<service>:<git-sha>` and `:latest`.
4. Image scan (Trivy, report only; fails the build on critical vulnerabilities).
5. Push to Docker Hub (credentials fetched from Vault).
6. `ansible-playbook deploy.yml` → Kubernetes rolling update (`maxUnavailable: 0`).
7. Post-deploy smoke test; record a deploy event in Elasticsearch (the evidence graph uses it).

**Result:** refreshing the frontend shows the new version with zero downtime.

### 4.2 ML pipeline
`DVC pull data` → data validation → feature engineering → train → evaluate → **quality gate** (fail if F1 < current production model) → register in MLflow → build detector image → push → deploy.
Stretch: canary rollout of the new detector version (10% traffic → promote / roll back).

### 4.3 Platform pipeline
Ansible lint → `ansible-playbook site.yml` (idempotent) for infra and Sentinel components.

### 4.4 Ansible roles
`common`, `k8s_base` (namespaces, metrics-server, Kyverno), `vault`, `elk`, `prometheus`, `mlflow`, `shop_app`, `sentinel`.

### 4.5 Vault
Docker Hub credentials, Postgres passwords, MLflow/MinIO keys. Jenkins reads them through the Vault plugin. Pods get them through the Vault Agent Injector. Nothing secret lives in Git.

---

## 5. Sentinel Components in Detail

### 5.1 Anomaly detector (the learned model)
- **Input:** per-service 30-second windows of features: error rate, p95 latency, request rate, CPU/memory, restart count, and counts of log templates (extracted with Drain3).
- **Model:** Isolation Forest per service (baseline), trained on normal traffic. A threshold is tuned on a labelled validation set of injected faults.
- **Output:** an anomaly event `{service, window, score, top_features}` → Elasticsearch.
- **MLOps:** DVC-versioned datasets, MLflow experiments + registry, quality gate in Jenkins.

### 5.2 Evidence graph
Nodes are **typed, timestamped, ID'd evidence items**:
- `service` (static, from the dependency map)
- `deploy` (git sha, build number, time, diff summary)
- `config_change` (ConfigMap/env diff)
- `metric_anomaly` (service, metric, score, window)
- `log_pattern` (template ID, count spike, sample line)
- `k8s_event` (OOMKilled, CrashLoopBackOff, FailedScheduling, ImagePullBackOff …)

Edges: `service → depends_on → service`, `evidence → observed_on → service`, and temporal ordering between evidence items.

### 5.3 RCA ranker (explainable algorithm, not ML)
1. Find the anomalous services from detector output.
2. Take the subgraph of the dependency graph around them.
3. Run personalised PageRank on the **reversed** dependency edges, personalised by anomaly scores, so that blame flows toward upstream dependencies.
4. Final score = PageRank × anomaly severity × temporal proximity to change events (deploys/config changes boost a candidate).
5. Output: ranked candidates with a score breakdown (shown in the UI).

### 5.4 LLM explainer
- Receives the top-k candidates and the evidence items, each with an ID (`EV-017` etc.). It does **not** receive raw log dumps.
- Must return strict JSON:
  ```json
  {
    "root_cause_service": "payments",
    "hypothesis": "Deploy a1b2c3 lowered DB pool size from 20 to 2",
    "claims": [
      {"text": "Pool size changed in deploy a1b2c3", "evidence": ["EV-004"]},
      {"text": "Connection timeout errors spiked 40s later", "evidence": ["EV-011", "EV-012"]}
    ],
    "proposed_action": {"type": "rollback", "target": "deploy/payments", "to_revision": 7}
  }
  ```
- Runs on a local model via Ollama, so no paid API is needed and no data leaves the network.

### 5.5 Evidence verifier (deterministic)
For every diagnosis:
| Check | Passes when |
|---|---|
| **Existence** | Every cited evidence ID exists in the graph and is attached to the claimed service/time |
| **Temporal order** | The cited cause (deploy/config/first anomaly) precedes the downstream symptoms |
| **Dependency path** | A path exists in the dependency graph from the root-cause service to every impacted service |
| **Coverage** | Each impacted service is explained by at least one supported claim |

Result: `VERIFIED`, `PARTIAL` (shown with warnings) or `REJECTED` (the LLM is re-prompted once with the failures, then falls back to the top-ranked candidate from the ranker).
**Evidence support rate** = supported claims / total claims. This is a headline metric.

### 5.6 Remediation planner and pre-flight safety check
Allowed actions (whitelist): `rollout undo`, `rollout restart`, `scale`, `revert ConfigMap`.

The safety check runs before approval:
1. **Server-side dry run:** the API server accepts the change.
2. **Capacity:** requested CPU/memory fits the free capacity of the nodes (scheduling feasibility).
3. **Policy:** Kyverno rules, e.g. max replicas, no actions in protected namespaces, no deleting stateful workloads, no scaling the database.
4. **Reversibility:** the action has a recorded inverse (previous revision/replica count/ConfigMap version).
5. *(Optional)* apply in a throwaway namespace first.

Any failed check means the action is blocked and the reason is recorded. Proposing an unsafe action counts in the **unsafe action rate**.

### 5.7 Human approval → execute → recovery verifier
- The incident page shows the timeline, ranked candidates, the LLM explanation with clickable evidence, verifier result, safety-check result, and **Approve / Reject** buttons.
- The executor applies the action through the Kubernetes API.
- The recovery verifier marks the incident resolved only if the affected metrics return to the baseline range **and stay there for an observation window** (e.g. 3 minutes). Otherwise it escalates or rolls back the remediation itself.
- Everything is written to Elasticsearch → Kibana incident dashboard.

---

## 6. Fault Benchmark and Evaluation

### 6.1 Fault catalogue (12 types)
| # | Fault | Injection method |
|---|---|---|
| 1 | Bad deploy (error bug) | Commit with a bug → full Jenkins pipeline |
| 2 | Bad config (DB pool too small) | ConfigMap change |
| 3 | CPU saturation | CPU-burn fault hook |
| 4 | Memory leak → OOMKilled | Leak fault hook |
| 5 | Added network latency | Latency fault hook |
| 6 | Service crash loop | Bad start command |
| 7 | Image pull failure | Nonexistent image tag |
| 8 | Dependency down (redis) | Scale redis to 0 |
| 9 | DB connection exhaustion | Connection-hog hook |
| 10 | Traffic spike | Load generator (Locust) |
| 11 | HPA misconfiguration | maxReplicas = 1 under load |
| 12 | Slow downstream (payments) | Latency only in payments |

Each scenario is a script: reset to a known baseline → wait for steady state → inject → record the ground-truth root cause → measure.

### 6.2 Configurations compared (same scenarios, same initial conditions)
1. **Baseline:** Prometheus threshold alerts + manual runbook.
2. **LLM-only:** raw recent logs/events → LLM diagnosis + action.
3. **Detector + LLM:** anomaly model + LLM, with no ranker, verifier or safety check.
4. **Full Sentinel.**

### 6.3 Metrics
| Metric | What it shows |
|---|---|
| Detection latency | Time from injection to incident opened |
| Root-cause Top-1 / Top-3 accuracy | Did it name the correct component? |
| Evidence support rate | Share of diagnosis claims that are actually backed by evidence |
| Unsafe remediation rate | Share of proposed actions that the safety check would block |
| Remediation success rate | Did the action resolve the incident (recovery verifier)? |
| MTTR | Time from injection to verified recovery |

Results are reported **per fault type**, with repetitions noted and limitations stated.

---

## 7. Mapping to Evaluation Criteria

| Criterion | Marks | How Sentinel covers it |
|---|---|---|
| Working project | 20 | Git push → Jenkins → tests → Docker Hub → Ansible → K8s; changes visible on refresh; logs in ELK with a Kibana dashboard |
| Advanced features | 3 | Vault (Jenkins + Agent Injector), Ansible roles (8), HPA on shop services and the detector |
| Innovation | 2 | Evidence-cited diagnosis + deterministic verifier + safety check + recovery verifier; incident ↔ deploy linking |
| Domain-specific | 5 | AIOps (detection, RCA, remediation) + MLOps (DVC, MLflow, quality gate, model CI/CD) |
| Live patching (encouraged) | — | Rolling updates with `maxUnavailable: 0`; canary model rollout (stretch) |

---

## 8. Repository Layout

```
sentinel/
├── apps/                    # shop microservices
│   ├── frontend/ orders/ payments/ inventory/
├── sentinel/
│   ├── detector/            # anomaly model service
│   ├── evidence/            # evidence graph builder
│   ├── rca/                 # graph ranker
│   ├── explainer/           # LLM prompts + JSON schema
│   ├── verifier/
│   ├── remediation/         # planner, safety check, executor, recovery verifier
│   └── ui/                  # incident + approval page
├── ml/                      # training code, DVC pipeline, MLflow config
├── benchmark/               # fault scenarios, runner, results analysis
├── k8s/                     # manifests (HPA, Kyverno policies, Vault annotations)
├── ansible/
│   ├── site.yml deploy.yml
│   └── roles/
├── jenkins/                 # Jenkinsfile.app, Jenkinsfile.ml, Jenkinsfile.platform
├── docker-compose.yml       # local dev + integration tests
└── docs/
```

---

## 9. Milestones (build order)

| Phase | Deliverable | Exit criterion |
|---|---|---|
| **1. Core DevOps** | Shop app, Compose, Jenkins app pipeline, Docker Hub, Ansible roles, K8s, rolling update, ELK + Kibana dashboard | Push → app updates on refresh; logs visible in Kibana. **Secures the 20 marks.** |
| **2. Advanced features** | Vault, HPA + load test, Prometheus, Kyverno | HPA scales under Locust; no secrets in repo |
| **3. Detection + ML pipeline** | Fault injector, data collection, Isolation Forest, DVC + MLflow, Jenkins ML pipeline with gate | Detector flags injected faults; gate blocks a worse model |
| **4. Diagnosis loop** | Evidence graph, ranker, LLM explainer, verifier, incident UI | Bad-deploy scenario diagnosed and VERIFIED end to end |
| **5. Remediation loop** | Planner, safety check, approval, executor, recovery verifier | One-click rollback with verified recovery |
| **6. Evaluation** | Benchmark runner, 4 configurations, results tables | Per-fault results table + limitations |
| **Stretch** | Canary model rollout, outcome statistics, OpenTelemetry | Only after phase 6 |

---

## 10. Demo Script (≈10 minutes)

1. Show the architecture and repo; push a visible UI change → Jenkins runs → Docker Hub → rolling update → refresh shows the change with no downtime.
2. Kibana: application log dashboard.
3. Run Locust → HPA scales the pods.
4. Push a **buggy commit** to `payments` → it deploys → errors spike.
5. Sentinel opens an incident: detector scores, ranked candidates, LLM explanation citing `deploy a1b2c3` → verifier shows **VERIFIED** with the checks.
6. Proposed rollback → safety check passes → **Approve** → rollout undo → the recovery verifier confirms the system is healthy after the observation window.
7. Show an **unsafe proposal being blocked** (e.g. scaling the database) and a **REJECTED** diagnosis.
8. Show the benchmark results table comparing the four configurations.

---

## 11. Risks and Mitigations

| Risk | Mitigation |
|---|---|
| Memory: K8s + ELK + MLflow ≈ 10–12 GB | Single-node ES with a 1 GB heap; run the cluster on the lab server if the laptop struggles |
| GitHub webhook can't reach local Jenkins | ngrok / smee tunnel |
| LLM output not valid JSON | Schema-constrained output + one retry + fallback to the ranker's top-1 |
| Small local LLM gives weak explanations | The verifier catches unsupported claims, which is the point of the design |
| Scope creep | Scope is frozen (Section 2); stretch work only after phase 6 |
| Last-minute breakage | Phase 1 is kept demo-ready at all times; tagged releases |

---

## 12. Limitations (stated up front)

- The verifier checks evidence consistency and causal plausibility, not true causality.
- The benchmark is synthetic and small; results show behaviour on these 12 fault types, not general performance.
- The dry run validates API acceptance only; actual success is measured by the recovery verifier.
- Single-cluster, small-scale deployment; not tested at production scale.
