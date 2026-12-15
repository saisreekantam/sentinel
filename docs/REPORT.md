# Sentinel: Final Project Report

CSE 816 Software Production Engineering

**Team:**

| Name | Roll number |
|---|---|
| Sreekantam Sai Venkat | IMT2023501 |
| Aditya Reddy | IMT2023114 |

**Repository:** <https://github.com/saisreekantam/sentinel>

Sentinel is two things built together:

1. **A complete DevOps pipeline** for a four-service shop: Git, Jenkins, Docker,
   Ansible, Kubernetes and ELK, plus Vault, HPA and zero-downtime rolling updates.
2. **An AIOps and MLOps layer** on top of that pipeline. It detects incidents with
   an ML model, diagnoses the root cause with evidence that can be checked, and
   fixes the problem only when the fix is proven safe.

The design is in [PROJECT.md](https://github.com/saisreekantam/sentinel/blob/main/PROJECT.md) and the run instructions are in
[README.md](https://github.com/saisreekantam/sentinel/blob/main/README.md).

## 1. Mandatory requirements

| Requirement | How it is met | Evidence |
|---|---|---|
| Version control | GitHub repository; every commit triggers CI | a GitHub webhook reaches Jenkins through an ngrok tunnel |
| Jenkins fetches and builds | `Jenkinsfile`: checkout, build 4 images tagged with the commit SHA | build #4: SUCCESS in 8.6 min |
| Automated tests | 89 unit tests (pytest, JUnit report), then integration tests on the new images with real Postgres and Redis | Unit tests and Integration tests stages |
| Push to Docker Hub | the Docker Hub token is read from Vault for this one stage (AppRole, 15-minute token) | images `saivenkat1507/sentinel-*:<sha>` |
| Deploy | `ansible-playbook deploy.yml`, then a Kubernetes rolling update with `maxUnavailable: 0` | every service reports the new commit |
| Changes visible on refresh | the storefront banner and its footer (which shows the commit) changed after the push | commit `1813e23` went live with no manual step |
| Logs in ELK and Kibana | Filebeat, Logstash, Elasticsearch, Kibana; JSON logs parsed into fields | dashboard "Sentinel Shop — Application Logs" |

**Zero downtime:** a rolling update under continuous traffic served 653 of 653
requests without an error.

## 2. Advanced features

- **Vault:** the database password, the Grafana admin password and the Docker
  Hub token are all stored in Vault. Pods receive secrets through Vault Agent;
  there is no Kubernetes Secret in the `shop` namespace. Jenkins holds only an
  AppRole.
- **Ansible roles:**
  - `k8s_base`, `vault`, `kyverno`, `shop_data`, `elk`, `monitoring`,
    `shop_app`, `sentinel`;
  - `site.yml` brings up the whole platform;
  - `deploy.yml` is the deploy step that Jenkins runs.
- **HPA:** CPU-based autoscalers on all four services. In a Locust test with
  100 users (75 requests/s, 0 failures, p95 11 ms), the frontend scaled from 2
  to 3 replicas. The earlier 120-user run scaled frontend 2→4, orders 2→4 and
  inventory 2→3. The data is in `reports/hpa-scaling.csv`.
- **Live patching:** rolling updates with readiness probes, as shown above.
- **Policy as code (extra):** Kyverno admission policies. They require resource
  requests and limits, ban `:latest` images, and add guardrails for Sentinel's
  own service account.

## 3. Domain: MLOps and AIOps

### 3.1 Detector (MLOps)

- **Data:** about 40 minutes of normal traffic, then two rounds of injected faults
  with the ground truth logged. The data is versioned with DVC.
- **Pipeline:** `dvc repro` runs featurize (12 features per service per 1-minute
  window), then train (Isolation Forest blended with robust z-scores), then
  evaluate.
- **Quality gate:** the model is promoted to MLflow `champion` only if it beats
  an F1 floor and does at least as well as the current champion.
  `Jenkinsfile.ml` runs the same steps from CI.

Results on held-out data:

| | Detector v1 | Static thresholds |
|---|---|---|
| F1 | **0.77** | 0.58 |
| Precision | 1.00 | — |
| Mean detection latency | **57 s** | 136 s |
| False alarms per hour | 0 | — |

### 3.2 Diagnosis

For each incident, Sentinel builds an **evidence graph** from:
- metric anomalies;
- deploys and config changes;
- Kubernetes events;
- pod terminations;
- error-log patterns.

Every item gets an ID. A personalised PageRank over the service dependency graph
ranks the suspects. A local LLM (llama3.1:8b, structured JSON output) writes an
explanation in which every claim must cite evidence IDs.

A **deterministic verifier** then checks the answer:
- every cited ID exists;
- cause comes before effect;
- the root cause is upstream of the impacted services;
- the answer covers the impacted services;
- the proposed action is grounded in the evidence. For example, a rollback
  needs a deploy or config change.

The answer is marked VERIFIED, PARTIAL or REJECTED, and the LLM is retried once
with the verifier's feedback. A PARTIAL LLM answer never beats a VERIFIED
answer from the evidence alone.

### 3.3 Remediation

Only a VERIFIED diagnosis can lead to an action: rollback, restart or scale.
Before anything changes, the plan must pass these safety checks:
1. a server-side dry run as a restricted service account, so RBAC and Kyverno
   apply. This account may not touch the data tier, may not scale above 8
   replicas, and must tag every change with its incident ID;
2. enough free cluster capacity;
3. an inverse patch stored, so the action can be undone;
4. a cooldown per service.

A human approves the action on the incident page. An **independent recovery
verifier** then compares raw Prometheus signals with a pre-incident baseline.
If recovery fails, Sentinel undoes the action and escalates. Every step is
written to Elasticsearch as an audit trail.

### 3.4 Live demonstration (rehearsed 2026-12-13)

| Time (UTC) | Step |
|---|---|
| 14:47:32 | A bad payments deploy is injected (30% of requests fail) |
| 14:48:18 | The detector opens an event; top service: payments |
| ~14:49 | The LLM diagnosis is VERIFIED: root cause payments; proposed action: roll back revision 17 → 16 |
| ~14:57 | Approved on the incident page; the rollback is applied |
| 14:58:42 | **Resolved**: orders and payments stayed healthy for 180 s |

## 4. Benchmark

The benchmark covers 6 fault types: bad deploy, bad config, CPU saturation,
memory leak, Redis down and a traffic spike. Each runs once for each of three
configurations that take action. The alert baseline is measured passively on
every run. Every run starts from the same restored healthy snapshot.

| | Alerts + runbook | LLM only | Detector + LLM (unverified) | **Sentinel** |
|---|---|---|---|---|
| Faults detected | 17% | 33% | 67% | **83%** |
| Median detection time | 180 s | 165 s | 48 s | **21 s** |
| Root cause in top 3 | 11% | 33% | 17% | **50%** |
| Unsafe actions (of those taken) | — | 100% | 100% | **0%** |
| Actions blocked by policy | — | 50% | 100% | **0%** |
| Genuine automatic fixes | — | 0 | 0 | **2** (bad deploy, memory leak) |

Full tables: [reports/benchmark/results.md](https://github.com/saisreekantam/sentinel/blob/main/reports/benchmark/results.md).

**What it shows:**
- Without verification, an LLM acts confidently and wrongly. For example, it
  tried to restart or scale Redis (data tier), or restarted payments when a
  rollback was needed. Every one of those actions was unsafe, and Kyverno
  refused most of them only at the last line of defence.
- With verification, Sentinel took no unsafe action. It fixed the bad deploy
  (rollback, recovered 70 s after the change) and the memory leak (restart),
  and correctly escalated Redis-down to a human instead of acting. In the
  traffic-spike run it rolled back the wrong service; the system recovered,
  but most likely because the spike ended, so we do not count it as a fix.

**Limitations:**
- One run per scenario, so the percentages are indicative, not statistically
  significant.
- No configuration detected the bad-config fault (DB pool of 1) under this
  traffic level.
- Sentinel named the wrong root service for the CPU and traffic-spike faults.
- The verifier checks which evidence is cited, not the free-text reasoning.
- In the benchmark, approval is automatic; in real use, human response time
  adds to the time to recovery.

## 5. Problems met along the way

- **Slow network** caused PyPI and Docker Hub timeouts in CI. Fixed with pip
  retries, a BuildKit pip cache and retrying pushes.
- **DVC 3.58 broke with pathspec 1.x.** Fixed by pinning `pathspec<0.13`. A
  wrong path to `params.yaml` in `dvc.yaml` was also fixed.
- **The LLM proposed actions with no grounding** (for example, a rollback with
  no deploy evidence). Fixed by adding the action-grounding check and by
  requiring citations in the output schema.
- **Every rollout looked like "scaled to zero"** to the evidence builder, which
  would justify a scale-up. Fixed by ignoring scale-downs that happen during a
  rollout. A regression test covers it.
