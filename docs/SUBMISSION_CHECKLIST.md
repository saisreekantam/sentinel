# Submission checklist: Sentinel (CSE 816)

**Team:** Sreekantam Sai Venkat (IMT2023501) · Aditya Reddy (IMT2023114)

## 1. Before submitting

- [x] Repo is **public**: https://github.com/saisreekantam/sentinel
- [x] Commit and push the team names and this checklist. Do this **with the
      cluster running**, because the push triggers a Jenkins build.
- [x] Latest Jenkins build of `sentinel` is green (builds #4, #5 and #6 passed).
- [ ] Submit the deliverables the course asks for:
  - repository link;
  - report: `docs/techtitan_imt2023501_report.pdf` (19 pages, rebuilt by `docs/report/build.py`); `docs/REPORT.md` is a short text version;
  - demo video, if one is required.
- [x] No secrets in Git (scanned files and full history). Vault keys, the AppRole
      and the Docker Hub token live only in `~/.sentinel/` and in Vault.

## 2. Bring-up before the demo (about 10 min)

```bash
minikube -p sentinel start
make vault-unseal                                   # Vault seals itself on restart
docker compose -f docker-compose.mlops.yml start    # MLflow on :5050
make traffic                                        # background traffic
kubectl --context sentinel -n logging rollout restart ds/filebeat   # Filebeat loses its API connection on restart
```

- [ ] Jenkins is up at http://localhost:8090 (`brew services start jenkins-lts`).
- [ ] The ngrok tunnel is running (tmux session `tunnel`, or `ngrok http 8090`),
      so GitHub pushes reach Jenkins.
- [ ] Ollama is running: `ollama list` shows `llama3.1:8b`.
- [ ] Every pod is Running: `kubectl --context sentinel get pods -A`.

## 3. What to show, mapped to marks (30)

**Working project (20)**
- [ ] Make a small visible change (for example, the banner in
      `apps/frontend/app/main.py`), then commit and push.
- [ ] Jenkins starts on its own and runs these stages: unit tests → build →
      integration tests → push to Docker Hub → Ansible deploy → verify.
- [ ] Refresh the storefront (`make shop`): the change is visible and the footer
      shows the new commit.
- [ ] Kibana (`make kibana`): open the dashboard "Sentinel Shop — Application Logs".

**Advanced features (3)**
- [ ] Vault: `make vault-ui`. Show the secret paths and that there is no
      Kubernetes Secret in `shop`.
- [ ] Ansible roles: `ansible/roles/` and `site.yml`.
- [ ] HPA: `make load-test` (100 users), then `kubectl get hpa -n shop -w`.
      The frontend scales from 2 to 3 replicas.

**Innovation (2)**
- [ ] Verified diagnosis and safe remediation. Start the incident page with
      `make incident-ui` (http://localhost:8091), then inject a fault:
      `.venv/bin/python -m benchmark.faults inject bad-deploy --service payments --param 0.3 --duration 600`
- [ ] The detector raises an event after about 45 s.
- [ ] Click Diagnose: the result is VERIFIED, with a rollback proposed.
- [ ] Click Approve: the incident ends as resolved.
- [ ] `make guardrails`: Kyverno blocks unsafe actions.

**Domain: MLOps and AIOps (5)**
- [ ] MLflow (http://localhost:5050): the `sentinel-detector` model with its
      champion alias and the quality-gate metrics.
- [ ] DVC: `ml/dvc.yaml`, `dvc dag`; also mention `Jenkinsfile.ml`.
- [ ] Benchmark: `reports/benchmark/results.md`. Sentinel took 0% unsafe
      actions against 100% for LLM-only, and detected 83% of faults against
      17% for alerts.

## 4. Questions to be ready for

- **Why verify the LLM's output?** Without verification, the LLM baselines took
  unsafe actions every time.
- **Known limitations:**
  - one run per scenario;
  - the bad-config fault was never detected;
  - wrong root cause for the CPU and traffic-spike faults;
  - the free-text reasoning is not verified.
- **What a production setup would change:**
  - cloud KMS to unseal Vault automatically;
  - a hosted Jenkins with a real webhook endpoint;
  - more benchmark repetitions.

## 5. After the demo

- [ ] Stop everything: `minikube -p sentinel stop` and
      `docker compose -f docker-compose.mlops.yml stop`.
- [ ] Optionally stop Jenkins (`brew services stop jenkins-lts`) and the ngrok tunnel.
