#!/bin/sh
# Start the web UI in REAL mode on localhost (real Terraform, real cloud credentials, no demo).
#
# Runs on http://127.0.0.1:8080 as the local user (no GitHub OAuth setup required).
# Uses ~/.ep-studio, real Terraform, and your real AWS / DigitalOcean credentials.
#
# Usage: scripts/real-ui.sh
#        scripts/real-ui.sh --port 8081
set -eu
ROOT=$(cd "$(dirname "$0")/.." && pwd)

exec "$ROOT/.venv/bin/studio" web --real "$@"
