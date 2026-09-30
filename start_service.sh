#!/bin/sh
cd "$(dirname "$0")"
exec "${PYTHON_BIN:-python3}" start_service.py "$@"
