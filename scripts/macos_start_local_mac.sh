#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
HOST="${CODEX_CLUSTER_HOST:-127.0.0.1}"
PORT="${CODEX_CLUSTER_PORT:-18084}"
MODE="local-mac"
MOCK=0
CHECK_ONLY=0
STOP_ONLY=0
PYTHON_BIN="${PYTHON_BIN:-python3}"
BASE_DIR="${CODEX_MAC_RUNTIME_DIR:-/private/tmp/k8scodex-local-mac}"
LOG_DIR="${BASE_DIR}/logs"
PID_DIR="${BASE_DIR}/pids"
WORKER_SOCKET="${CODEX_MAC_WORKER_SOCKET:-${BASE_DIR}/worker.sock}"
WORKER_TOKEN_FILE="${CODEX_MAC_WORKER_TOKEN_FILE:-${BASE_DIR}/worker.token}"
WORKSPACE_DIR="${CODEX_WORKSPACE_ROOT:-${BASE_DIR}/workspaces}"
LOCAL_FOLDER_ROOTS="${CODEX_LOCAL_FOLDER_ROOTS:-${HOME}/Desktop}"
DATA_DIR="${CODEX_CLUSTER_DATA_DIR:-${BASE_DIR}/data}"
WORKER_LOG="${LOG_DIR}/worker.log"
CONTROL_LOG="${LOG_DIR}/control-plane.log"
WORKER_PID_FILE="${PID_DIR}/worker.pid"
CONTROL_PID_FILE="${PID_DIR}/control-plane.pid"

usage() {
  cat <<'USAGE'
Usage: scripts/macos_start_local_mac.sh [options]

One-command local-mac bootstrap:
  1) check Python / optional Codex CLI
  2) start macOS worker (mock or real)
  3) start WebUI control plane on local-mac mode

Options:
  --port PORT       WebUI port. Default: 18084
  --host HOST       Bind host. Default: 127.0.0.1
  --mock            Start mock worker (no API key / no real Codex)
  --check           Environment checks only
  --stop            Stop processes started by this script
  -h, --help        Show help

Examples:
  scripts/macos_start_local_mac.sh
  scripts/macos_start_local_mac.sh --mock --port 18097
  scripts/macos_start_local_mac.sh --stop
USAGE
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --port)
      PORT="${2:-}"
      shift 2
      ;;
    --host)
      HOST="${2:-}"
      shift 2
      ;;
    --mock)
      MOCK=1
      shift
      ;;
    --check)
      CHECK_ONLY=1
      shift
      ;;
    --stop)
      STOP_ONLY=1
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
  echo "This helper is intended for macOS." >&2
  exit 2
fi

mkdir -p "${LOG_DIR}" "${PID_DIR}" "${WORKSPACE_DIR}" "${DATA_DIR}" "$(dirname "${WORKER_SOCKET}")"

is_pid_running() {
  local pid_file="$1"
  [[ -f "${pid_file}" ]] || return 1
  local pid
  pid="$(cat "${pid_file}" 2>/dev/null || true)"
  [[ -n "${pid}" ]] || return 1
  kill -0 "${pid}" 2>/dev/null
}

stop_pid_file() {
  local pid_file="$1"
  local label="$2"
  if ! is_pid_running "${pid_file}"; then
    rm -f "${pid_file}"
    return 0
  fi
  local pid
  pid="$(cat "${pid_file}")"
  echo "Stopping ${label} pid=${pid}"
  kill "${pid}" 2>/dev/null || true
  for _ in 1 2 3 4 5 6 7 8 9 10; do
    if ! kill -0 "${pid}" 2>/dev/null; then
      break
    fi
    sleep 0.2
  done
  if kill -0 "${pid}" 2>/dev/null; then
    kill -9 "${pid}" 2>/dev/null || true
  fi
  rm -f "${pid_file}"
}

if [[ "${STOP_ONLY}" == "1" ]]; then
  stop_pid_file "${CONTROL_PID_FILE}" "control-plane"
  stop_pid_file "${WORKER_PID_FILE}" "worker"
  echo "Stopped local-mac processes managed by this script."
  exit 0
fi

