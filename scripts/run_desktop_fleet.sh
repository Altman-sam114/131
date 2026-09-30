#!/usr/bin/env bash
set -euo pipefail
ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
export CODEX_LOCAL_FOLDER_ROOTS="${CODEX_LOCAL_FOLDER_ROOTS:-/Users/a114514/Desktop:/Users/a114514/Desktop/codex}"
export CODEX_MAC_WORKER_ALLOWED_ROOT="${CODEX_MAC_WORKER_ALLOWED_ROOT:-/private/tmp/k8scodex-local-mac/workspaces}"
export CODEX_CLUSTER_PORT="${CODEX_CLUSTER_PORT:-18084}"
cd "$ROOT_DIR"
bash scripts/macos_start_local_mac.sh --stop || true
# ensure worker allowed roots include Desktop/codex by env used in start script
CODEX_LOCAL_FOLDER_ROOTS="$CODEX_LOCAL_FOLDER_ROOTS" bash scripts/macos_start_local_mac.sh --port "$CODEX_CLUSTER_PORT"
python3 scripts/batch_resume_desktop_projects.py
echo "fleet launched: http://127.0.0.1:${CODEX_CLUSTER_PORT}"
