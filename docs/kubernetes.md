# Kubernetes

How to run the Studio on a Kubernetes cluster, with the GitHub login, from the manifests in
[`deploy/`](../deploy) and the public image (see [container-image.md](container-image.md)). It is the
same Studio as on your machine: the CLI, the local demo and the local web UI with login are unchanged.

Tested on RKE2 1.35 (5 nodes on Google Cloud) and k3s 1.36 (5 nodes on AWS), both created with suse-ep-toolkit, with Longhorn and Traefik.

## What gets installed

| Object (namespace `ep-studio`) | File | Role |
|---|---|---|
| Postgres `ep-studio-db` (CloudNativePG), 2 instances, 5 GiB each | `postgres.yaml` | the database: users, encrypted credentials, labs, runs, login sessions |
| Garage `ep-studio-garage` (StatefulSet), 3 nodes, 10 GiB each | `garage/` | S3 store for the encrypted lab archives and logs; each object on all 3 nodes |
| PersistentVolumeClaim `ep-studio-data`, 20 GiB | `pvc.yaml` | the Studio's working space: Terraform's folders during a run, live logs, provider cache |
| Longhorn RecurringJobs `ep-studio-hourly`, `ep-studio-daily` (optional) | `longhorn/` | snapshots of the working volume: every hour (last 24) and every day (last 7) |
| Deployment `ep-studio`, **1 replica** | `deployment.yaml` | the Studio: web UI, API, TTL reaper, and the Terraform runs |
| Service + Ingress `ep-studio` | `service.yaml`, `ingress.yaml` | HTTPS access through the cluster's ingress controller |
| Secret `ep-studio-tls` | created by `deploy/tls-self-signed.sh` | HTTPS certificate |
| Secret `ep-studio-master-key` | created by `deploy/master-key.sh` | the key that decrypts all the Studio's data, kept off the volume; a copy lives in AWS Secrets Manager |
| Secret `ep-studio-github` | created by you with `kubectl` | GitHub login settings and the public address |
| Secret `ep-studio-db-app` | created by CloudNativePG | the database user's password and URL |
| Secrets `ep-studio-garage`, `ep-studio-s3` | created by `deploy/garage.sh` | the secret the Garage nodes share; the bucket and the Studio's key |
| CustomResourceDefinition `garagenodes.deuxfleurs.fr` (cluster-wide) | `garage/crd.yaml` | how the Garage nodes find each other |

Nothing specific to a cluster or a person is in the repository: the address is a placeholder replaced
at install time, the secrets are created with `kubectl`.

