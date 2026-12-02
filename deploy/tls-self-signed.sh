#!/usr/bin/env bash
# Self-signed HTTPS certificate for the Studio's ingress, the same scheme as suse-ep-toolkit uses for
# Longhorn: a private CA (10 years) signs a server certificate (1 year) for HOST; both go into the
# Secret `ep-studio-tls` (namespace ep-studio) that deploy/ingress.yaml uses.
#
# Usage:  KUBECONFIG=<file> deploy/tls-self-signed.sh studio.<IP>.sslip.io
# Run it again to renew (e.g. after a year): it replaces the Secret. Keys are created in a temporary
# folder that is deleted at the end: nothing stays on disk, nothing is printed.
set -euo pipefail

HOST="${1:?usage: $0 <host, e.g. studio.1.2.3.4.sslip.io>}"
NAMESPACE="${NAMESPACE:-ep-studio}"

tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
umask 077
cd "$tmp"

cat > server.ext <<EXT
basicConstraints = CA:FALSE
keyUsage = digitalSignature, keyEncipherment
extendedKeyUsage = serverAuth
subjectAltName = DNS:${HOST}
EXT

openssl req -x509 -new -newkey rsa:4096 -nodes -sha256 -days 3650 \
  -keyout ca.key -out ca.crt -subj "/CN=${HOST}-ca" 2>/dev/null
openssl req -new -newkey rsa:4096 -nodes -sha256 \
  -keyout tls.key -out tls.csr -subj "/CN=${HOST}" 2>/dev/null
openssl x509 -req -in tls.csr -CA ca.crt -CAkey ca.key -CAcreateserial -sha256 -days 365 \
  -extfile server.ext -out server.crt 2>/dev/null
cat server.crt ca.crt > tls.crt

kubectl create namespace "$NAMESPACE" --dry-run=client -o yaml | kubectl apply -f - >/dev/null
kubectl create secret tls ep-studio-tls --cert=tls.crt --key=tls.key -n "$NAMESPACE" \
  --dry-run=client -o yaml | kubectl apply -f -
echo "certificate for ${HOST} valid until $(openssl x509 -noout -enddate -in server.crt | cut -d= -f2)"
