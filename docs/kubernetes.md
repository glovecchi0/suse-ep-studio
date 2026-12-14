# Kubernetes

How to run the Studio on a Kubernetes cluster, with the GitHub login, from the manifests in
[`deploy/`](../deploy) and the public image (see [container-image.md](container-image.md)). It is the
same Studio as on your machine: the CLI, the local demo and the local web UI with login are unchanged.

Tested on RKE2 1.35 (5 nodes on Google Cloud, created with suse-ep-toolkit), Longhorn and Traefik.

## What gets installed

| Object (namespace `ep-studio`) | File | Role |
|---|---|---|
| PersistentVolumeClaim `ep-studio-data`, 20 GiB | `pvc.yaml` | all the Studio's data: database, encrypted lab archives, caches |
| Longhorn RecurringJobs `ep-studio-hourly`, `ep-studio-daily` (optional) | `longhorn/` | snapshots of the data volume: every hour (last 24) and every day (last 7) |
| Deployment `ep-studio`, **1 replica** | `deployment.yaml` | the Studio: web UI, API, TTL reaper, and the Terraform runs |
| Service + Ingress `ep-studio` | `service.yaml`, `ingress.yaml` | HTTPS access through the cluster's ingress controller |
| Secret `ep-studio-tls` | created by `deploy/tls-self-signed.sh` | HTTPS certificate |
| Secret `ep-studio-master-key` | created by `deploy/master-key.sh` | the key that decrypts all the Studio's data, kept off the volume; a copy lives in AWS Secrets Manager |
| Secret `ep-studio-github` | created by you with `kubectl` | GitHub login settings and the public address |

Nothing specific to a cluster or a person is in the repository: the address is a placeholder replaced
at install time, the secrets are created with `kubectl`.

**Who creates the labs?** The Studio itself, inside its pod: it runs `terraform` as a child process,
exactly as on your machine (no Kubernetes Job, no access to the Kubernetes API). See
[Known limits](#known-limits).

## What the cluster needs

| Need | Why | On RKE2 from suse-ep-toolkit |
|---|---|---|
| a default StorageClass | the data volume | Longhorn ✔ |
| a default ingress controller reachable on 443 | the web UI | Traefik ✔ |
| outgoing internet | GitHub (harvester-cloud, login), Terraform registry, AWS, the Harvester disk image | ✔ |
| a hostname pointing at the ingress | the address and the GitHub callback | `studio.<IP>.sslip.io` (no DNS to set up) |
| about 1 GB of free disk per lab being created at the same time | harvester-cloud downloads a ~500 MB disk image into the lab folder | 20 GiB volume |

Below, `<IP>` is the public IP that the cluster's other web UIs use (e.g. Rancher's
`rancher.<IP>.sslip.io`), and `HOST=studio.<IP>.sslip.io`.

## Install (once)

From the repository, with the cluster's kubeconfig (the file, never pasted anywhere):

```bash
cd ~/suse/suse-ep-studio
```

```bash
export KUBECONFIG=<path to the cluster's kubeconfig>
```

```bash
HOST=studio.<IP>.sslip.io
```

### 1. HTTPS certificate

Self-signed, the same scheme as suse-ep-toolkit uses for Longhorn: a private CA signs a certificate for
`HOST`, valid 1 year. Browsers show a warning to accept once, as for Rancher. The keys are generated in a
temporary folder, deleted at the end.

```bash
deploy/tls-self-signed.sh "$HOST"
```

### 2. A GitHub OAuth App for this address

