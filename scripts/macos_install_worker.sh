#!/usr/bin/env bash
set -euo pipefail

if [[ "$(uname -s)" != "Darwin" ]]; then
  echo "This installer requires macOS." >&2
  exit 2
fi
if [[ "$(id -u)" -ne 0 ]]; then
  echo "Run with sudo after creating a standard macOS account for the worker." >&2
  exit 1
fi

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
INSTALL_DIR="/Library/Application Support/k8scodex-worker"
WORKER_USER="${1:-k8scodex-runner}"
CONTROL_USER="${2:-${SUDO_USER:-}}"
LOCAL_IMPORT_ROOT="${3:-}"
GROUP_NAME="k8scodex"
SHARED_DIR="/Users/Shared/k8scodex"
PLIST="/Library/LaunchDaemons/dev.k8scodex.worker.plist"
PYTHON_BIN="${PYTHON_BIN:-$(command -v python3)}"
WORKER_HOME="$(dscl . -read "/Users/${WORKER_USER}" NFSHomeDirectory | awk '{print $2}')"
WORKSPACE_ROOT="${SHARED_DIR}/workspaces"

if ! id "${WORKER_USER}" >/dev/null 2>&1; then
  echo "Worker account does not exist: ${WORKER_USER}" >&2
  echo "Create it as a Standard user in System Settings, then rerun this installer." >&2
  exit 1
fi
if [[ -z "${CONTROL_USER}" ]] || ! id "${CONTROL_USER}" >/dev/null 2>&1; then
  echo "Controller account does not exist: ${CONTROL_USER:-<empty>}" >&2
  exit 1
fi
LOCAL_IMPORT_ROOT="${LOCAL_IMPORT_ROOT:-/Users/${CONTROL_USER}/Desktop}"
if [[ ! -d "${LOCAL_IMPORT_ROOT}" ]]; then
  echo "Local import root does not exist: ${LOCAL_IMPORT_ROOT}" >&2
  exit 1
fi
if [[ -z "${PYTHON_BIN}" ]] || [[ ! -x "${PYTHON_BIN}" ]]; then
  echo "Python executable is not available: ${PYTHON_BIN:-<empty>}" >&2
  exit 1
fi
if ! sudo -H -u "${WORKER_USER}" "${PYTHON_BIN}" --version >/dev/null 2>&1; then
  echo "Worker account cannot execute Python: ${PYTHON_BIN}" >&2
  echo "Set PYTHON_BIN to a shared installation such as /opt/homebrew/bin/python3." >&2
  exit 1
fi

dseditgroup -o create "${GROUP_NAME}" 2>/dev/null || true
dseditgroup -o edit -a "${WORKER_USER}" -t user "${GROUP_NAME}"
dseditgroup -o edit -a "${CONTROL_USER}" -t user "${GROUP_NAME}"
install -d -o "${WORKER_USER}" -g "${GROUP_NAME}" -m 2770 "${SHARED_DIR}"
install -d -o root -g wheel -m 0755 "${INSTALL_DIR}"
ditto "${ROOT_DIR}/app" "${INSTALL_DIR}/app"
chown -R root:wheel "${INSTALL_DIR}/app"
chmod -R go-w "${INSTALL_DIR}/app"
chmod -R go+rX "${INSTALL_DIR}/app"
install -d -o "${WORKER_USER}" -g "${GROUP_NAME}" -m 2770 "${WORKSPACE_ROOT}"
if [[ ! -s "${SHARED_DIR}/worker.token" ]]; then
  openssl rand -hex 32 > "${SHARED_DIR}/worker.token"
fi
chown root:"${GROUP_NAME}" "${SHARED_DIR}/worker.token"
chmod 0640 "${SHARED_DIR}/worker.token"

sed \
  -e "s|__WORKER_USER__|${WORKER_USER}|g" \
  -e "s|__ROOT_DIR__|${INSTALL_DIR}|g" \
  -e "s|__PYTHON_BIN__|${PYTHON_BIN}|g" \
  -e "s|__WORKER_HOME__|${WORKER_HOME}|g" \
  -e "s|__WORKSPACE_ROOT__|${WORKSPACE_ROOT}|g" \
  -e "s|__LOCAL_IMPORT_ROOT__|${LOCAL_IMPORT_ROOT}|g" \
  "${ROOT_DIR}/scripts/dev.k8scodex.worker.plist.template" > "${PLIST}"
chown root:wheel "${PLIST}"
chmod 0644 "${PLIST}"
plutil -lint "${PLIST}"
launchctl bootout system/dev.k8scodex.worker 2>/dev/null || true
launchctl bootstrap system "${PLIST}"
launchctl enable system/dev.k8scodex.worker
launchctl kickstart -k system/dev.k8scodex.worker

echo "local-mac worker installed"
echo "  user:      ${WORKER_USER}"
echo "  socket:    ${SHARED_DIR}/worker.sock"
echo "  workspace: ${WORKSPACE_ROOT}"
echo "  imports:   ${LOCAL_IMPORT_ROOT}"
echo "The worker account must have macOS file permission to read and write imported folders."
echo "Log out and back in so ${CONTROL_USER} receives the ${GROUP_NAME} group membership."
