# Storage lifecycle: what is saved, when

This page follows one deployment step by step and shows what the Studio keeps on disk at each
moment: in the encrypted **storage** and in the temporary plaintext folders.

The examples come from real runs (file sizes in bytes, `<prefix>` stands for the tfvars `prefix`).

## The three places

| Path (under `~/.ep-studio/`) | Content | Encrypted | Lifetime |
|---|---|---|---|
| `storage/local/<id>/` | tfvars, workdir archive, logs | **yes** | until the deployment is destroyed (logs: kept) |
| `runs/<id>/` | the Terraform workdir | no | **only while Terraform runs** |
| `live-logs/<id>-<run>.log` | the log of the running operation | no | **only while Terraform runs** |

`storage/local/` is the folder used by the CLI and the local web UI; on Kubernetes the same layout lives in
an S3 bucket on Garage (`EP_STUDIO_S3_*`), under `EP_STUDIO_S3_PREFIX` if set. There, `runs/` and
`live-logs/` are in the volume of the run's Kubernetes Job (deleted once the run is saved), and the
Studio follows the live log through encrypted pieces the Job writes to Postgres (`log_chunks`, deleted
at the end of the run). See [kubernetes.md](kubernetes.md#terraform-in-jobs).
`<id>` is the deployment id (e.g. `hc-cec062e2`), `<run>` is a global run number.

## Step by step

### 1. `studio deploy`: the deployment is registered

Before Terraform starts, the only thing that exists is your tfvars, so it is saved right away:

```
storage/local/hc-cec062e2/
└── terraform.tfvars.enc            159
```

The deployment gets its own random data key, stored in the DB encrypted with the master key. That
key encrypts everything below.

### 2. Terraform running (`applying`)

Storage does not change. The work happens in plaintext, outside storage:

```
runs/hc-cec062e2/                   (plaintext workdir)
live-logs/hc-cec062e2-7.log         (plaintext log, readable with `studio logs`)
storage/local/hc-cec062e2/
└── terraform.tfvars.enc            159
```

What the workdir looks like during the real apply (file names only):

```
runs/hc-cec062e2/
├── modules/                                    harvester-cloud modules (main @ commit)
└── projects/aws/
    ├── .terraform/                             provider links  -> NOT archived
    ├── .terraform.lock.hcl
    ├── .terraform.tfstate.lock.info            Terraform's own lock, only while running
    ├── main.tf, variables.tf, outputs.tf, providers.tf, ...
    ├── terraform.tfvars                        decrypted copy of your tfvars
    ├── terraform.tfstate                       the state
    ├── <prefix>-ssh_private_key.pem            generated SSH key (needed by destroy)
    ├── <prefix>-ssh_public_key.pem
    ├── create_cloud_config.yaml, join_cloud_config.yaml,
    ├── default.ipxe, sles_startup_script.sh, harvester_startup_script.sh
    └── opensuse-leap-16-0-harv-cloud-image.x86_64.vhd    temporary, see "Large archives" below
```

At the end of a successful apply the kubeconfig `<prefix>_kube_config.yml` is written here too.

### 3. End of the apply: the whole workdir is saved

As soon as Terraform exits (**success, error or Ctrl-C alike**):

1. the whole workdir is packed into a `tar.gz`, without `.terraform/`;
2. it is encrypted and written to storage as `workdir.tar.gz.enc`;
3. the log is encrypted and written as `logs/<run>.log.enc`;
4. only then the plaintext `runs/<id>/` and `live-logs/` files are deleted.

```
runs/                               (empty)
live-logs/                          (empty)
storage/local/hc-426d1b81/
├── terraform.tfvars.enc
├── workdir.tar.gz.enc              131831      state, keys, kubeconfig, scripts, source
└── logs/
    └── 5.log.enc                   107254      apply log
```

This is the state of an `active` deployment. `studio show`, `studio kubeconfig` and `studio logs` read
from these encrypted files; nothing is left in plaintext.

### 4. Any later operation (`apply` retry, `destroy`)

1. `workdir.tar.gz.enc` is decrypted and extracted into `runs/<id>/`;
2. Terraform runs there;
3. the workdir is archived again, **overwriting** `workdir.tar.gz.enc`, and a new
   `logs/<run>.log.enc` is added.

So the archive always holds the latest state, and destroy always runs with the same harvester-cloud
code that created the resources.

### 5. After a successful destroy

Nothing is left in the cloud, so the archive and the tfvars are deleted. Only the logs remain:

```
storage/local/hc-426d1b81/
└── logs/
    ├── 5.log.enc                   107254      apply
    └── 6.log.enc                    90195      destroy
```

The same happens for deployments whose apply failed before creating anything, then destroyed:

```
storage/local/hc-557ee61d/
└── logs/
    ├── 3.log.enc                    29777      apply (failed: invalid AWS token)
    └── 4.log.enc                     1692      destroy ("No changes")
```

If the destroy **fails**, the workdir is archived again (status `destroy_failed`) and nothing is
deleted: you can fix the problem and run `studio destroy <id>` again.

## Summary

| Status | `terraform.tfvars.enc` | `workdir.tar.gz.enc` | `logs/` | `runs/<id>/` |
|---|---|---|---|---|
| `pending` | yes | - | - | - |
| `applying` / `destroying` | yes | previous version (if any) | previous runs | **plaintext, in use** |
| `active` | yes | yes | yes | - |
| `failed` / `interrupted` / `destroy_failed` | yes | yes (partial state) | yes | - |
| `destroyed` | - | - | yes | - |

## The kubeconfig: created once, extracted on demand

The Harvester kubeconfig is **not** generated by `studio kubeconfig`. Its life:

1. **Created by harvester-cloud during the apply.** At the very end, Terraform reads it from the
   Harvester node over SSH (`ssh_resource.retrieve_kubeconfig`) and writes it into the workdir as
   `<prefix>_kube_config.yml` (`local_file.kube_config_yaml`). These are the last lines of the apply
   log before `Apply complete!`.
2. **Saved encrypted by the Studio**, together with the rest of the workdir, inside
   `workdir.tar.gz.enc`. The plaintext copy is deleted with `runs/<id>/`.
3. **Extracted on demand** by:

   ```bash
   studio kubeconfig <id>                                  # -> ./<prefix>-kubeconfig.yml
   studio kubeconfig <id> -o ~/labs/demo-kubeconfig.yml    # custom path, name must end with -kubeconfig.yml
   ```

   The Studio decrypts the archive in memory, takes only that file and writes it with mode 0600
   (`--force` to overwrite an existing file). It does not contact the cluster and does not
   regenerate anything: run it as many times as you want, you always get the same file.

Naming convention: the exported file is always `<name>-kubeconfig.yml` (CLI and UI download), so
the single `.gitignore` rule `*-kubeconfig.yml` keeps every copy out of git. The name inside the
workdir, `<prefix>_kube_config.yml`, is harvester-cloud's own and is ignored too.

Why: the kubeconfig gives **cluster-admin** access. This way it stays encrypted at rest, and the only
plaintext copy is the one you asked for, where you asked for it. It is your responsibility to keep
that copy private and delete it after the destroy (`rm <prefix>-kubeconfig.yml`): once the deployment is
destroyed the file is useless, and `studio kubeconfig` no longer works because the archive is gone.

A failed apply that stopped before the last step has no kubeconfig yet: `studio kubeconfig` then
answers `no kubeconfig found for deployment <id> (did the apply complete?)`.

The future web UI will do exactly the same extraction behind a "Download kubeconfig" button.

## If the process dies

If the Studio is killed while Terraform runs (power loss, `kill -9`), `runs/<id>/` stays on disk: it
holds the only copy of the newest state. The next `studio` command (or `studio recover`) archives it
into storage, deletes the plaintext copy and marks the deployment `interrupted`.

On Kubernetes the same holds for the Job's pod: its volume is kept, and the Job's next pod (or a
recovery Job started by the Studio) archives what is there and marks the deployment `interrupted`.

## Large archives

harvester-cloud downloads the openSUSE image (`*.vhd`, a few hundred MB: the real workdir was
**466 MB** at that point) into the workdir, uploads it to S3 and deletes it later in the same apply
(`null_resource.cleanup_certified_vhd`). After a normal apply the archive is small (~130 KB).

If an apply is interrupted between the download and the cleanup, the image ends up in the archive,
which can then be hundreds of MB. It still works, it is just slower and bigger. It cannot simply be
excluded: a retried apply may still need the file to upload it to S3.

## What is never in storage

- `master.key`: next to the DB, not in storage (see the README).
- AWS credentials: encrypted in the DB (`studio.db`), not in storage, one set per user.
- Web login sessions: in the DB, only as a SHA-256 hash of the cookie. No GitHub token is stored.
- `.terraform/` provider binaries: shared cache in `~/.ep-studio/cache/terraform-plugins`.
