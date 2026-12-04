#!/usr/bin/env bash
set -Eeuo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

COMPOSE_FILE="${COMPOSE_FILE:-docker-compose.yaml}"
ENV_FILE="${ENV_FILE:-.env.production}"
PROJECT_NAME="${PROJECT_NAME:-aio_dna}"

BUILD_FRONTEND=1
BUILD_SANDBOX=1
SYNC_SKILL_INDEX=1
RUN_UNIT_TESTS=0
RECREATE_NGINX=0

usage() {
  cat <<'EOF'
Usage: scripts/local_prod_up.sh [options]

Start the local production stack, refresh nginx upstreams, and run smoke checks.

Options:
  --skip-frontend-build  Do not run webui pnpm build.
  --skip-sandbox-build   Reuse the selected sandbox image. This disables
                         release attestation parity and is not for releases.
  --skip-skill-index     Do not regenerate worker skill/code-design registries.
  --with-unit-tests      Run Python unittest discovery after services are healthy.
  --recreate-nginx       Force recreate nginx instead of a normal restart.
  -h, --help             Show this help.

Environment overrides:
  COMPOSE_FILE           Default: docker-compose.yaml
  ENV_FILE               Default: .env.production
  PROJECT_NAME           Default: aio_dna
EOF
}

log() {
  printf '\n[%s] %s\n' "$(date '+%H:%M:%S')" "$*"
}

fail() {
  printf '\n[ERROR] %s\n' "$*" >&2
  exit 1
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --skip-frontend-build)
      BUILD_FRONTEND=0
      ;;
    --skip-sandbox-build)
      BUILD_SANDBOX=0
      ;;
    --skip-skill-index)
      SYNC_SKILL_INDEX=0
      ;;
    --with-unit-tests)
      RUN_UNIT_TESTS=1
      ;;
    --recreate-nginx)
      RECREATE_NGINX=1
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      fail "Unknown option: $1"
      ;;
  esac
  shift
done

require_cmd() {
  command -v "$1" >/dev/null 2>&1 || fail "Missing required command: $1"
}

read_env_var() {
  local key="$1"
  [[ -f "$ENV_FILE" ]] || return 0
  awk -F= -v key="$key" '
    $1 == key {
      value = substr($0, length($1) + 2)
      gsub(/^[ \t"'\''"]+|[ \t"'\''"]+$/, "", value)
      print value
      exit
    }
  ' "$ENV_FILE"
}

python_cmd() {
  if [[ -x ".venv/bin/python" ]]; then
    printf '%s\n' ".venv/bin/python"
  elif command -v python3 >/dev/null 2>&1; then
    printf '%s\n' "python3"
  elif command -v uv >/dev/null 2>&1; then
    printf '%s\n' "uv run python"
  else
    return 1
  fi
}

wait_http_200() {
  local url="$1"
  local label="$2"
  local attempts="${3:-45}"
  local delay="${4:-2}"
  local tmp
  tmp="$(mktemp)"

  for ((i = 1; i <= attempts; i++)); do
    local code
    code="$(curl -sS -o "$tmp" -w '%{http_code}' --max-time 8 "$url" 2>/dev/null || true)"
    if [[ "$code" == "200" ]]; then
      rm -f "$tmp"
      log "$label OK: $url"
      return 0
    fi
    printf '[wait] %s not ready yet (%s/%s, http=%s)\n' "$label" "$i" "$attempts" "${code:-curl-failed}"
    sleep "$delay"
  done

  printf '\n[ERROR] %s did not become healthy: %s\n' "$label" "$url" >&2
  printf '[ERROR] Last response body:\n' >&2
  sed -n '1,80p' "$tmp" >&2 || true
  rm -f "$tmp"
  return 1
}

