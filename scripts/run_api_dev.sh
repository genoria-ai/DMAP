#!/bin/bash

# Start API Service (development mode)
cd "$(dirname "$0")/.."

if [ -z "$VIRTUAL_ENV" ]; then
    echo "[Warning]: No virtual environment detected."
    echo "Please activate: source .venv/bin/activate"
    exit 1
fi

source scripts/dev_env.sh

echo "[Info]: API Service starting..."
uvicorn api_service.main:app \
    --host 0.0.0.0 \
    --port 8000 \
    --reload \
    --reload-dir api_service \
    --reload-dir contracts \
    --reload-dir infra \
    --reload-dir models
