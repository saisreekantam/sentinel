# Common tasks. Jenkins runs the same scripts; these are for working locally.
SHELL := /bin/bash
PROFILE ?= sentinel
TAG ?= dev-$(shell git rev-parse --short=12 HEAD 2>/dev/null || echo local)
SERVICES := frontend orders payments inventory
REGISTRY ?= saivenkat1507

.PHONY: test compose-up compose-down integration cluster images-minikube deploy platform vault-unseal guardrails traffic load-test kibana grafana prometheus vault-ui shop dashboards mlflow campaign collect train detector-image detector diagnose remediate approve incidents incident-ui bench-plan bench-snapshot bench bench-report clean

test:                 ## unit tests for every service
	scripts/test.sh

compose-up:           ## run the shop locally on http://localhost:8088
	docker compose up -d --build --wait

compose-down:
	docker compose down -v

integration:          ## integration tests against a fresh Compose stack
	docker compose -f docker-compose.yml -f docker-compose.ci.yml up -d --build --wait
	.venv/bin/python -m pytest -q tests/integration; s=$$?; \
	docker compose -f docker-compose.yml -f docker-compose.ci.yml down -v; exit $$s

cluster:              ## start the dedicated minikube profile
	minikube start -p $(PROFILE) --driver=docker --container-runtime=docker \
	  --cpus=6 --memory=9216 --kubernetes-version=v1.31.4 --addons=metrics-server

images-minikube:      ## build images straight into minikube (no Docker Hub needed)
	eval $$(minikube -p $(PROFILE) docker-env) && for s in $(SERVICES); do \
	  docker build -q --build-arg SERVICE=$$s --build-arg GIT_SHA=$(TAG) \
	    -t $(REGISTRY)/sentinel-$$s:$(TAG) apps/ || exit 1; done

deploy:               ## deploy the shop with Ansible (IMAGE_TAG=$(TAG))
	cd ansible && IMAGE_TAG=$(TAG) ansible-playbook deploy.yml

platform:             ## full bring-up: Vault, Kyverno, data, ELK, Prometheus/Grafana, shop
	cd ansible && IMAGE_TAG=$(TAG) ansible-playbook site.yml

vault-unseal:         ## Vault seals itself when the cluster restarts; this unseals it
	cd ansible && ansible-playbook site.yml --tags vault

guardrails:           ## check Kyverno + RBAC guardrails with server-side dry-runs
	scripts/verify_guardrails.sh $(PROFILE)

traffic:              ## steady background traffic
	kubectl --context $(PROFILE) apply -f k8s/traffic-generator.yml

load-test:            ## Locust load test; records HPA scaling to reports/hpa-scaling.csv
	scripts/load_test.sh $(PROFILE)

kibana:               ## open Kibana (keeps a tunnel open)
	minikube -p $(PROFILE) service -n logging kibana

grafana:              ## open Grafana (anonymous viewer; admin password is in Vault)
	minikube -p $(PROFILE) service -n monitoring grafana

prometheus:           ## open Prometheus (alerts: /alerts)
	minikube -p $(PROFILE) service -n monitoring prometheus

vault-ui:             ## open the Vault UI (root token in ~/.sentinel/vault-init.json)
	minikube -p $(PROFILE) service -n vault vault-ui

shop:                 ## open the storefront (keeps a tunnel open)
	minikube -p $(PROFILE) service -n shop frontend

dashboards:           ## regenerate the Kibana and Grafana dashboards
	python3 scripts/gen_kibana_dashboard.py > ansible/roles/elk/files/kibana/shop-dashboard.ndjson
	python3 scripts/gen_grafana_dashboard.py > ansible/roles/monitoring/files/grafana/shop-metrics.json

# --- ML (phase 3) ------------------------------------------------------------
PY := .venv/bin/python
DVC := .venv/bin/dvc
export MLFLOW_TRACKING_URI ?= http://localhost:5050

mlflow:               ## MLflow tracking server + registry on http://localhost:5050
	docker compose -f docker-compose.mlops.yml up -d --wait

campaign:             ## collect training data: ~40 min normal + 2 rounds of injected faults
	$(PY) -m benchmark.campaign

collect:              ## pull the campaign's metrics/logs and version them with DVC
	$(PY) -m ml.src.collect
	$(DVC) add ml/data/raw && $(DVC) push

train:                ## dvc repro (validate → features → train → evaluate) + quality gate
	PATH="$(CURDIR)/.venv/bin:$$PATH" $(DVC) repro ml/dvc.yaml
	$(PY) -m ml.src.promote

detector-image:       ## build the detector (with the champion model) inside minikube
	eval $$(minikube -p $(PROFILE) docker-env) && docker build -q -f sentinel/detector/Dockerfile \
	  --build-arg MODEL_VERSION=$$($(PY) -c "import json;print(json.load(open('ml/models/metadata.json'))['model_version'])") \
	  -t $(REGISTRY)/sentinel-detector:$(DETECTOR_TAG) .

DETECTOR_TAG ?= model-v$(shell $(PY) -c "import json;print(json.load(open('ml/models/metadata.json'))['model_version'])" 2>/dev/null || echo 0)-$(TAG)
detector: detector-image  ## deploy the detector to the cluster
	cd ansible && DETECTOR_TAG=$(DETECTOR_TAG) ansible-playbook detector.yml

diagnose:               ## diagnose a detector event without acting: make diagnose EVENT=<id>
	.venv/bin/python -m sentinel.diagnosis.pipeline $(EVENT)

remediate:              ## diagnose + plan + safety-check an event (AUTO=1 also executes): make remediate EVENT=<id>
	.venv/bin/python -m sentinel.remediation run $(EVENT) $(if $(AUTO),--auto-approve,)

approve:                ## approve a pending remediation: make approve INCIDENT=<id>
	.venv/bin/python -m sentinel.remediation approve $(INCIDENT)

incident-ui:            ## incident page with approve / reject → http://localhost:8091
	.venv/bin/python -m sentinel.ui.app

incidents:              ## list incidents and their remediation status
	.venv/bin/python -m sentinel.remediation list

bench-plan:             ## list benchmark runs + ETA (SCENARIOS=S01,S02 CONFIGS=sentinel REPS=1)
	.venv/bin/python -m benchmark.runner --plan $(BENCH_ARGS)

bench-snapshot:         ## record the healthy baseline the benchmark restores between runs
	.venv/bin/python -m benchmark.runner --snapshot

bench:                  ## run the fault benchmark (resumable; log in reports/benchmark/bench.log)
	mkdir -p reports/benchmark && .venv/bin/python -m benchmark.runner $(BENCH_ARGS) 2>&1 | tee -a reports/benchmark/bench.log

bench-report:           ## results.jsonl → reports/benchmark/results.md
	.venv/bin/python -m benchmark.report

BENCH_ARGS = $(if $(SCENARIOS),--scenarios $(SCENARIOS),) $(if $(CONFIGS),--configs $(CONFIGS),) $(if $(REPS),--reps $(REPS),)

clean:
	rm -rf .venv reports
