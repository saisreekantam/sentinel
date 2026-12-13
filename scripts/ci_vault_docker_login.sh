#!/usr/bin/env bash
# Jenkins helper: log in to Docker Hub with credentials fetched from Vault.
#
# Needs VAULT_ROLE_ID / VAULT_SECRET_ID (Jenkins credential 'vault-approle') and
# DOCKER_CONFIG pointing at a throwaway directory. Vault runs inside the cluster,
# so this opens a short-lived port-forward. The Docker Hub token only ever
# exists in this process's memory and docker's throwaway config.
set -euo pipefail
: "${VAULT_ROLE_ID:?}" "${VAULT_SECRET_ID:?}" "${DOCKER_CONFIG:?}"
CTX=${KUBE_CONTEXT:-sentinel}
PORT=${VAULT_LOCAL_PORT:-18200}
ADDR="http://127.0.0.1:$PORT"

kubectl --context "$CTX" -n vault port-forward svc/vault "$PORT:8200" >/dev/null 2>&1 &
pf=$!
trap 'kill $pf 2>/dev/null || true' EXIT
for _ in $(seq 1 30); do curl -sf "$ADDR/v1/sys/health" >/dev/null && break; sleep 0.5; done

json() { python3 -c "import json,sys; d=json.load(sys.stdin); print(d$1)"; }

token=$(curl -sf -X POST "$ADDR/v1/auth/approle/login" \
  -d "{\"role_id\":\"$VAULT_ROLE_ID\",\"secret_id\":\"$VAULT_SECRET_ID\"}" | json "['auth']['client_token']")
# Revoke the short-lived Vault token on exit, whatever happens next.
trap 'curl -sf -X POST -H "X-Vault-Token: $token" "$ADDR/v1/auth/token/revoke-self" >/dev/null || true; kill $pf 2>/dev/null || true' EXIT
creds=$(curl -sf -H "X-Vault-Token: $token" "$ADDR/v1/secret/data/ci/dockerhub") || {
  echo "No Docker Hub credentials in Vault. Store them once with:" >&2
  echo "  DOCKERHUB_USERNAME=... DOCKERHUB_TOKEN=... ansible-playbook site.yml --tags vault" >&2
  exit 1; }

user=$(json "['data']['data']['username']" <<<"$creds")
json "['data']['data']['token']" <<<"$creds" | docker login -u "$user" --password-stdin
echo "Logged in to Docker Hub as $user (credentials from Vault)"