verify_release_fingerprint_endpoint() {
  local url="$1"
  local label="$2"
  local response
  response="$(mktemp)"
  local code
  code="$(curl -sS -o "$response" -w '%{http_code}' --max-time 15 "$url" 2>/dev/null || true)"
  if [[ "$code" != "200" ]]; then
    rm -f "$response"
    fail "$label did not return HTTP 200: $url (http=${code:-curl-failed})"
  fi

  if ! PYTHON_BIN="$(python_cmd)"; then
    rm -f "$response"
    fail "No Python runtime found for release fingerprint verification."
  fi
  # shellcheck disable=SC2086
  if ! $PYTHON_BIN - "$response" <<'PY'
import json
import sys
from pathlib import Path

from infra.release_fingerprint import (
    load_release_fingerprint,
    public_release_fingerprint,
)

expected = public_release_fingerprint(load_release_fingerprint())
try:
    observed = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
except (OSError, json.JSONDecodeError) as exc:
    raise SystemExit(f"endpoint did not return a JSON fingerprint: {type(exc).__name__}")
if observed != expected:
    raise SystemExit("endpoint fingerprint does not match the current release")
PY
  then
    rm -f "$response"
    fail "$label is not bound to the current release fingerprint: $url"
  fi
  rm -f "$response"
  log "$label matches the current release fingerprint: $url"
}

verify_deployment_source_binding() {
  local frontend_origin="$1"
  local report
  report="$(mktemp)"
  local python_runtime
  if ! python_runtime="$(python_cmd)"; then
    rm -f "$report"
    fail "No Python runtime found for deployment freshness verification."
  fi

  # Reuse the paper gate's fail-closed source/container check. Endpoint
  # equality alone cannot detect a TOCTOU mismatch where build inputs changed
  # after the canonical fingerprint was generated.
  # shellcheck disable=SC2086
  if ! $python_runtime tests/evaluation/deployment_fingerprint.py \
      --frontend-url "$frontend_origin" \
      --project-name "$PROJECT_NAME" \
      --sandbox-image "$SANDBOX_IMAGE_REF" \
      --output "$report" >/dev/null 2>&1; then
    rm -f "$report"
    fail "Running service/container bytes do not match the current release fingerprint."
  fi

  # Recompute the canonical component hashes after the container scan. This
  # closes the stored-fingerprint vs current-working-tree side of the same
  # TOCTOU window.
  # shellcheck disable=SC2086
  if ! $python_runtime - <<'PY'
from infra.release_fingerprint import load_release_fingerprint
from scripts.generate_release_fingerprint import build_release_fingerprint

stored = load_release_fingerprint()
current = build_release_fingerprint()
if (
    current.get("release_id") != stored.get("release_id")
    or current.get("components") != stored.get("components")
):
    raise SystemExit("current release inputs differ from the stored fingerprint")
PY
  then
    rm -f "$report"
    fail "Current release inputs changed after the canonical fingerprint was generated."
  fi
  rm -f "$report"
  log "Running service/container bytes match the current release fingerprint"
}

compose() {
  docker compose -f "$COMPOSE_FILE" --env-file "$ENV_FILE" -p "$PROJECT_NAME" "$@"
}

[[ -f "$COMPOSE_FILE" ]] || fail "Compose file not found: $COMPOSE_FILE"
[[ -f "$ENV_FILE" ]] || fail "Env file not found: $ENV_FILE"

require_cmd docker
require_cmd curl
require_cmd flock

# A release is a single byte-bound transaction: registry generation, frontend
# build, fingerprint creation, image builds, and Compose recreation must not
# overlap with another invocation.  Without this lock, one process can copy a
# registry/fingerprint while a second process rewrites it, leaving running
# containers bound to a different release than the host source tree.
safe_project_name="${PROJECT_NAME//[^A-Za-z0-9_.-]/_}"
release_lock_file="${AIO_RELEASE_LOCK_FILE:-/tmp/aio-dna-${safe_project_name}.release.lock}"
exec 9>"$release_lock_file"
if ! flock -n 9; then
  fail "Another release operation already holds $release_lock_file"
fi

APP_PORT="${APP_PORT:-$(read_env_var APP_PORT)}"
APP_PORT="${APP_PORT:-8080}"
APP_URL="http://127.0.0.1:${APP_PORT}/app"
HEALTH_URL="http://127.0.0.1:${APP_PORT}/api/v1/health"
CONVERSATION_URL="http://127.0.0.1:${APP_PORT}/api/v1/conversation/list?limit=10"
FRONTEND_FINGERPRINT_URL="http://127.0.0.1:${APP_PORT}/release-fingerprint.json"
API_FINGERPRINT_URL="http://127.0.0.1:${APP_PORT}/api/v1/release-fingerprint"

