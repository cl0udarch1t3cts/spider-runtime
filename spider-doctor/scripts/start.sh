#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/.."
# Create the internal task network without starting any OAuth-bearing image.
docker compose up --build -d egress-proxy
python3 scripts/preflight.py
# Publish-gate sandbox image; built here because it is never started as a service.
docker compose build verifier
docker compose up --build -d --wait --wait-timeout 180
docker compose ps -a