**Who creates the labs?** The Studio itself, inside its pod: it runs `terraform` as a child process,
exactly as on your machine (no Kubernetes Job, no access to the Kubernetes API). See
[Known limits](#known-limits).

## What the cluster needs

| Need | Why | On RKE2 from suse-ep-toolkit |
|---|---|---|
| a default StorageClass | the volumes of the Studio, Postgres and Garage | Longhorn ✔ |
| 3 nodes or more (recommended) | Postgres and Garage keep their copies on different nodes; on fewer nodes they still run, with less protection | 5 nodes ✔ |
| the CloudNativePG operator | runs Postgres | installed in step 5 |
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

### 5. The Postgres operator (CloudNativePG)

Once per cluster (other applications can use it too). Pinned version: change it on purpose, after
reading its release notes.

```bash
kubectl apply --server-side -f https://raw.githubusercontent.com/cloudnative-pg/cloudnative-pg/release-1.31/releases/cnpg-1.31.0.yaml
```

```bash
kubectl rollout status deployment -n cnpg-system cnpg-controller-manager
```

### 6. The Garage secret

The secret the three Garage nodes share, random, never printed:

```bash
deploy/garage.sh secret
```

### 7. Snapshots (Longhorn)

```bash
kubectl apply -k deploy/longhorn
```

Hourly and daily snapshots of the working volume, kept on the cluster's disks. Skip this on a
cluster without Longhorn.

### 8. The Studio, Postgres and Garage

```bash
kubectl kustomize deploy | sed "s/studio.example.invalid/$HOST/g" | kubectl apply -f -
```

The Studio's pod waits (`CreateContainerConfigError`) until the next step has made its S3 key.
Postgres takes a minute or two: CloudNativePG creates the database, its user and the Secret
`ep-studio-db-app` by itself.

### 9. Garage: join the nodes, create the bucket and the Studio's key

```bash
deploy/garage.sh init
```

It waits for the three Garage pods, gives each node 10 GB (`CAPACITY=...` to change it, the size of
its volume), creates the bucket `ep-studio` and a key that may use only that bucket, and puts them
in the Secret `ep-studio-s3`. The key is never printed. Running it again changes nothing.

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
| new version of the manifests | the `kubectl kustomize … \| kubectl apply -f -` command of step 8 again |
| Postgres status | `kubectl get clusters.postgresql.cnpg.io -n ep-studio` (`Cluster in healthy state`; the full name, because `cluster` alone may mean Cluster API's clusters) |
| Garage status | `kubectl exec -n ep-studio ep-studio-garage-0 -- /garage status` |
| any `studio` command (e.g. sessions) | `kubectl exec -n ep-studio deploy/ep-studio -- studio sessions` |
| log everyone out | `kubectl exec -n ep-studio deploy/ep-studio -- studio sessions --all` |
| renew the certificate (yearly) | step 1 again, then `kubectl rollout restart` is not needed: Traefik reloads it |
| change the GitHub settings | delete and recreate the Secret (step 3), then `kubectl rollout restart deploy/ep-studio -n ep-studio` |

Before a restart, check that no lab is `deploying` or `destroying` in the Studio (an admin sees them all
with *all users*).

## Moving an install from before Postgres and Garage

Earlier versions kept everything (SQLite and files) on the `ep-studio-data` volume. The new version
starts with an **empty** Postgres and Garage: nothing is copied over.

1. In the Studio, **destroy every lab** (an admin sees them all with *all users*) and wait until none
   is `deploying` or `destroying`.
2. Steps 5, 6 and 8, then step 9 (the Secrets of steps 1–4 stay as they are).
3. Log in again: users, AWS credentials and labs start from zero. The old files stay unused on the
   volume.

## Master key

| Situation | What to do |
|---|---|
| new install | `deploy/master-key.sh create` (step 4) |
| **new cluster**, same data (restored from a backup) | `deploy/master-key.sh restore`: the Secret again from the AWS copy, then step 8 |
| the Secret exists but has no AWS copy | `deploy/master-key.sh backup` |

The Studio checks the key at every start: with a key that is not the one its data was encrypted with
it stops with `this master key is not the one the Studio's data was encrypted with`, before changing
anything. Never delete the AWS copy while the Studio has data.

## Remove

**First destroy every lab from the Studio**: Postgres and Garage hold the only copy of their Terraform
state; without it, labs left running on AWS must be deleted by hand in the AWS console.

```bash
kubectl delete namespace ep-studio
```

```bash
kubectl delete crd garagenodes.deuxfleurs.fr
```

This deletes all the volumes too (Longhorn's `Delete` reclaim policy) and the Secrets. Then delete the
OAuth App on GitHub, the CloudNativePG operator if nothing else uses it, the snapshot schedule (`kubectl delete -k deploy/longhorn`) and, only
if the data is gone for good, the key's copy in AWS Secrets Manager (`ep-studio/master-key`).

## Known limits

- **One replica.** The reaper and the Terraform runs must not run twice, and the runs use the
  ReadWriteOnce working volume. Fine for a team.
- **Terraform runs inside the Studio's pod.** A restart of the pod (new image, node drained, crash)
  stops the runs in progress: those labs end up `failed`, and **Retry** in the UI resumes them. Running
  each apply/destroy as a Kubernetes Job would remove this limit (planned: the data is already in
  Postgres and Garage, outside the pod).
- **The labs' firewall.** SSH, kubectl (6443), HTTP and the VM consoles of a lab are open only to the
  Studio's outgoing IP (the node where its pod runs, check it with
  `kubectl exec -n ep-studio deploy/ep-studio -- curl -s https://ipv4.icanhazip.com`) and to the
  **Allowed IPs** chosen in Create: add yours there (**Add my IP**), or the kubeconfig will not work from
  your machine. See [Lab firewall](../README.md#lab-firewall-allowed-ips). If the pod moves to another
  node, a retry of the apply uses the new IP.
- **Back-ups**: Postgres and Garage keep several copies, but all on this cluster: they survive a node,
  not the loss of the cluster. Copies outside it (e.g. to AWS S3) are planned; the master key already
  has one in AWS Secrets Manager.

## Troubleshooting

| What you see | Likely cause |
|---|---|
| pod `CreateContainerConfigError` | a Secret is missing: `ep-studio-github` (step 3), `ep-studio-master-key` (step 4), `ep-studio-s3` (step 9) or `ep-studio-db-app` (Postgres not created yet: `kubectl get clusters.postgresql.cnpg.io -n ep-studio`) |
| Garage pods `CreateContainerConfigError` | the Secret `ep-studio-garage` is missing (step 6) |
| Garage pods running but not ready | normal until step 9; after it, `garage status` shows which node is missing |
| `kubectl apply` says `no matches for kind "Cluster"` | the CloudNativePG operator is not installed (step 5) |
| Studio log mentions `connection refused` / `database` at start | Postgres is not ready yet: the pod restarts by itself until it is |
| log `this master key is not the one the Studio's data was encrypted with` | the Secret holds another key: put back the right one (`restore` from the AWS copy) |
| pod restarting, log `PermissionError: ... '/data'` | `EP_STUDIO_HOME` is not `/data/studio`: use the Deployment of this repository |
| `error: refusing to listen on 0.0.0.0` in the log | the Secret lacks one of the `EP_STUDIO_GITHUB_*` keys |
| *The redirect_uri is not associated with this application* (on GitHub) | the OAuth App's callback is not `https://<HOST>/auth/callback`, or `EP_STUDIO_PUBLIC_URL` differs from the address you opened |
| HTTPS shows Traefik's default certificate | the Secret `ep-studio-tls` is missing (step 1) or was created for another host |
