#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
APP_SUPPORT="${HOME}/Library/Application Support/k8scodex"
DATA_DIR="${CODEX_CLUSTER_DATA_DIR:-${APP_SUPPORT}/data}"
WORKSPACE_DIR="${CODEX_WORKSPACE_ROOT:-${HOME}/CodexWorkspaces/k8scodex}"
HOST="${CODEX_CLUSTER_HOST:-127.0.0.1}"
PORT="${CODEX_CLUSTER_PORT:-18084}"
MODE="${CODEX_CLUSTER_MODE:-simulator}"
PYTHON_BIN="${PYTHON_BIN:-python3}"
CHECK_ONLY=0

usage() {
  cat <<'EOF'
Usage: scripts/macos_run_local.sh [--mode simulator|local|local-mac] [--host HOST] [--port PORT] [--check]

Starts the k8s-codex WebUI on macOS without Kubernetes pods.

Options:
  --mode      Runtime mode. local-mac delegates execution to the isolated macOS worker.
  --host      Bind host. Default: 127.0.0.1
  --port      Bind port. Default: 18084
  --check     Print environment checks and exit.
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --mode)
      MODE="${2:-}"
      shift 2
      ;;
    --host)
      HOST="${2:-}"
      shift 2
      ;;
    --port)
      PORT="${2:-}"
      shift 2
      ;;
    --check)
      CHECK_ONLY=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown argument: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

if [[ "$(uname -s)" != "Darwin" ]]; then
  echo "This helper is intended for macOS. Current OS: $(uname -s)" >&2
  exit 2
fi

if [[ "${MODE}" != "simulator" && "${MODE}" != "local" && "${MODE}" != "local-mac" ]]; then
  echo "Unsupported macOS local mode: ${MODE}. Use simulator, local, or local-mac." >&2
  exit 2
fi

if [[ "${MODE}" == "local-mac" && -z "${CODEX_WORKSPACE_ROOT:-}" ]]; then
  WORKSPACE_DIR="/Users/Shared/k8scodex/workspaces"
  umask 0007
fi

mkdir -p "${DATA_DIR}" "${WORKSPACE_DIR}"

echo "k8s-codex macOS local profile"
echo "  root:       ${ROOT_DIR}"
echo "  mode:       ${MODE}"
echo "  bind:       http://${HOST}:${PORT}"
echo "  data:       ${DATA_DIR}"
echo "  workspace:  ${WORKSPACE_DIR}"

if ! command -v "${PYTHON_BIN}" >/dev/null 2>&1; then
  echo "python3 is required. Install it with: brew install python" >&2
  exit 1
fi

if [[ "${MODE}" == "local" ]] && ! command -v codex >/dev/null 2>&1; then
  cat >&2 <<'EOF'
Codex CLI is required for --mode local.
Install one of:
  npm install -g @openai/codex
  brew install --cask codex
Then run:
  codex --version
  codex login
EOF
  exit 1
fi

if [[ "${MODE}" == "local-mac" ]]; then
  MAC_WORKER_SOCKET="${CODEX_MAC_WORKER_SOCKET:-/Users/Shared/k8scodex/worker.sock}"
  echo "  worker:     ${MAC_WORKER_SOCKET}"
  if [[ "${CHECK_ONLY}" != "1" && ! -S "${MAC_WORKER_SOCKET}" ]]; then
    echo "local-mac worker socket is not available: ${MAC_WORKER_SOCKET}" >&2
    echo "Start the worker first with scripts/macos_run_worker.sh or install its launchd service." >&2
    exit 1
  fi
fi

if [[ "${CHECK_ONLY}" == "1" ]]; then
  "${PYTHON_BIN}" -m py_compile "${ROOT_DIR}/app/server.py" "${ROOT_DIR}/app/runner.py" "${ROOT_DIR}/app/kubernetes.py"
  if command -v codex >/dev/null 2>&1; then
    codex --version || true
  else
    echo "codex: not installed"
  fi
  echo "check ok"
  exit 0
fi

export CODEX_CLUSTER_MODE="${MODE}"
export CODEX_CLUSTER_HOST="${HOST}"
export CODEX_CLUSTER_PORT="${PORT}"
export CODEX_CLUSTER_DATA_DIR="${DATA_DIR}"
export CODEX_WORKSPACE_ROOT="${WORKSPACE_DIR}"
export CODEX_TRAFFIC_MONITOR_ENABLED="${CODEX_TRAFFIC_MONITOR_ENABLED:-true}"
export CODEX_API_PROBE_INTERVAL_SECONDS="${CODEX_API_PROBE_INTERVAL_SECONDS:-300}"
export CODEX_API_PROBE_MODEL="${CODEX_API_PROBE_MODEL:-gpt-5.5}"
export CODEX_AUTO_RESTART_ENABLED="${CODEX_AUTO_RESTART_ENABLED:-true}"
if [[ "${MODE}" == "local-mac" ]]; then
  export CODEX_DOCKER_MODE_ENABLED=false
  export CODEX_MAC_WORKER_TOKEN_FILE="${CODEX_MAC_WORKER_TOKEN_FILE:-/Users/Shared/k8scodex/worker.token}"
  export CODEX_DEFAULT_COMMAND="${CODEX_DEFAULT_COMMAND:-codex exec --sandbox workspace-write --skip-git-repo-check}"
else
  export CODEX_DOCKER_MODE_ENABLED="${CODEX_DOCKER_MODE_ENABLED:-true}"
fi
export CODEX_THROUGHPUT_SCHEDULER="${CODEX_THROUGHPUT_SCHEDULER:-true}"
export CODEX_THROUGHPUT_MAX_CONCURRENT="${CODEX_THROUGHPUT_MAX_CONCURRENT:-8}"
export CODEX_THROUGHPUT_MIN_CONCURRENT="${CODEX_THROUGHPUT_MIN_CONCURRENT:-1}"
export CODEX_THROUGHPUT_BEAST_MODE="${CODEX_THROUGHPUT_BEAST_MODE:-false}"
export CODEX_THROUGHPUT_PROBE_INTERVAL="${CODEX_THROUGHPUT_PROBE_INTERVAL:-5}"
export CODEX_LOCAL_KEEP_ONE_RUNNING="${CODEX_LOCAL_KEEP_ONE_RUNNING:-true}"


cd "${ROOT_DIR}"
exec "${PYTHON_BIN}" run.py
