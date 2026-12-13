#!/usr/bin/env bash
# Runs the Locust Job and records how the HPAs respond.
#   scripts/load_test.sh [kube-context]
# Writes reports/hpa-scaling.csv (one row per HPA every 10 s) and prints
# Locust's summary plus the peak replica count per service.
set -euo pipefail
CTX=${1:-sentinel}
k() { kubectl --context "$CTX" "$@"; }
mkdir -p reports
out=reports/hpa-scaling.csv
echo "time,hpa,current,desired,cpu_percent" > "$out"

k delete job locust -n loadtest --ignore-not-found --wait=true >/dev/null 2>&1 || true
k apply -f k8s/locust.yml >/dev/null
echo "Locust started; sampling HPAs every 10 s (log: $out)"

record() {
  k -n shop get hpa -o jsonpath='{range .items[*]}{.metadata.name},{.status.currentReplicas},{.status.desiredReplicas},{.status.currentMetrics[0].resource.current.averageUtilization}{"\n"}{end}' \
    | sed "s/^/$(date +%H:%M:%S),/" | tee -a "$out" | tr '\n' ' '
  echo
}

until k -n loadtest get job locust -o jsonpath='{.status.conditions[*].type}' 2>/dev/null | grep -qE 'Complete|Failed'; do
  record; sleep 10
done
echo "Load finished; watching scale-down for 3 more minutes"
for _ in $(seq 1 18); do record; sleep 10; done

echo; echo "== Locust summary"
k -n loadtest logs job/locust | sed -n '/Type     Name/,$p' | head -30
echo; echo "== Peak replicas per service"
awk -F, 'NR>1 { if ($3 > max[$2]) max[$2] = $3 } END { for (h in max) print "  " h ": " max[h] }' "$out" | sort
