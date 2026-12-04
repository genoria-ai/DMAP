#!/usr/bin/env bash
# Shared local-development environment for API and worker processes.
#
# Keep service topology local even when secret values are copied from production
# templates. This prevents accidental APP_ENV=production / DB_HOST=postgres
# leakage into host-run dev processes.

if [[ -n "${BASH_SOURCE[0]:-}" ]]; then
  SCRIPT_PATH="${BASH_SOURCE[0]}"
elif [[ -n "${ZSH_VERSION:-}" ]]; then
  eval 'SCRIPT_PATH="${(%):-%x}"'
else
  SCRIPT_PATH="$0"
fi

ROOT_DIR="$(cd "$(dirname "$SCRIPT_PATH")/.." && pwd)"

read_env_var() {
  local key="$1"
  local file="$2"
  [[ -f "$file" ]] || return 0
  awk -F= -v key="$key" '
    $1 == key {
      value = substr($0, length($1) + 2)
      gsub(/^[ \t"'\''"]+|[ \t"'\''"]+$/, "", value)
      print value
      exit
    }
  ' "$file"
}

export_if_missing() {
  local key="$1"
  local current
  current="$(printenv "$key" 2>/dev/null || true)"
  [[ -n "$current" ]] && return 0

  local file value
  for file in "$ROOT_DIR/.env.local" "$ROOT_DIR/.env" "$ROOT_DIR/.env.prod" "$ROOT_DIR/.env.production"; do
    value="$(read_env_var "$key" "$file")"
    if [[ -n "$value" ]]; then
      export "$key=$value"
      return 0
    fi
  done
}

# Hard local topology. Do not inherit production values for these keys.
export APP_ENV=development
export DB_HOST="${DEV_DB_HOST:-localhost}"
export DB_PORT="${DEV_DB_PORT:-5432}"
export DB_USER="${DEV_DB_USER:-bioagent}"
export DB_PASSWORD="${DEV_DB_PASSWORD:-bioagent}"
export DB_NAME="${DEV_DB_NAME:-db_bioagent}"
export REDIS_HOST="${DEV_REDIS_HOST:-localhost}"
export REDIS_PORT="${DEV_REDIS_PORT:-6379}"
export REDIS_PASSWORD="${DEV_REDIS_PASSWORD:-}"
export S3_ENDPOINT_URL="${DEV_S3_ENDPOINT_URL:-http://localhost:9000}"
export S3_PUBLIC_ENDPOINT_URL="${DEV_S3_PUBLIC_ENDPOINT_URL:-http://localhost:9000}"
export R2_ACCESS_KEY_ID="${DEV_R2_ACCESS_KEY_ID:-minioadmin}"
export R2_SECRET_ACCESS_KEY="${DEV_R2_SECRET_ACCESS_KEY:-minioadmin}"
export R2_GLOBAL_BUCKET="${DEV_R2_GLOBAL_BUCKET:-bio-agent-storage}"

# Local sandbox must see the current repo skills and a stable per-session host
# workspace. Existing containers created without these mounts are treated as
# stale by AIOSandboxManager and rebuilt.
export SANDBOX_IMAGE="${DEV_SANDBOX_IMAGE:-bio-agent-sandbox:latest}"
export SANDBOX_CONTAINER_NAME="${DEV_SANDBOX_CONTAINER_NAME:-bio-sandbox}"
export SANDBOX_WORK_DIR="${DEV_SANDBOX_WORK_DIR:-/home/user/workspace}"
export SANDBOX_VOLUME_HOST="${DEV_SANDBOX_VOLUME_HOST:-$ROOT_DIR/data/sandbox}"
export SANDBOX_VOLUME_CONTAINER="${DEV_SANDBOX_VOLUME_CONTAINER:-/home/user/bucket}"
export SANDBOX_SKILLS_HOST="${DEV_SANDBOX_SKILLS_HOST:-$ROOT_DIR/skills}"
export SANDBOX_CONTRACTS_HOST="${DEV_SANDBOX_CONTRACTS_HOST:-$ROOT_DIR/contracts}"

for key in \
  LLM_API_KEY DASHSCOPE_API_KEY LLM_BASE_URL LLM_MODEL LLM_SUMMARY_MODEL \
  LLM_POLISH_MODEL LLM_CHAT_MODEL LLM_ROUTER_MODEL \
  MINERU_API_TOKEN MINERU_BASE_URL MINERU_LANGUAGE_MODE MINERU_FALLBACK_LANGUAGE \
  MINERU_DEFAULT_MODEL_VERSION MINERU_ENABLE_TABLE MINERU_ENABLE_FORMULA \
  MINERU_OCR_MODE MINERU_MAX_DIRECT_FILE_MB MINERU_MAX_DIRECT_PAGES \
  MINERU_POLL_INTERVAL_SECONDS MINERU_TIMEOUT_SECONDS MINERU_DOWNLOAD_RETRIES \
  MINERU_DOWNLOAD_BACKOFF_SECONDS MINERU_CALLBACK_ENABLED \
  TAVILY_API_KEY REMOTE_TOOL_HOST SWISS_MODEL_TOKEN; do
  export_if_missing "$key"
done

# Observability is useful but must never pollute local functional testing with
# noisy 401 exporter errors. Enable explicitly when local Langfuse credentials
# are known to be valid.
export LANGFUSE_ENABLED="${LANGFUSE_ENABLED:-false}"