if [[ "$SYNC_SKILL_INDEX" == "1" ]]; then
  log "Sync skill and code-design registries from current repo skills/"
  if PYTHON_BIN="$(python_cmd)"; then
    # shellcheck disable=SC2086
    $PYTHON_BIN scripts/generate_skill_index.py
    # shellcheck disable=SC2086
    $PYTHON_BIN scripts/generate_code_design_harness_registry.py
  else
    fail "No Python runtime found. Install uv/python3 or create .venv first."
  fi
fi

if [[ "$BUILD_FRONTEND" == "1" ]]; then
  require_cmd pnpm
  log "Build frontend assets"
  (
    cd webui
    if [[ ! -d node_modules ]]; then
      pnpm install
    fi
    pnpm build
  )
fi

if ! bash scripts/validate_frontend_dist.sh; then
  fail "Frontend dist is incomplete; refusing to start Compose."
fi

log "Generate canonical release fingerprint"
if PYTHON_BIN="$(python_cmd)"; then
  # shellcheck disable=SC2086
  $PYTHON_BIN scripts/generate_release_fingerprint.py
else
  fail "No Python runtime found for release fingerprint generation."
fi

SANDBOX_IMAGE_REF="${SANDBOX_IMAGE:-$(read_env_var SANDBOX_IMAGE)}"
SANDBOX_IMAGE_REF="${SANDBOX_IMAGE_REF:-bio-agent-sandbox:latest}"
if [[ "$BUILD_SANDBOX" == "1" ]]; then
  log "Build release-bound sandbox image: $SANDBOX_IMAGE_REF"
  SANDBOX_IMAGE="$SANDBOX_IMAGE_REF" scripts/build_sandbox_image.sh
else
  log "Skip sandbox build (run release attestation may report mismatch)"
fi

log "Build and start Docker services"
compose up -d --build

# The frontend serves a host bind-mounted dist/config tree. A normal Compose
# restart of the gateway does not reload the frontend container's Nginx config,
# so explicitly recreate it after every release build.
log "Recreate frontend to load the current static assets and Nginx config"
compose up -d --force-recreate frontend

if [[ "$RECREATE_NGINX" == "1" ]]; then
  log "Force recreate nginx to refresh upstream DNS"
  compose up -d --force-recreate nginx
else
  log "Restart nginx to refresh upstream DNS"
  compose restart nginx
fi

log "Container status"
compose ps

wait_http_200 "$HEALTH_URL" "API health"
wait_http_200 "$CONVERSATION_URL" "Conversation list"
wait_http_200 "$APP_URL" "Frontend app"
verify_release_fingerprint_endpoint "$FRONTEND_FINGERPRINT_URL" "Frontend release fingerprint"
verify_release_fingerprint_endpoint "$API_FINGERPRINT_URL" "API release fingerprint"
verify_deployment_source_binding "http://127.0.0.1:${APP_PORT}"

if [[ "$RUN_UNIT_TESTS" == "1" ]]; then
  log "Run unit tests"
  if PYTHON_BIN="$(python_cmd)"; then
    # shellcheck disable=SC2086
    $PYTHON_BIN -m unittest discover tests/unit
  else
    fail "No Python runtime found for unit tests."
  fi
fi

cat <<EOF

Local stack is ready.

Open:
  App:        ${APP_URL}
  API health: ${HEALTH_URL}

Common next checks:
  1. Open ${APP_URL}
  2. Send "Hello" to confirm that simple chat responds.
  3. Send "I want to assemble GFP" to confirm that the task flow starts and Visual Computer updates.
  4. If the page shows cached JS errors, hard refresh the browser.

Useful commands:
  Logs:      docker compose -f ${COMPOSE_FILE} --env-file ${ENV_FILE} -p ${PROJECT_NAME} logs -f api-service agent-worker nginx
  Status:    docker compose -f ${COMPOSE_FILE} --env-file ${ENV_FILE} -p ${PROJECT_NAME} ps
  Stop:      docker compose -f ${COMPOSE_FILE} --env-file ${ENV_FILE} -p ${PROJECT_NAME} down
EOF