echo "k8s-codex local-mac one-click"
echo "  root:       ${ROOT_DIR}"
echo "  mode:       ${MODE}"
echo "  mock:       ${MOCK}"
echo "  bind:       http://${HOST}:${PORT}"
echo "  data:       ${DATA_DIR}"
echo "  workspace:  ${WORKSPACE_DIR}"
echo "  worker:     ${WORKER_SOCKET}"

if ! command -v "${PYTHON_BIN}" >/dev/null 2>&1; then
  cat >&2 <<'EOF'
python3 is required.
Install with Homebrew:
  brew install python
EOF
  exit 1
fi

"${PYTHON_BIN}" - <<'PY'
import sys
if sys.version_info < (3, 11):
    raise SystemExit(f"Python 3.11+ required, found {sys.version.split()[0]}")
print(f"python: {sys.version.split()[0]}")
PY

echo "requirements: none (Python standard library only)"

if [[ "${MOCK}" != "1" ]]; then
  if command -v codex >/dev/null 2>&1; then
    codex --version || true
  else
    cat >&2 <<'EOF'
Codex CLI is required for real local-mac tasks.
Install one of:
  npm install -g @openai/codex
  brew install --cask codex
Then login / configure API key:
  codex login
  # or point ~/.codex at your cc-switch / OpenAI-compatible gateway
EOF
    exit 1
  fi
fi

if [[ "${CHECK_ONLY}" == "1" ]]; then
  "${PYTHON_BIN}" -m py_compile \
    "${ROOT_DIR}/app/server.py" \
    "${ROOT_DIR}/app/runner.py" \
    "${ROOT_DIR}/app/mac_worker_service.py"
  echo "check ok"
  exit 0
fi

export CODEX_MAC_WORKER_SOCKET="${WORKER_SOCKET}"
export CODEX_MAC_WORKER_TOKEN_FILE="${WORKER_TOKEN_FILE}"
export CODEX_MAC_WORKER_ALLOWED_ROOT="${WORKSPACE_DIR}"
export CODEX_WORKSPACE_ROOT="${WORKSPACE_DIR}"
export CODEX_CLUSTER_DATA_DIR="${DATA_DIR}"
export CODEX_CLUSTER_HOST="${HOST}"
export CODEX_CLUSTER_PORT="${PORT}"
export CODEX_CLUSTER_MODE="${MODE}"
export CODEX_DOCKER_MODE_ENABLED=false
export CODEX_DEFAULT_COMMAND="${CODEX_DEFAULT_COMMAND:-codex exec --sandbox workspace-write --skip-git-repo-check}"
export PYTHONPATH="${ROOT_DIR}${PYTHONPATH:+:${PYTHONPATH}}"

worker_healthy() {
  [[ -S "${WORKER_SOCKET}" ]] || return 1
  [[ -s "${WORKER_TOKEN_FILE}" ]] || return 1
  "${PYTHON_BIN}" - <<'PY'
import os
import pathlib
import socket
import sys

sock_path = os.environ["CODEX_MAC_WORKER_SOCKET"]
token = pathlib.Path(os.environ["CODEX_MAC_WORKER_TOKEN_FILE"]).read_text(encoding="utf-8").strip()
client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
client.settimeout(1.5)
try:
    client.connect(sock_path)
    req = (
        "GET /v1/health HTTP/1.1\r\n"
        "Host: localhost\r\n"
        f"Authorization: Bearer {token}\r\n"
        "Connection: close\r\n\r\n"
    ).encode()
    client.sendall(req)
    data = client.recv(4096).decode("utf-8", "replace")
finally:
    client.close()
sys.exit(0 if data.startswith("HTTP/1.1 200") or " 200 " in data.split("\r\n", 1)[0] else 1)
PY
}

