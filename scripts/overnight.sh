#!/usr/bin/env bash
# Unattended: finish phase 3, then run the phase 6 benchmark.
#
#   tmux new -d -s sentinel 'scripts/overnight.sh'      (log: reports/overnight.log)
#
#   1. wait for the data-collection campaign to finish
#   2. collect → DVC → dvc repro → quality gate → detector image → deploy
#   3. let the detector warm up and the system settle (≥ 20 min fault-free:
#      the benchmark's health baseline is the last 20 min)
#   4. benchmark snapshot → smoke-test the 3 new faults → benchmark (resumed
#      until every run is recorded) → report
# Stops at the first failing phase-3 step (e.g. the gate rejects the model).
set -uo pipefail
cd "$(dirname "$0")/.."
LOG=reports/overnight.log
STATUS=reports/overnight-status.txt
mkdir -p reports/benchmark
exec > >(tee -a "$LOG") 2>&1

say() { echo "[$(date -u +%FT%TZ)] $*"; echo "[$(date -u +%FT%TZ)] $*" >> "$STATUS"; }
step() {  # step <name> <command...>: stop the night if it fails
  say "START $1"
  if "${@:2}"; then say "OK    $1"; else say "FAIL  $1 (exit $?) — stopping; see $LOG"; exit 1; fi
}

# Keep the Mac awake while this runs (idle + system sleep; display may sleep).
caffeinate -ims -w $$ &

say "overnight pipeline started (pid $$)"

# 1. campaign -----------------------------------------------------------------
while pgrep -f "benchmark.campaign" >/dev/null; do sleep 60; done
if ! grep -q "campaign finished" reports/campaign.log; then
  say "FAIL  campaign did not finish cleanly:"; tail -20 reports/campaign.log; exit 1
fi
CAMPAIGN_END=$(date +%s)
say "OK    campaign finished"

# 2. phase 3 ------------------------------------------------------------------
step "mlflow up"        make mlflow
step "collect + dvc"    make collect
step "train + gate"     make train
step "detector deploy"  make detector

# 3. settle -------------------------------------------------------------------
# Warm-up: the detector needs a few windows of history; the baseline needs
# 20 fault-free minutes after the campaign's last fault.
while (( $(date +%s) - CAMPAIGN_END < 25 * 60 )); do sleep 30; done
say "OK    settled; detector status:"
kubectl --context sentinel -n sentinel exec deploy/sentinel-detector -- \
  python -c "import urllib.request,json;d=json.load(urllib.request.urlopen('http://localhost:8000/status'));print(json.dumps({k:d.get(k) for k in ('model_version','last')},default=str)[:600])" || true

# 4. phase 6 ------------------------------------------------------------------
step "bench snapshot"   make bench-snapshot

# Smoke-test the three faults that are new since the campaign: each must
# inject and clear cleanly. A failure is logged; the benchmark records it as
# an errored run and carries on.
for f in "bad-deploy --service payments" "db-hog --service orders" "hpa-misconfig --service frontend"; do
  say "smoke $f"
  .venv/bin/python -m benchmark.faults inject $f --duration 60 --log reports/benchmark/smoke_ground_truth.jsonl || say "WARN  smoke test failed: $f"
  sleep 240   # recover before the next one
done

for attempt in 1 2 3 4 5 6; do
  left=$(.venv/bin/python -m benchmark.runner --plan | tail -1 | awk '{print $1}')
  [[ "$left" == "0" ]] && break
  say "benchmark attempt $attempt: $left runs left"
  make bench || say "WARN  benchmark exited non-zero; resuming"
  sleep 30
done
step "bench report"     make bench-report
say "DONE  — results in reports/benchmark/results.md"
