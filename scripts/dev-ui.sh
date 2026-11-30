#!/bin/sh
# Shortcut: the web UI DEMO with the fake GitHub login.
#
# `studio web` without GitHub settings is always a demo (fake Terraform, no AWS, no costs, data in
# ~/.ep-studio-dev, never your real ~/.ep-studio). This script adds:
# - login with a FAKE GitHub served by the Studio itself: pick alice or bob (users), carol (admin),
#   mallory (not in a team);
# - EP_STUDIO_GITHUB_* removed from the environment, so a real OAuth App in your shell is not used.
#
# Usage: scripts/dev-ui.sh            (then open http://127.0.0.1:8080)
#        FAKE_TF_DELAY=1 scripts/dev-ui.sh   (faster runs; default 3 seconds per step)
#        EP_STUDIO_FAKE_GITHUB=0 scripts/dev-ui.sh   (demo without login, same as plain `studio web`)
#        EP_STUDIO_DEMO_HOME=~/other-demo scripts/dev-ui.sh   (another demo data folder)
set -eu
ROOT=$(cd "$(dirname "$0")/.." && pwd)

export EP_STUDIO_FAKE_GITHUB="${EP_STUDIO_FAKE_GITHUB:-1}"
export FAKE_TF_DELAY="${FAKE_TF_DELAY:-3}"
unset EP_STUDIO_GITHUB_CLIENT_ID EP_STUDIO_GITHUB_CLIENT_SECRET EP_STUDIO_GITHUB_ORG

exec "$ROOT/.venv/bin/studio" web "$@"
