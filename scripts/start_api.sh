#!/bin/bash
set -e

echo "Running database migrations..."
alembic upgrade head

echo "Starting API Service..."
exec gunicorn api_service.main:app \
    --worker-class uvicorn.workers.UvicornWorker \
    --bind 0.0.0.0:8000 \
    --workers 4 \
    --timeout 120 \
    --graceful-timeout 30
