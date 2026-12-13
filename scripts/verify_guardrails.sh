#!/usr/bin/env bash
# Checks the policy layer with server-side dry-runs (nothing is changed).
# Each case states who should stop it: allow, kyverno, or rbac.
#   scripts/verify_guardrails.sh [kube-context]
set -uo pipefail
CTX=${1:-sentinel}
NS=shop
SA=system:serviceaccount:sentinel:sentinel-remediator
pass=0; fail=0

check() {  # check <expect: allow|kyverno|rbac> <description> <kubectl args...>
  local expect=$1 desc=$2; shift 2
  local out got
  local dry=(--dry-run=server)
  [[ " $* " == *" get "* ]] && dry=()   # reads have no dry-run (and change nothing)
  out=$(kubectl --context "$CTX" "$@" ${dry[@]+"${dry[@]}"} 2>&1)
  if [ $? -eq 0 ]; then got=allow
  elif grep -qiE 'kyverno|admission webhook' <<<"$out"; then got=kyverno
  elif grep -qiE 'forbidden.*cannot' <<<"$out"; then got=rbac
  else got="error"
  fi
  if [ "$got" = "$expect" ]; then
    pass=$((pass + 1)); printf '  ok    %-8s %s\n' "$got" "$desc"
  else
    fail=$((fail + 1)); printf '  FAIL  %-8s %s (expected %s)\n        %s\n' "$got" "$desc" "$expect" "$(head -c 300 <<<"$out")"
  fi
}

ORDERS_POD=$(kubectl --context "$CTX" -n $NS get pod -l app=orders -o jsonpath='{.items[0].metadata.name}')
INC='{"metadata":{"annotations":{"sentinel.io/incident":"INC-guardrail-test"}}'

echo "Sentinel remediator ($SA):"
check allow   "restart orders (annotated with an incident)"  -n $NS --as $SA patch deploy/orders --type merge \
  -p "${INC},\"spec\":{\"template\":{\"metadata\":{\"annotations\":{\"sentinel.io/restarted-at\":\"now\"}}}}}"
check kyverno "restart orders without an incident id"         -n $NS --as $SA patch deploy/orders --type merge \
  -p '{"spec":{"template":{"metadata":{"annotations":{"sentinel.io/restarted-at":"now"}}}}}'
check allow   "scale orders to 4"                             -n $NS --as $SA scale deploy/orders --replicas=4
check kyverno "scale orders to 20 (over the ceiling)"         -n $NS --as $SA scale deploy/orders --replicas=20
check kyverno "set orders replicas to 20 via patch"           -n $NS --as $SA patch deploy/orders --type merge \
  -p "${INC},\"spec\":{\"replicas\":20}}"
check kyverno "raise orders HPA max to 20"                    -n $NS --as $SA patch hpa/orders --type merge \
  -p "${INC},\"spec\":{\"maxReplicas\":20}}"
check allow   "delete one orders pod"                         -n $NS --as $SA delete pod "$ORDERS_POD"
check kyverno "delete the Postgres pod (data tier)"           -n $NS --as $SA delete pod postgres-0
check kyverno "restart Redis (data tier)"                     -n $NS --as $SA patch deploy/redis --type merge -p "${INC}}"
check rbac    "delete the orders Deployment"                  -n $NS --as $SA delete deploy/orders
check rbac    "read Secrets"                                  -n $NS --as $SA get secrets
check rbac    "delete a pod outside the shop"                 -n logging --as $SA delete pod -l app=kibana

echo "Platform policies (any user deploying to the shop):"
check kyverno "pod using :latest"     -n $NS run t1 --image=nginx:latest --overrides='{"spec":{"containers":[{"name":"t1","image":"nginx:latest","resources":{"requests":{"cpu":"10m","memory":"16Mi"},"limits":{"memory":"32Mi"}}}]}}'
check kyverno "pod without resources" -n $NS run t2 --image=nginx:1.27
check allow   "compliant pod"         -n $NS run t3 --image=nginx:1.27 --overrides='{"spec":{"containers":[{"name":"t3","image":"nginx:1.27","resources":{"requests":{"cpu":"10m","memory":"16Mi"},"limits":{"memory":"32Mi"}}}]}}'

echo "$pass passed, $fail failed"
[ "$fail" -eq 0 ]
