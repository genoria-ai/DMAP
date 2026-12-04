#!/bin/bash

# Start Agent Worker (development mode)
cd "$(dirname "$0")/.."

if [ -z "$VIRTUAL_ENV" ]; then
    echo "[Warning]: No virtual environment detected."
    echo "Please activate: source .venv/bin/activate"
    exit 1
fi

source scripts/dev_env.sh

echo "[Info]: Agent Worker starting..."
python -m agent_worker.main
