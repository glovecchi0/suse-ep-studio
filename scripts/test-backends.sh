#!/bin/sh
# Run the whole test suite on the Kubernetes backends: a real Postgres and a real Garage (S3), in
# throw-away containers. The plain `pytest` uses SQLite and a folder; this covers the other path.
#
# Needs Docker (or Rancher Desktop with dockerd). Used by the CI too (.github/workflows/tests.yaml).
#
# Usage: scripts/test-backends.sh            (starts both, runs pytest, removes both)
#        scripts/test-backends.sh -k s3      (extra arguments go to pytest)
#
# Everything is local and temporary: passwords and keys are random, made for this run only.
set -eu
ROOT=$(cd "$(dirname "$0")/.." && pwd)

POSTGRES_IMAGE="${POSTGRES_IMAGE:-postgres:18}" # the major of deploy/postgres.yaml
GARAGE_IMAGE="${GARAGE_IMAGE:-dxflrs/garage:v2.6.0}"
PG_PORT="${PG_PORT:-55432}"
S3_PORT="${S3_PORT:-53900}"
PG_NAME=ep-studio-test-postgres
GARAGE_NAME=ep-studio-test-garage

remove_containers() { docker rm -f "$PG_NAME" "$GARAGE_NAME" >/dev/null 2>&1 || true; }
remove_containers  # leftovers of an interrupted run
WORK=$(mktemp -d)
trap 'remove_containers; rm -rf "$WORK"' EXIT INT TERM

PG_PASSWORD=$(openssl rand -hex 16)

docker pull -q "$POSTGRES_IMAGE" >/dev/null
docker pull -q "$GARAGE_IMAGE" >/dev/null

echo "== Postgres ($POSTGRES_IMAGE)"
docker run -d --name "$PG_NAME" -p "127.0.0.1:$PG_PORT:5432" \
    -e POSTGRES_USER=studio -e POSTGRES_PASSWORD="$PG_PASSWORD" -e POSTGRES_DB=studio \
    "$POSTGRES_IMAGE" >/dev/null

echo "== Garage ($GARAGE_IMAGE)"
cat > "$WORK/garage.toml" <<EOF
metadata_dir = "/var/lib/garage/meta"
data_dir = "/var/lib/garage/data"
db_engine = "sqlite"
replication_factor = 1
rpc_bind_addr = "[::]:3901"
rpc_public_addr = "127.0.0.1:3901"
rpc_secret = "$(openssl rand -hex 32)"

[s3_api]
s3_region = "garage"
api_bind_addr = "[::]:3900"
root_domain = ".s3.garage.localhost"
EOF
docker run -d --name "$GARAGE_NAME" -p "127.0.0.1:$S3_PORT:3900" \
    -v "$WORK/garage.toml:/etc/garage.toml:ro" "$GARAGE_IMAGE" >/dev/null

# RUST_LOG=warn: the CLI logs every RPC connection otherwise.
garage() { docker exec -e RUST_LOG=warn "$GARAGE_NAME" /garage "$@"; }

echo "== waiting for both"
i=0
until docker exec "$PG_NAME" pg_isready -U studio -d studio >/dev/null 2>&1 && garage status >/dev/null 2>&1; do
    i=$((i + 1))
    if [ "$i" -gt 60 ]; then
        echo "error: Postgres or Garage did not start in 60 seconds" >&2
        docker logs "$PG_NAME" >&2 || true
        docker logs "$GARAGE_NAME" >&2 || true
        exit 1
    fi
    sleep 1
done

# One Garage node holding all the data, then a bucket and a key that may use it.
NODE_ID=$(garage node id -q | cut -d@ -f1)
garage layout assign -z dc1 -c 1G "$NODE_ID" >/dev/null
garage layout apply --version 1 >/dev/null
KEY_ID="GK$(openssl rand -hex 12)"
KEY_SECRET=$(openssl rand -hex 32)
garage key import --yes -n studio-test "$KEY_ID" "$KEY_SECRET" >/dev/null
garage bucket create studio-test >/dev/null
garage bucket allow --read --write --owner studio-test --key studio-test >/dev/null

echo "== pytest on Postgres + Garage"
export EP_STUDIO_TEST_DATABASE_URL="postgresql://studio:$PG_PASSWORD@127.0.0.1:$PG_PORT/studio"
export EP_STUDIO_TEST_S3_ENDPOINT="http://127.0.0.1:$S3_PORT"
export EP_STUDIO_TEST_S3_BUCKET=studio-test
export EP_STUDIO_TEST_S3_REGION=garage
export EP_STUDIO_TEST_S3_ACCESS_KEY_ID="$KEY_ID"
export EP_STUDIO_TEST_S3_SECRET_ACCESS_KEY="$KEY_SECRET"
"$ROOT/.venv/bin/pytest" "$@"