start_worker() {
  if worker_healthy; then
    echo "worker already healthy: ${WORKER_SOCKET}"
    return 0
  fi

  if is_pid_running "${WORKER_PID_FILE}"; then
    echo "worker pid file exists but socket unhealthy; restarting"
    stop_pid_file "${WORKER_PID_FILE}" "worker"
  fi

  local mock_flag=()
  local worker_args=(--socket "${WORKER_SOCKET}" --allowed-root "${WORKSPACE_DIR}" --token-file "${WORKER_TOKEN_FILE}")
  local import_roots=()
  local root
  IFS=':' read -r -a import_roots <<< "${LOCAL_FOLDER_ROOTS}"
  for root in "${import_roots[@]}"; do
    if [[ -n "${root}" && -d "${root}" ]]; then
      worker_args+=(--allowed-root "${root}")
    fi
  done
  if [[ "${MOCK}" == "1" ]]; then
    mock_flag=(--mock)
  fi
  echo "starting worker..."
  (
    cd "${ROOT_DIR}"
    if [[ "${#mock_flag[@]}" -gt 0 ]]; then
      nohup "${PYTHON_BIN}" -m app.mac_worker_service "${worker_args[@]}" "${mock_flag[@]}" >"${WORKER_LOG}" 2>&1 &
    else
      nohup "${PYTHON_BIN}" -m app.mac_worker_service "${worker_args[@]}" >"${WORKER_LOG}" 2>&1 &
    fi
    echo $! > "${WORKER_PID_FILE}"
  )
  for _ in $(seq 1 50); do
    if worker_healthy; then
      echo "worker ready: ${WORKER_SOCKET}"
      return 0
    fi
    sleep 0.1
  done
  echo "worker failed to become healthy. See ${WORKER_LOG}" >&2
  tail -50 "${WORKER_LOG}" >&2 || true
  exit 1
}

start_control_plane() {
  if is_pid_running "${CONTROL_PID_FILE}"; then
    local existing
    existing="$(cat "${CONTROL_PID_FILE}")"
    if curl -fsS "http://${HOST}:${PORT}/api/health" >/dev/null 2>&1; then
      echo "control plane already running pid=${existing} http://${HOST}:${PORT}"
      return 0
    fi
    stop_pid_file "${CONTROL_PID_FILE}" "control-plane"
  fi

  if curl -fsS "http://${HOST}:${PORT}/api/health" >/dev/null 2>&1; then
    echo "port ${PORT} already serves a control plane; reusing it"
    return 0
  fi

  echo "starting control plane..."
  (
    cd "${ROOT_DIR}"
    nohup env \
      CODEX_CLUSTER_MODE="${MODE}" \
      CODEX_CLUSTER_HOST="${HOST}" \
      CODEX_CLUSTER_PORT="${PORT}" \
      CODEX_CLUSTER_DATA_DIR="${DATA_DIR}" \
      CODEX_WORKSPACE_ROOT="${WORKSPACE_DIR}" \
      CODEX_LOCAL_FOLDER_ROOTS="${LOCAL_FOLDER_ROOTS}" \
      CODEX_MAC_WORKER_SOCKET="${WORKER_SOCKET}" \
      CODEX_MAC_WORKER_TOKEN_FILE="${WORKER_TOKEN_FILE}" \
      CODEX_DOCKER_MODE_ENABLED=false \
      CODEX_DEFAULT_COMMAND="${CODEX_DEFAULT_COMMAND}" \
      CODEX_TRAFFIC_MONITOR_ENABLED="${CODEX_TRAFFIC_MONITOR_ENABLED:-true}" \
      CODEX_AUTO_RESTART_ENABLED="${CODEX_AUTO_RESTART_ENABLED:-true}" \
      CODEX_THROUGHPUT_SCHEDULER="${CODEX_THROUGHPUT_SCHEDULER:-true}" \
      "${PYTHON_BIN}" run.py \
      >"${CONTROL_LOG}" 2>&1 &
    echo $! > "${CONTROL_PID_FILE}"
  )

  for _ in $(seq 1 80); do
    if curl -fsS "http://${HOST}:${PORT}/api/health" >/dev/null 2>&1; then
      echo "control plane ready: http://${HOST}:${PORT}"
      return 0
    fi
    sleep 0.15
  done
  echo "control plane failed to become healthy. See ${CONTROL_LOG}" >&2
  tail -80 "${CONTROL_LOG}" >&2 || true
  exit 1
}

start_worker
start_control_plane

cat <<EOF

local-mac is up
  WebUI:      http://${HOST}:${PORT}
  worker log: ${WORKER_LOG}
  ui log:     ${CONTROL_LOG}
  stop with:  scripts/macos_start_local_mac.sh --stop

Next:
  1) open WebUI and create a task, or
  2) seed from list:
       scripts/macos_start_from_list.py --api http://${HOST}:${PORT}
EOF