One OAuth App per address: the one for `http://127.0.0.1:8080` stays for your machine. In the
organisation: **Settings** → **Developer settings** → **OAuth Apps** → **New OAuth App** (details in
[github-login.md](github-login.md#3-the-oauth-app-once)):

| Field | Value |
|---|---|
| Application name | e.g. `EP Studio (GCP)` |
| Homepage URL | `https://studio.<IP>.sslip.io` |
| Authorization callback URL | `https://studio.<IP>.sslip.io/auth/callback` |

**Register application**, then **Generate a new client secret** and keep it in your password manager.

### 3. The GitHub Secret

Paste the organisation name, the **new** app's Client ID and its secret, each followed by Enter (the
secret stays invisible):

```bash
read -r GH_ORG && read -r GH_ID && read -rs GH_SECRET
```

```bash
kubectl create namespace ep-studio --dry-run=client -o yaml | kubectl apply -f -
```

```bash
kubectl create secret generic ep-studio-github -n ep-studio --from-literal=EP_STUDIO_GITHUB_ORG="$GH_ORG" --from-literal=EP_STUDIO_GITHUB_CLIENT_ID="$GH_ID" --from-literal=EP_STUDIO_GITHUB_CLIENT_SECRET="$GH_SECRET" --from-literal=EP_STUDIO_PUBLIC_URL="https://$HOST" && unset GH_SECRET
```

`EP_STUDIO_PUBLIC_URL` is what makes the GitHub callback, the secure cookies and the cross-site check
use the public `https://` address.

### 4. The master key

All the Studio's data is encrypted with one key. It goes in a Secret, not on the data volume, and the
script first saves a copy in **AWS Secrets Manager** (`ep-studio/master-key`, eu-central-1): if the
cluster is lost, that copy is the only way to read the data again. It needs your AWS credentials in
this shell, as for the AWS CLI, with the right to use Secrets Manager. The key is never printed.

```bash
deploy/master-key.sh create
```

It refuses to replace a key that exists, in the cluster or in AWS: a new key would make all existing
data unreadable. Other region or name: `AWS_REGION=... KEY_SECRET_NAME=... deploy/master-key.sh create`.

### 5. Snapshots (Longhorn)

```bash
kubectl apply -k deploy/longhorn
```

Hourly and daily snapshots of the data volume, kept on the cluster's disks: they undo a mistake or a
broken database, not the loss of the cluster. Skip this on a cluster without Longhorn.

### 6. The Studio

```bash
kubectl kustomize deploy | sed "s/studio.example.invalid/$HOST/g" | kubectl apply -f -
```

```bash
kubectl rollout status deploy/ep-studio -n ep-studio
```

Open `https://studio.<IP>.sslip.io`, accept the certificate warning, **Log in with GitHub**.

## Day to day

| Task | Command |
|---|---|
| status | `kubectl get pods,pvc,ingress -n ep-studio` |
| logs | `kubectl logs -n ep-studio deploy/ep-studio -f` |
| **new image** (after running the Image pipeline) | `kubectl rollout restart deploy/ep-studio -n ep-studio`: **not while a lab is being created or destroyed** (see below) |
| new version of the manifests | the `kubectl kustomize … \| kubectl apply -f -` command of step 6 again |
| any `studio` command (e.g. sessions) | `kubectl exec -n ep-studio deploy/ep-studio -- studio sessions` |
| log everyone out | `kubectl exec -n ep-studio deploy/ep-studio -- studio sessions --all` |
| renew the certificate (yearly) | step 1 again, then `kubectl rollout restart` is not needed: Traefik reloads it |
| change the GitHub settings | delete and recreate the Secret (step 3), then `kubectl rollout restart deploy/ep-studio -n ep-studio` |

Before a restart, check that no lab is `deploying` or `destroying` in the Studio (an admin sees them all
with *all users*).

## Master key

| Situation | What to do |
|---|---|
| new install | `deploy/master-key.sh create` (step 4) |
| **new cluster**, same data (restored from a backup) | `deploy/master-key.sh restore`: the Secret again from the AWS copy, then step 6 |
| the Secret exists but has no AWS copy | `deploy/master-key.sh backup` |

The Studio checks the key at every start: with a key that is not the one its data was encrypted with
it stops with `this master key is not the one the Studio's data was encrypted with`, before changing
anything. Never delete the AWS copy while the Studio has data.

## Remove

**First destroy every lab from the Studio**: the volume holds the only copy of their Terraform state;
without it, labs left running on AWS must be deleted by hand in the AWS console.

```bash
kubectl delete namespace ep-studio
```

This deletes the volume too (Longhorn's `Delete` reclaim policy) and the master key Secret. Then
delete the OAuth App on GitHub, the snapshot schedule (`kubectl delete -k deploy/longhorn`) and, only
if the data is gone for good, the key's copy in AWS Secrets Manager (`ep-studio/master-key`).

## Known limits

- **One replica.** The data is SQLite and files on a ReadWriteOnce volume; the reaper and the Terraform
  runs must not run twice. Fine for a team; more replicas need Postgres and shared storage first.
- **Terraform runs inside the Studio's pod.** A restart of the pod (new image, node drained, crash)
  stops the runs in progress: those labs end up `failed`, and **Retry** in the UI resumes them. Running
  each apply/destroy as a Kubernetes Job would remove this limit; it needs shared storage, Postgres and
  Kubernetes permissions for the Studio, so it is left for when it is really needed.
- **The labs' firewall.** SSH, kubectl (6443), HTTP and the VM consoles of a lab are open only to the
  Studio's outgoing IP (the node where its pod runs, check it with
  `kubectl exec -n ep-studio deploy/ep-studio -- curl -s https://ipv4.icanhazip.com`) and to the
  **Allowed IPs** chosen in Create: add yours there (**Add my IP**), or the kubeconfig will not work from
  your machine. See [Lab firewall](../README.md#lab-firewall-allowed-ips). If the pod moves to another
  node, a retry of the apply uses the new IP.
- **Back-ups**: the volume is the Studio's whole state; the snapshots of `deploy/longhorn` stay on the
  cluster's disks. Copies outside the cluster come with Garage (S3); the master key already has one.

## Troubleshooting

| What you see | Likely cause |
|---|---|
| pod `CreateContainerConfigError` | the Secret `ep-studio-github` (step 3) or `ep-studio-master-key` (step 4) is missing |
| log `this master key is not the one the Studio's data was encrypted with` | the Secret holds another key: put back the right one (`restore` from the AWS copy) |
| pod restarting, log `PermissionError: ... '/data'` | `EP_STUDIO_HOME` is not `/data/studio`: use the Deployment of this repository |
| `error: refusing to listen on 0.0.0.0` in the log | the Secret lacks one of the `EP_STUDIO_GITHUB_*` keys |
| *The redirect_uri is not associated with this application* (on GitHub) | the OAuth App's callback is not `https://<HOST>/auth/callback`, or `EP_STUDIO_PUBLIC_URL` differs from the address you opened |
| HTTPS shows Traefik's default certificate | the Secret `ep-studio-tls` is missing (step 1) or was created for another host |
