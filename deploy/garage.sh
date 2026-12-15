#!/usr/bin/env bash
# Garage, the Studio's S3 store (deploy/garage/): the two steps that need secrets, so they are not
# in the YAML. Both can be run again: they never replace a secret or redo what is done.
#
# Usage, with the cluster's kubeconfig in the shell:
#   KUBECONFIG=<file> deploy/garage.sh secret   before the first install: the secret the Garage nodes
#                                               share (Secret ep-studio-garage, random)
#   KUBECONFIG=<file> deploy/garage.sh init     once the Garage pods run: joins the 3 nodes, creates
#                                               the bucket and the Studio's key, and puts them in the
#                                               Secret ep-studio-s3 that the Studio reads
#
# Keys and secrets are never printed; they pass only through a temporary file (mode 0600).
# Settings: NAMESPACE (default ep-studio), BUCKET (default ep-studio), CAPACITY per node (default 10G,
# the size of each data volume).
set -euo pipefail

ACTION="${1:-}"
NAMESPACE="${NAMESPACE:-ep-studio}"
BUCKET="${BUCKET:-ep-studio}"
CAPACITY="${CAPACITY:-10G}"
STS="ep-studio-garage"
NODES=3
RPC_SECRET="ep-studio-garage"
S3_SECRET="ep-studio-s3"

die() { echo "error: $*" >&2; exit 1; }

case "$ACTION" in
  secret|init) ;;
  *) die "usage: $0 secret|init (see the comments at the top of this script)" ;;
esac

command -v kubectl >/dev/null || die "kubectl not found"
command -v openssl >/dev/null || die "openssl not found"
kubectl version --request-timeout=15s >/dev/null 2>&1 || die "cannot reach the cluster: check KUBECONFIG"

secret_exists() { kubectl get secret "$1" -n "$NAMESPACE" >/dev/null 2>&1; }

tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
umask 077

if [ "$ACTION" = "secret" ]; then
  if secret_exists "$RPC_SECRET"; then
    echo "Secret $RPC_SECRET already exists: nothing to do."
    exit 0
  fi
  kubectl get namespace "$NAMESPACE" >/dev/null 2>&1 || kubectl create namespace "$NAMESPACE" >/dev/null
  printf 'rpc-secret=%s\n' "$(openssl rand -hex 32)" > "$tmp/rpc"
  kubectl create secret generic "$RPC_SECRET" -n "$NAMESPACE" --from-env-file="$tmp/rpc" >/dev/null
  echo "Secret $RPC_SECRET created."
  exit 0
fi

# --- init ---------------------------------------------------------------------------------------
garage_on() { local pod="$1"; shift; kubectl exec -n "$NAMESPACE" "$pod" -c garage -- /garage "$@"; }
garage() { garage_on "$STS-0" "$@"; }

echo "Waiting for the $NODES Garage pods..."
for i in $(seq 0 $((NODES - 1))); do
  kubectl wait -n "$NAMESPACE" --for=jsonpath='{.status.phase}'=Running "pod/$STS-$i" --timeout=300s >/dev/null \
    || die "pod $STS-$i is not running: kubectl -n $NAMESPACE describe pod $STS-$i"
done

ids=()
for i in $(seq 0 $((NODES - 1))); do
  ids+=("$(garage_on "$STS-$i" node id -q | cut -d@ -f1)")
done

echo "Waiting for the nodes to find each other..."
for _ in $(seq 1 60); do
  status="$(garage status 2>/dev/null || true)"
  found=0
  for id in "${ids[@]}"; do
    grep -q "^${id:0:16}" <<<"$status" && found=$((found + 1))
  done
  [ "$found" -eq "$NODES" ] && break
  sleep 5
done
[ "$found" -eq "$NODES" ] || die "only $found of $NODES Garage nodes see each other: kubectl -n $NAMESPACE logs $STS-0"

version="$(garage layout show | sed -n 's/^Current cluster layout version: //p')"
if [ "$version" = "0" ]; then
  for id in "${ids[@]}"; do
    garage layout assign -z dc1 -c "$CAPACITY" "$id" >/dev/null
  done
  garage layout apply --version 1 >/dev/null
  echo "Layout: $NODES nodes, $CAPACITY each."
else
  echo "Layout already set (version $version): unchanged."
fi

if garage bucket info "$BUCKET" >/dev/null 2>&1; then
  echo "Bucket $BUCKET already exists."
else
  garage bucket create "$BUCKET" >/dev/null
  echo "Bucket $BUCKET created."
fi

if secret_exists "$S3_SECRET"; then
  echo "Secret $S3_SECRET already exists: the Studio's key is unchanged."
  exit 0
fi
# Garage makes the key; its output goes straight to the temporary file, never to the screen.
garage key create ep-studio > "$tmp/key"
key_id="$(sed -n 's/^Key ID:[[:space:]]*//p' "$tmp/key")"
secret_key="$(sed -n 's/^Secret key:[[:space:]]*//p' "$tmp/key")"
[ -n "$key_id" ] && [ -n "$secret_key" ] || die "could not read the key made by 'garage key create'"
{
  printf 'EP_STUDIO_S3_ENDPOINT=http://%s:3900\n' "$STS"
  printf 'EP_STUDIO_S3_BUCKET=%s\n' "$BUCKET"
  printf 'EP_STUDIO_S3_ACCESS_KEY_ID=%s\n' "$key_id"
  printf 'EP_STUDIO_S3_SECRET_ACCESS_KEY=%s\n' "$secret_key"
} > "$tmp/s3"
garage bucket allow --read --write --owner "$BUCKET" --key "$key_id" >/dev/null
kubectl create secret generic "$S3_SECRET" -n "$NAMESPACE" --from-env-file="$tmp/s3" >/dev/null
echo "Key for the Studio created, Secret $S3_SECRET created."
