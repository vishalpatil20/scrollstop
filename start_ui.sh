#!/usr/bin/env bash
set -e
cd "$(dirname "$0")"
echo "Starting ClipStudio UI at http://localhost:8765 ..."
exec .venv/bin/uvicorn ui_server:app --host 0.0.0.0 --port 8765
