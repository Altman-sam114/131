#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SOCKET_PATH="${CODEX_MAC_WORKER_SOCKET:-/Users/Shared/k8scodex/worker.sock}"
TOKEN_FILE="${CODEX_MAC_WORKER_TOKEN_FILE:-/Users/Shared/k8scodex/worker.token}"
ALLOWED_ROOT="${CODEX_MAC_WORKER_ALLOWED_ROOT:-${HOME}/CodexWorkspaces/k8scodex}"
LOCAL_FOLDER_ROOTS="${CODEX_LOCAL_FOLDER_ROOTS:-${HOME}/Desktop}"
PYTHON_BIN="${PYTHON_BIN:-python3}"
MOCK_ARG=()

if [[ "${1:-}" == "--mock" ]]; then
  MOCK_ARG=(--mock)
  shift
fi
if [[ $# -gt 0 ]]; then
  echo "Usage: scripts/macos_run_worker.sh [--mock]" >&2
  exit 2
fi
if [[ "$(uname -s)" != "Darwin" && "${CODEX_MAC_WORKER_ALLOW_NON_DARWIN:-false}" != "true" ]]; then
  echo "local-mac worker requires macOS" >&2
  exit 2
fi

mkdir -p "$(dirname "${SOCKET_PATH}")" "${ALLOWED_ROOT}"
if [[ ! -s "${TOKEN_FILE}" ]]; then
  umask 0077
  openssl rand -hex 32 > "${TOKEN_FILE}"
fi
chmod 0600 "${TOKEN_FILE}"
ARGS=(--socket "${SOCKET_PATH}" --allowed-root "${ALLOWED_ROOT}" --token-file "${TOKEN_FILE}")
IFS=':' read -r -a IMPORT_ROOTS <<< "${LOCAL_FOLDER_ROOTS}"
for root in "${IMPORT_ROOTS[@]}"; do
  if [[ -n "${root}" && -d "${root}" ]]; then
    ARGS+=(--allowed-root "${root}")
  fi
done

cd "${ROOT_DIR}"
if [[ "${#MOCK_ARG[@]}" -gt 0 ]]; then
  exec "${PYTHON_BIN}" -m app.mac_worker_service "${ARGS[@]}" "${MOCK_ARG[@]}"
fi
exec "${PYTHON_BIN}" -m app.mac_worker_service "${ARGS[@]}"
