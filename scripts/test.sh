#!/usr/bin/env bash
# Runs every service's unit tests in its own pytest session (each service has a
# package called `app`, so they can't share one session). Writes JUnit XML to
# reports/ for Jenkins. Usage: scripts/test.sh [service ...]
# "detector" runs Sentinel's detector / ML pipeline tests (tests/sentinel).
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
VENV="${VENV:-$ROOT/.venv}"
SERVICES=("$@")
[ ${#SERVICES[@]} -eq 0 ] && SERVICES=(shopcommon inventory payments orders frontend detector)

if [ ! -x "$VENV/bin/python" ]; then
  if command -v uv >/dev/null; then uv venv -q -p 3.12 "$VENV"; else python3 -m venv "$VENV"; fi
fi
PIP=("$VENV/bin/python" -m pip install)
command -v uv >/dev/null && PIP=(uv pip install --python "$VENV/bin/python")
"${PIP[@]}" -q -e "$ROOT/apps/shopcommon" -r "$ROOT/apps/frontend/requirements.txt" -r "$ROOT/apps/requirements-dev.txt"
[[ " ${SERVICES[*]} " == *" detector "* ]] && "${PIP[@]}" -q -r "$ROOT/ml/requirements.txt"

mkdir -p "$ROOT/reports"
status=0
for svc in "${SERVICES[@]}"; do
  echo "=== $svc ==="
  if [ "$svc" = detector ]; then
    (cd "$ROOT" && "$VENV/bin/python" -m pytest -q -p no:cacheprovider \
        --junitxml="$ROOT/reports/junit-detector.xml" tests/sentinel) || status=1
    continue
  fi
  (cd "$ROOT/apps/$svc" && "$VENV/bin/python" -m pytest -q -p no:cacheprovider \
      --junitxml="$ROOT/reports/junit-$svc.xml" tests) || status=1
done
exit $status
