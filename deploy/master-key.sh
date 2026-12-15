#!/usr/bin/env bash
# The Studio's master key, kept outside its data: in the Kubernetes Secret `ep-studio-master-key`
# (namespace ep-studio) that deploy/deployment.yaml reads, with a copy in AWS Secrets Manager so the
# data can still be decrypted if the cluster is lost.
#
# Usage, with the cluster's kubeconfig and your AWS credentials in the shell (as for the AWS CLI):
#   KUBECONFIG=<file> deploy/master-key.sh create    new install: new key, copy first, then the Secret
#   KUBECONFIG=<file> deploy/master-key.sh restore   new cluster: the Secret again, from the copy
#   KUBECONFIG=<file> deploy/master-key.sh backup    the Secret exists but has no copy yet: make it
#
# It never replaces an existing key (in the cluster or in AWS): a new key makes all existing data
# unreadable. The key is never printed; it only passes through a temporary file (mode 0600) that is
# deleted at the end.
#
# Settings: AWS_REGION (default eu-central-1), KEY_SECRET_NAME (default ep-studio/master-key),
# NAMESPACE (default ep-studio).
set -euo pipefail

ACTION="${1:-}"
NAMESPACE="${NAMESPACE:-ep-studio}"
K8S_SECRET="ep-studio-master-key"
KEY_SECRET_NAME="${KEY_SECRET_NAME:-ep-studio/master-key}"
export AWS_REGION="${AWS_REGION:-eu-central-1}"
export AWS_PAGER=""

die() { echo "error: $*" >&2; exit 1; }

case "$ACTION" in
  create|restore|backup) ;;
  *) die "usage: $0 create|restore|backup (see the comments at the top of this script)" ;;
esac

command -v kubectl >/dev/null || die "kubectl not found"
command -v aws >/dev/null || die "aws CLI not found"
command -v openssl >/dev/null || die "openssl not found"

# Fail before doing anything if either side is unreachable.
kubectl version --request-timeout=15s >/dev/null 2>&1 || die "cannot reach the cluster: check KUBECONFIG"
account="$(aws sts get-caller-identity --query Account --output text 2>/dev/null)" \
  || die "no valid AWS credentials in this shell: export them as for the AWS CLI"

k8s_secret_exists() { kubectl get secret "$K8S_SECRET" -n "$NAMESPACE" >/dev/null 2>&1; }
# "missing", "active" or "deleted" (scheduled for deletion: unusable, and its name stays taken).
aws_copy_state() {
  local deleted
  deleted="$(aws secretsmanager describe-secret --secret-id "$KEY_SECRET_NAME" --query DeletedDate --output text 2>/dev/null)" \
    || { echo missing; return; }
  if [ "$deleted" = "None" ]; then echo active; else echo deleted; fi
}
aws_copy_exists() { [ "$(aws_copy_state)" != "missing" ]; }
refuse_if_deleted() {
  [ "$(aws_copy_state)" = "deleted" ] && die "$KEY_SECRET_NAME is scheduled for deletion in AWS ($AWS_REGION). To reuse that key: aws secretsmanager restore-secret --secret-id $KEY_SECRET_NAME, then run this again. To start over with a new key (only if no data needs it): aws secretsmanager delete-secret --secret-id $KEY_SECRET_NAME --force-delete-without-recovery, then 'create'"
  return 0
}

tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
umask 077
keyfile="$tmp/master-key"

# The key must be 32 bytes of base64, as the Studio expects (checked before saving, never shown).
check_key() {
  [ "$(openssl base64 -d -A < "$keyfile" 2>/dev/null | wc -c | tr -d ' ')" = "32" ] \
    || die "the key is not 32 bytes of base64: nothing saved"
}

save_k8s_secret() {
  check_key
  kubectl create namespace "$NAMESPACE" --dry-run=client -o yaml | kubectl apply -f - >/dev/null
  kubectl create secret generic "$K8S_SECRET" -n "$NAMESPACE" --from-file=master-key="$keyfile" >/dev/null
  echo "Kubernetes Secret $NAMESPACE/$K8S_SECRET created"
}

save_aws_copy() {
  check_key
  aws secretsmanager create-secret --name "$KEY_SECRET_NAME" \
    --description "SUSE EP Studio master key: decrypts all of the Studio's data. Do not delete." \
    --secret-string "file://$keyfile" >/dev/null
  echo "copy saved in AWS Secrets Manager: $KEY_SECRET_NAME (account $account, $AWS_REGION)"
}

refuse_if_deleted

case "$ACTION" in
  create)
    k8s_secret_exists && die "$NAMESPACE/$K8S_SECRET already exists: the Studio already has a key (use 'backup' to copy it)"
    aws_copy_exists && die "$KEY_SECRET_NAME already exists in AWS ($AWS_REGION): use 'restore' to reuse that key"
    openssl rand -base64 32 | tr -d '\n' > "$keyfile"
    save_aws_copy   # copy first: a key without a copy never exists
    save_k8s_secret
    ;;
  restore)
    k8s_secret_exists && die "$NAMESPACE/$K8S_SECRET already exists: nothing to restore"
    aws_copy_exists || die "$KEY_SECRET_NAME not found in AWS ($AWS_REGION, account $account)"
    aws secretsmanager get-secret-value --secret-id "$KEY_SECRET_NAME" \
      --query SecretString --output text | tr -d '\n' > "$keyfile"
    save_k8s_secret
    ;;
  backup)
    k8s_secret_exists || die "$NAMESPACE/$K8S_SECRET not found: use 'create' for a new install"
    aws_copy_exists && die "$KEY_SECRET_NAME already exists in AWS ($AWS_REGION): it is never overwritten"
    kubectl get secret "$K8S_SECRET" -n "$NAMESPACE" -o jsonpath='{.data.master-key}' \
      | openssl base64 -d -A > "$keyfile"
    save_aws_copy
    ;;
esac
