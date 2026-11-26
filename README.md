# SUSE EP Studio

Web front-end (coming) and engine to deploy and destroy
[harvester-cloud](https://github.com/rancher/harvester-cloud) labs without touching Terraform.

**Current stage: step 1, the engine + CLI.** Scope: one local user, AWS only, `projects/aws` of
harvester-cloud, always from the **`main` branch** of the upstream GitHub repo.

**New here?** Follow [docs/getting-started.md](docs/getting-started.md): a full walkthrough with the
outputs of a real run.

## Quick memo

```bash
# once
python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'
```

```bash
# every new shell
source .venv/bin/activate
```

```bash
# once
studio init
```

```bash
# AWS credentials: paste the "export AWS_..." lines from the AWS access portal, then
studio creds set --from-env
unset AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY AWS_SESSION_TOKEN
```

```bash
# a lab
studio deploy --tfvars ./lab.tfvars --name test1
studio show <id>
studio kubeconfig <id> -o ~/test1.yml
studio destroy <id>
```

`<id>` is a placeholder: replace it with the real id (e.g. `hc-1f97b45b`), without `< >`.

### Environment variables

Nothing needs to be exported for normal use: the defaults are right.

| Variable | Default | When to set it |
|---|---|---|
| `EP_STUDIO_HOME` | `~/.ep-studio` | to keep Studio data somewhere else (e.g. a second, separate environment) |
| `EP_STUDIO_TERRAFORM_BIN` | `terraform` | if `terraform` is not in your `PATH`, or to use a specific version |
| `EP_STUDIO_MASTER_KEY` | (unset) | base64 master key instead of `master.key`. Meant for Kubernetes (from a Secret) |
| `EP_STUDIO_SOURCE` | `https://github.com/rancher/harvester-cloud.git` | **tests only**: a local folder with `modules/` and `projects/`. Do not set it for real labs |

```bash
# example: separate data folder for an experiment
export EP_STUDIO_HOME=~/.ep-studio-experiment
studio init
```

```bash
# back to defaults
unset EP_STUDIO_HOME EP_STUDIO_TERRAFORM_BIN EP_STUDIO_MASTER_KEY EP_STUDIO_SOURCE
```

## Where harvester-cloud lives

The Studio does not use your own checkout: it manages its copy of harvester-cloud `main`.

| Path | What | When it exists |
|---|---|---|
| `~/.ep-studio/cache/source/` | full git clone of `rancher/harvester-cloud`; `git fetch` on every new deploy | always |
| `~/.ep-studio/runs/<id>/` | per-deployment copy of `modules/` + `projects/` at the commit picked at deploy time; Terraform runs in `runs/<id>/projects/aws/` | **only while Terraform runs** |
| `~/.ep-studio/storage/local/<id>/workdir.tar.gz.enc` | that same workdir with state, `.pem`, kubeconfig: compressed and encrypted | from the first apply until a successful destroy |

- **New deployment** → latest commit of `main`.
- **Existing deployment** (`apply` retry, `destroy`) → always the commit it was created with,
  restored from its archive, even if `main` moved on. `studio show <id>` → `source_commit`.

## Commands

### Setup

| Command | What it does |
|---|---|
| `studio init` | creates `~/.ep-studio/`, the master key and the DB; leaves existing ones untouched |
| `studio creds set` | prompts for AWS access key id, secret, session token (typing is invisible); stores them encrypted, replacing previous ones. **Not for temporary `ASIA…` keys**: macOS truncates pasted lines at 1024 chars, and session tokens are often longer |
| `studio creds set --from-env` | **recommended for temporary keys**: reads `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_SESSION_TOKEN` from the current shell |
| `studio creds set --profile NAME` | reads a profile from `~/.aws/credentials` |
| `... --no-verify` | skip the check. By default, if the `aws` CLI is installed, credentials are verified with `aws sts get-caller-identity` and **not saved** if AWS rejects them |
| `studio creds status` | whether credentials are configured and when they were set (never the values) |

### Lifecycle

| Command | What it does |
|---|---|
| `studio deploy --tfvars FILE [--name NAME]` | creates a **new** deployment (new id) and runs `init` + `apply` with live logs |
| `studio apply ID` | re-runs `init` + `apply` on an **existing** deployment (after an error, Ctrl-C, `interrupted`) |
| `studio destroy ID [--yes]` | `destroy` from the saved workdir; without `--yes` asks you to type the id. On success the archive is deleted |
| `studio recover` | saves workdirs left by a crash and releases stale locks (also runs automatically on every command) |

### Inspection

| Command | What it does |
|---|---|
| `studio list [--all]` | your deployments; `--all` includes `destroyed` ones |
| `studio show ID` | status, prefix, region, commit, last error, outputs (sensitive ones masked), runs |
| `studio logs ID [--run N]` | full log of the latest run, or of run N (numbers in `show`) |
| `studio kubeconfig ID -o FILE [--force]` | writes the Harvester kubeconfig to FILE (0600); `--force` overwrites |
| `studio --help`, `studio <command> --help` | help |

### Deployment statuses

| Status | Meaning | Next |
|---|---|---|
| `pending` | created, never applied | `apply`, or `destroy` (instant) |
| `applying` / `destroying` | Terraform running | `logs`, `show` |
| `active` | lab ready | `show`, `kubeconfig`, `destroy`, `apply` (re-apply) |
| `failed` | apply failed or interrupted (workdir saved) | `logs`, then `apply` or `destroy` |
| `destroy_failed` | destroy failed (archive kept) | `logs`, then `destroy` again |
| `interrupted` | process died, workdir recovered | `apply` or `destroy` |
| `destroyed` | everything removed, archive included | visible only with `list --all` |

### tfvars rules

Start from the upstream example
([`projects/aws/terraform.tfvars.example`](https://github.com/rancher/harvester-cloud/blob/main/projects/aws/terraform.tfvars.example)).
Keep it outside git (`*.tfvars` is ignored).

- change `harvester_password` and `harvester_first_node_token` from the example values;
- `ssh_private_key_path` / `ssh_public_key_path` must stay `null` (the key must live in the workdir);
- `prefix` + `region` must be unique among your live deployments (AWS names would collide);
- no AWS credentials in the tfvars: they come from `studio creds set`.

## How it works

Every deployment gets its own isolated, encrypted Terraform **workdir**:

```
studio deploy ──▶ lock ──▶ runs/<id>/ (plaintext, temporary)      ──▶ storage/<user>/<id>/workdir.tar.gz.enc
                          ├─ modules/, projects/   (harvester-cloud main @ commit)
                          └─ projects/aws/
                               terraform.tfvars, terraform.tfstate,
                               <prefix>-ssh_private_key.pem, <prefix>_kube_config.yml, ...
```

- **Whole workdir, not just the state.** harvester-cloud writes the SSH key and kubeconfig to `path.cwd`
  and reads the key back during destroy, so the Studio archives the entire workdir (minus the
  `.terraform/` provider cache). The source code is in the archive too.
- **Saved no matter what.** Success, Terraform error or Ctrl-C: the workdir is archived before the
  plaintext copy is deleted. If the process is killed, `studio recover` saves leftover workdirs.
- **Encrypted at rest.** AES-256-GCM, envelope encryption: a master key wraps one data key per
  deployment, which encrypts workdir, tfvars, logs and outputs. AWS credentials are encrypted with the
  master key. Plaintext only exists under `runs/` while Terraform is running.
- **One operation at a time** per deployment (lock in the DB).
- **Per-user scoping** is already in the data model (`user_id` on every deployment).

| Path in `~/.ep-studio` | Content |
|---|---|
| `master.key` | master key (0600). **Back it up**: without it nothing can be decrypted, nothing can be destroyed |
| `studio.db` | SQLite: users, encrypted credentials, deployments, runs |
| `storage/` | encrypted blobs (will become an S3 bucket) |
| `runs/`, `live-logs/` | plaintext, only during a run |
| `cache/` | harvester-cloud clone, shared Terraform provider cache |

## Tests

```bash
.venv/bin/pytest -q
```

Tests use `tests/fake_terraform.py`, which mimics harvester-cloud on disk (writes the `.pem`, the
kubeconfig and the state in the cwd, and fails destroy if the `.pem` is missing). They run in a few
seconds and cost nothing.

## Known limits (step 1)

- Temporary AWS credentials (`ASIA…`) expire: if they do mid-run, Terraform fails; run
  `studio creds set` again and retry with `studio apply ID` / `studio destroy ID`.
- The security group allows SSH only from the public IP of the machine running Terraform
  (`icanhazip.com` in harvester-cloud). Fine locally; it will matter when runs move to Kubernetes.
- No TTL / auto-destroy yet.
- Code layout: `src/ep_studio/` - `engine.py` (lifecycle), `crypto.py`, `storage.py`, `db.py`,
  `source.py`, `runner.py`, `cli.py`.
