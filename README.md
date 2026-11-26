# SUSE EP Studio

Web front-end (coming) and engine to deploy and destroy
[harvester-cloud](https://github.com/rancher/harvester-cloud) labs without touching Terraform.

**Current stage: step 1, the engine + CLI.** Scope: one local user, AWS only, `projects/aws` of harvester-cloud.

## How it works

Every deployment gets its own isolated, encrypted Terraform **workdir**:

```
studio deploy ──▶ lock ──▶ runs/<id>/ (plaintext, temporary)      ──▶ storage/<user>/<id>/workdir.tar.gz.enc
                          ├─ modules/, projects/   (harvester-cloud @ pinned commit)
                          └─ projects/aws/
                               terraform.tfvars, terraform.tfstate,
                               <prefix>-ssh_private_key.pem, <prefix>_kube_config.yml, ...
```

- **Whole workdir, not just the state.** harvester-cloud writes the SSH key and kubeconfig to `path.cwd`
  and reads the key back during destroy, so the Studio archives the entire workdir (minus the
  `.terraform/` provider cache). The source code is in the archive too: destroy always runs with the
  exact code that created the resources.
- **Saved no matter what.** Success, Terraform error or Ctrl-C: the workdir is archived before the
  plaintext copy is deleted. If the process is killed, `studio recover` (also run automatically at
  every command) saves leftover workdirs and releases stale locks.
- **Encrypted at rest.** AES-256-GCM, envelope encryption: a master key wraps one data key per
  deployment, which encrypts workdir, tfvars, logs and outputs. AWS credentials are encrypted with the
  master key. Plaintext only exists under `runs/` while Terraform is running.
- **One operation at a time** per deployment (lock in the DB).
- **Per-user scoping** is already in the data model (`user_id` on every deployment), even with a single user.

| Path in `$EP_STUDIO_HOME` (default `~/.ep-studio`) | Content |
|---|---|
| `master.key` | master key (0600). **Back it up**: without it nothing can be decrypted |
| `studio.db` | SQLite: users, encrypted credentials, deployments, runs |
| `storage/` | encrypted blobs (will become an S3 bucket) |
| `runs/`, `live-logs/` | plaintext, only during a run |
| `cache/` | harvester-cloud git clone, shared Terraform provider cache |

## Setup

Requirements: Python ≥ 3.12, Terraform, git.

```bash
python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'
```

```bash
source .venv/bin/activate
studio init
studio creds set
```

## Usage

Start from the upstream example
([`projects/aws/terraform.tfvars.example`](https://github.com/rancher/harvester-cloud/blob/main/projects/aws/terraform.tfvars.example)).
Constraints enforced by the Studio:

- `ssh_private_key_path` / `ssh_public_key_path` must stay `null` (the key must live in the workdir);
- `prefix` + `region` must be unique among your live deployments (AWS names would collide);
- no AWS credentials in the tfvars: they come from `studio creds set`.

```bash
studio deploy --tfvars ./lab.tfvars --name my-lab   # init + apply, live logs
studio list                                         # your deployments
studio show <id>                                    # status, outputs (sensitive masked), runs
studio logs <id> [--run N]                          # full log of a run
studio kubeconfig <id> -o ./harvester.yml           # Harvester kubeconfig (0600)
studio apply <id>                                   # retry after a failed apply
studio destroy <id>                                 # destroy; on success the archive is deleted
studio recover                                      # manual crash recovery
```

Environment variables:

| Variable | Default | Purpose |
|---|---|---|
| `EP_STUDIO_HOME` | `~/.ep-studio` | data folder |
| `EP_STUDIO_SOURCE` | `https://github.com/rancher/harvester-cloud.git` | git URL **or local checkout path** |
| `EP_STUDIO_SOURCE_REF` | `main` | branch, tag or commit |
| `EP_STUDIO_TERRAFORM_BIN` | `terraform` | Terraform binary |
| `EP_STUDIO_MASTER_KEY` | (unset) | base64 master key, overrides `master.key` (for Kubernetes) |

## Tests

```bash
.venv/bin/pytest -q
```

Tests use `tests/fake_terraform.py`, which mimics harvester-cloud on disk (writes the `.pem`, the
kubeconfig and the state in the cwd, and fails destroy if the `.pem` is missing). They run in a few
seconds and cost nothing.

## Known limits (step 1)

- The security group allows SSH only from the public IP of the machine running Terraform
  (`icanhazip.com` in harvester-cloud). Fine locally; it will matter when runs move to Kubernetes.
- No TTL / auto-destroy yet.
- Code layout: `src/ep_studio/` - `engine.py` (lifecycle), `crypto.py`, `storage.py`, `db.py`,
  `source.py`, `runner.py`, `cli.py`.
