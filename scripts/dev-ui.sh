#!/bin/sh
# Start the Studio API in DEMO mode: fake Terraform, no AWS, no costs.
#
# - separate data folder (~/.ep-studio-dev), so your real deployments are untouched
# - fake terraform that simulates a ~1-2 minute apply/destroy with progress logs
# - any credentials are accepted (no STS check)
#
# Usage: scripts/dev-ui.sh            (then open http://127.0.0.1:8080)
#        FAKE_TF_DELAY=1 scripts/dev-ui.sh   (faster runs)
set -eu
ROOT=$(cd "$(dirname "$0")/.." && pwd)
DEV_HOME=${EP_STUDIO_DEV_HOME:-$HOME/.ep-studio-dev}

mkdir -p "$DEV_HOME"
cat > "$DEV_HOME/fake-terraform" <<EOF
#!/bin/sh
exec "$ROOT/.venv/bin/python" "$ROOT/tests/fake_terraform.py" "\$@"
EOF
chmod +x "$DEV_HOME/fake-terraform"

export EP_STUDIO_HOME="$DEV_HOME"
export EP_STUDIO_TERRAFORM_BIN="$DEV_HOME/fake-terraform"
export EP_STUDIO_SKIP_CREDS_VERIFY=1
export FAKE_TF_DELAY="${FAKE_TF_DELAY:-3}"

"$ROOT/.venv/bin/studio" init >/dev/null
echo "DEMO mode: data in $DEV_HOME, fake terraform (no AWS calls)"
exec "$ROOT/.venv/bin/studio" web "$@"
