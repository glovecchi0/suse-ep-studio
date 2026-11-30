# Getting started: your first Harvester lab on AWS

A walkthrough of the `studio` CLI (step 1 of SUSE EP Studio), from an empty machine to a running
Harvester cluster on AWS and back to zero.

All the outputs below come from a **real run** (harvester-cloud `main` @ `92d63d5`, region
`eu-central-1`, 1 node, on-demand). Only these values were anonymised:

| Real value | Shown as |
|---|---|
| resource prefix | `demo-lab` |
| public IP | `203.0.113.10` (documentation range) |
| AWS account / SSO identity | `123456789012` / `user@example.com` |

> **Tip: one command, any terminal tab.** Every command below starts with
> `cd ~/suse/suse-ep-studio && .venv/bin/studio ...`, so it works in any new shell without
> activating the venv or exporting variables. If you prefer, run `source .venv/bin/activate` once
> in a tab and then just type `studio ...` in that same tab.

## 0. Prerequisites (once)

- Python ≥ 3.12, Terraform, git; the `aws` CLI is optional but recommended (credential check).
- An AWS account you can reach through the AWS access portal (SSO).
- A harvester-cloud AWS tfvars, started from
  [`projects/aws/terraform.tfvars.example`](https://github.com/rancher/harvester-cloud/blob/main/projects/aws/terraform.tfvars.example).
  In this guide it lives at `~/suse/harvester-cloud/projects/aws/terraform.tfvars`.

```bash
cd ~/suse/suse-ep-studio && python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'
```

## 1. Initialise the Studio (once)

```bash
cd ~/suse/suse-ep-studio && .venv/bin/studio init
```

```
Studio home: /Users/you/.ep-studio
Master key created at /Users/you/.ep-studio/master.key (mode 0600). Back it up: without it nothing can be decrypted.
```

Back up `~/.ep-studio/master.key` (e.g. in your password manager). Without it the saved workdirs
cannot be decrypted, and a running lab can no longer be destroyed by the Studio.

## 2. Store your AWS credentials

SSO credentials are temporary (`ASIA…` keys + a long session token). Load them through environment
variables: the interactive prompt cannot take tokens longer than 1024 characters on macOS.

Type this **directly in one terminal tab** (the exports and the command must run in the same shell):

1. In the AWS access portal pick your account/role → *Access keys* → *Set AWS environment variables*
   (macOS/Linux), copy the three `export AWS_...` lines and paste them in the terminal.
2. Then:

```bash
cd ~/suse/suse-ep-studio && .venv/bin/studio creds set --from-env && unset AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY AWS_SESSION_TOKEN
```

```
verified: arn:aws:sts::123456789012:assumed-role/AWSReservedSSO_AWSAdministratorAccess_xxxxxxxxxxxx/user@example.com
Saved.
Tip: run 'unset AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY AWS_SESSION_TOKEN' to clear them from this shell.
```

The credentials are checked with AWS STS **before** being saved (encrypted). They are stored on disk,
so every terminal tab can use them. Repeat this step only when the token expires.

```bash
cd ~/suse/suse-ep-studio && .venv/bin/studio creds status
```

```
AWS credentials: configured (updated 2026-11-26T15:52:31+00:00)
AWS check:       valid (arn:aws:sts::123456789012:assumed-role/AWSReservedSSO_AWSAdministratorAccess_xxxxxxxxxxxx/user@example.com)
```

`AWS check` asks AWS whether the credentials work **now**. When the SSO token expires it says
`REJECTED`: repeat the step above. Deploy, apply and destroy do the same check before starting
Terraform, so expired credentials stop them in a second instead of halfway through.

## 3. Check your tfvars

```bash
grep -E '^(prefix|region|harvester_node_count|spot_instance)' ~/suse/harvester-cloud/projects/aws/terraform.tfvars
```

```
prefix               = "demo-lab"
region               = "eu-central-1"
spot_instance        = false
harvester_node_count = 1
```

Rules enforced by the Studio:

- `ssh_private_key_path` / `ssh_public_key_path` must be `null` (or absent);
- `prefix` + `region` must not be used by another of your live deployments;
- change `harvester_password` / `harvester_first_node_token` from the example values;
- no AWS keys in the tfvars.

## 4. Deploy

```bash
cd ~/suse/suse-ep-studio && .venv/bin/studio deploy --tfvars ~/suse/harvester-cloud/projects/aws/terraform.tfvars --name test1
```

The first line gives you the deployment **id**, write it down:

```
Deployment hc-426d1b81 created (auto-destroy at 2026-11-27T16:53:07+00:00, in 1d 0h; 'studio extend hc-426d1b81 --ttl 24h' to keep it longer), running terraform apply...
$ terraform init -no-color
...
```

The real run took **~25 minutes**. Where the time goes:

| Step (from the log) | Duration |
|---|---|
| network, key pair, IAM role, S3 bucket | seconds |
| `aws_s3_object.vhd` (upload of the openSUSE image) | ~50 s |
| `aws_ebs_snapshot_import.opensuse_snapshot` | ~7 min 45 s |
| `null_resource.startup_configuration` (host setup) | ~4 min 30 s |
| `null_resource.harvester_node_startup` (nested Harvester bootstrap) | ~10 min |

During the last step the log keeps printing `Waiting for https://<ip>/ping - response: pong`: that is
normal. The end looks like this:

```
Apply complete! Resources: 37 added, 0 changed, 0 destroyed.

Outputs:

first_instance_private_ip = "10.0.0.87"
first_instance_public_ip = "203.0.113.10"
harvester_url = "https://demo-lab.203.0.113.10.sslip.io"
longhorn_url = "https://demo-lab.203.0.113.10.sslip.io/dashboard/c/local/longhorn"

Deployment hc-426d1b81: active
Run 'studio show hc-426d1b81' for URLs and 'studio kubeconfig hc-426d1b81' for the kubeconfig.
```

You can close the terminal tab only **after** this point. To follow a run from another tab:

```bash
cd ~/suse/suse-ep-studio && .venv/bin/studio logs hc-426d1b81 | tail -20
```

## 5. Use the lab

```bash
cd ~/suse/suse-ep-studio && .venv/bin/studio list
```

```
ID           NAME                 STATUS          REGION       CREATED
hc-426d1b81  test1                active          eu-central-1 2026-11-26T16:53:07+00:00
```

```bash
cd ~/suse/suse-ep-studio && .venv/bin/studio show hc-426d1b81
```

```
id             hc-426d1b81
name           test1
status         active
prefix         demo-lab
region         eu-central-1
source_ref     main
source_commit  92d63d5479fd21a606775363bd5ee6394618c185
created_at     2026-11-26T16:53:07+00:00
updated_at     2026-11-26T17:17:52+00:00
last_error     -

Outputs:
  first_instance_private_ip    10.0.0.87
  first_instance_public_ip     203.0.113.10
  harvester_url                https://demo-lab.203.0.113.10.sslip.io
  longhorn_url                 https://demo-lab.203.0.113.10.sslip.io/dashboard/c/local/longhorn

Runs:
  #5    apply    succeeded  2026-11-26T16:53:07+00:00 -> 2026-11-26T17:17:52+00:00
```

- Open `harvester_url` in a browser (self-signed certificate: accept the warning) and log in with the
  `harvester_password` from your tfvars.
- Get the kubeconfig. harvester-cloud created it during the apply and the Studio keeps it encrypted
  in the deployment archive; this command **extracts** a copy (mode 0600, `--force` to overwrite).
  Nothing is regenerated and the cluster is not contacted. Details in
  [storage-lifecycle.md](storage-lifecycle.md#the-kubeconfig-created-once-extracted-on-demand).
  The file is always named `<name>-kubeconfig.yml` (see the
  [naming convention](../README.md#kubeconfig-naming-convention)):

```bash
cd ~/suse/suse-ep-studio && .venv/bin/studio kubeconfig hc-426d1b81 -o ~/test1-kubeconfig.yml
```

```
Kubeconfig written to /Users/you/test1-kubeconfig.yml (mode 0600). Use: export KUBECONFIG=/Users/you/test1-kubeconfig.yml
```

  Without `-o` it is written to the current folder as `demo-lab-kubeconfig.yml` (`<prefix>-kubeconfig.yml`).
  A name not ending with `-kubeconfig.yml` is refused.

- Use it, for a single command or for the whole shell:

```bash
KUBECONFIG=~/test1-kubeconfig.yml kubectl get nodes
```

```bash
export KUBECONFIG=~/test1-kubeconfig.yml
```

The file gives cluster-admin access: do not commit or share it, and delete it after the destroy.

Run numbers (`#5`) are global across all deployments, so they do not start from 1 for each lab.

## 6. Destroy

On-demand instances cost money every hour: destroy the lab as soon as you are done.

If you forget, the Studio destroys it for you when its **TTL** ends: **24 hours** after the deploy by
default. Need the lab longer? Deploy it with a longer TTL (`--ttl 3d`) or extend it
(`studio extend hc-426d1b81 --ttl 24h`). The automatic destroy runs when you run `studio reap` (by hand or from
cron), or while `studio web` **with GitHub login** is running on the same `~/.ep-studio`, and needs valid AWS credentials at that moment (see
[Auto-destroy](../README.md#auto-destroy-ttl)).

```bash
cd ~/suse/suse-ep-studio && .venv/bin/studio destroy hc-426d1b81
```

The CLI asks you to type the id again, then rebuilds the workdir from the encrypted archive and runs
`terraform destroy`; it ends with `Deployment hc-426d1b81: destroyed`. After a successful destroy the
encrypted archive is deleted (logs are kept). Finally, check the AWS
console (region of your tfvars) for anything left with your prefix: EC2, EBS volumes and snapshots,
VPC, security groups, key pairs, S3 bucket `opensuse-vhd-<prefix>`, IAM role `<prefix>-vmimport`.

```bash
cd ~/suse/suse-ep-studio && .venv/bin/studio list --all
```

## What is on disk during and after a run

| Path | During `terraform` | After |
|---|---|---|
| `~/.ep-studio/runs/<id>/` (plaintext workdir) | present | **removed** |
| `~/.ep-studio/live-logs/` (plaintext log) | present | **removed** |
| `~/.ep-studio/storage/local/<id>/workdir.tar.gz.enc` | previous version | saved (≈130 KB in the real run) |
| `~/.ep-studio/storage/local/<id>/logs/<run>.log.enc` | - | saved |
| `~/.ep-studio/cache/` (harvester-cloud clone, providers) | used | kept |

## Troubleshooting (all seen during the first real tests)

| Symptom | Cause | Fix |
|---|---|---|
| `AWS credentials rejected, probably expired` (deploy / apply / destroy stop immediately) | the SSO session expired | `creds set --from-env` (step 2), then run the same command again |
| `InvalidClientTokenId: The security token included in the request is invalid` during apply | session token missing or truncated, or it expired during the run | `creds set --from-env` (step 2), then `studio apply <id>` |
| `creds set` seems frozen | input is invisible on purpose | paste and press Enter; for SSO keys use `--from-env` |
| `error: AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY are not set in this shell` | the exports were run in a different tab | paste the exports and run `creds set --from-env` in the same tab |
| `bash: studio: command not found` | new tab without the venv | use `.venv/bin/studio` as in this guide |
| `bash: syntax error near unexpected token 'newline'` | `<id>` typed literally | replace it with the real id, e.g. `hc-426d1b81` |
| `deployment hc-… already uses prefix … in region …` | an older deployment with that prefix is not destroyed yet | `studio apply <old-id>` to resume it, or `studio destroy <old-id>` first |
| `the file name must end with '-kubeconfig.yml'` | `studio kubeconfig -o` with another name | use a name like `mylab-kubeconfig.yml`, or omit `-o` |
| status `failed` / `interrupted` | Terraform error, Ctrl-C or crash: the workdir is saved anyway | `studio logs <id>`, then `studio apply <id>` or `studio destroy <id>` |
| status `destroy_failed` | e.g. AWS dependency error | `studio logs <id>`, fix, run `studio destroy <id>` again |

See the [README](../README.md) for the full command reference, statuses and environment variables.
