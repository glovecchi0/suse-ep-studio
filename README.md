# SUSE EP Studio

Web UI, API and CLI to deploy and destroy
[harvester-cloud](https://github.com/rancher/harvester-cloud) labs without touching Terraform.

**Current stage: step 4, Kubernetes.** Scope: AWS only, `projects/aws` of harvester-cloud,
always from the **`main` branch** of the upstream GitHub repo. Real labs come from the web UI with
GitHub login (one workspace per user, admins) or from the CLI (local, single user). The web UI
without login is **only a demo**: nothing real is created (see [Login](#login-github)).

**New here?** Follow [docs/getting-started.md](docs/getting-started.md): a full walkthrough with the
outputs of a real run. What is stored, and when, is explained in
[docs/storage-lifecycle.md](docs/storage-lifecycle.md). **Contributing?** Start from
[docs/repository-structure.md](docs/repository-structure.md): a map of the code, and
[docs/testing.md](docs/testing.md): what the automated tests check and why. **Container image**: [docs/container-image.md](docs/container-image.md). **On Kubernetes**
(with GitHub login): [docs/kubernetes.md](docs/kubernetes.md).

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
# AWS credentials: the access key of a technical IAM user (recommended, see docs/aws-identity.md)
# or the "export AWS_..." lines from the AWS access portal (they expire within hours), then
studio creds set --from-env
unset AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY AWS_SESSION_TOKEN
```

```bash
# a lab
studio deploy --tfvars ./lab.tfvars --name test1     # destroyed automatically after 24h
studio deploy --tfvars ./lab.tfvars --ttl 3d         # need it longer? set a longer TTL
studio show <id>
studio kubeconfig <id>          # writes ./<prefix>-kubeconfig.yml
studio extend <id> --ttl 24h    # postpone the automatic destroy
studio destroy <id>
```

`<id>` is a placeholder: replace it with the real id (e.g. `hc-1f97b45b`), without `< >`.

### Environment variables

Nothing needs to be exported for normal use: the defaults are right.

| Variable | Default | When to set it |
|---|---|---|
| `EP_STUDIO_HOME` | `~/.ep-studio` | to keep Studio data somewhere else (e.g. a second, separate environment) |
| `EP_STUDIO_TERRAFORM_BIN` | `terraform` | if `terraform` is not in your `PATH`, or to use a specific version |
| `EP_STUDIO_MASTER_KEY` | (unset) | base64 master key instead of `master.key`, which is then not created. Meant for Kubernetes (from a Secret, see [kubernetes.md](docs/kubernetes.md#master-key)). The Studio refuses to start with a key that is not the one its data was encrypted with |
| `EP_STUDIO_GITHUB_CLIENT_ID`, `EP_STUDIO_GITHUB_CLIENT_SECRET`, `EP_STUDIO_GITHUB_ORG` | (unset) | turn on the GitHub login of the web UI (all three together, see [Login](#login-github)) |
| `EP_STUDIO_GITHUB_TEAM`, `EP_STUDIO_GITHUB_ADMIN_TEAM` | `studio-users`, `studio-admins` | the teams of that org whose members may log in, as users or as admins |
| `EP_STUDIO_EGRESS_IP` | (unset: asked to `icanhazip.com`) | the public IP AWS sees for this Studio, if the lookup gives a wrong one (see [Lab firewall](#lab-firewall-allowed-ips)) |
| `EP_STUDIO_DATABASE_URL` | (unset: SQLite `studio.db`) | Postgres (`postgresql://user:password@host/db`) instead of SQLite. Meant for Kubernetes |
| `EP_STUDIO_S3_ENDPOINT`, `EP_STUDIO_S3_BUCKET`, `EP_STUDIO_S3_ACCESS_KEY_ID`, `EP_STUDIO_S3_SECRET_ACCESS_KEY` | (unset: the `storage/` folder) | an S3 bucket (Garage) for the encrypted archives and logs, instead of the folder. Meant for Kubernetes; `EP_STUDIO_S3_REGION` (default `garage`) and `EP_STUDIO_S3_PREFIX` (default none) are optional. These keys are used only for this bucket, never for the labs |
| `EP_STUDIO_RUNNER` | `local` | `kubernetes`: every apply/destroy in a Kubernetes Job of its own (needs Postgres and S3); see [docs/kubernetes.md](docs/kubernetes.md#terraform-in-jobs). `EP_STUDIO_JOB_STORAGE_CLASS` and `EP_STUDIO_JOB_VOLUME_SIZE` (default `5Gi`) set the Jobs' volume; `EP_STUDIO_JOB_IMAGE` (default: the Studio pod's own image) and `EP_STUDIO_NAMESPACE` (default: the pod's own) are rarely needed |
| `EP_STUDIO_VMIMPORT_BOUNDARY` | `ep-studio-vmimport-boundary` | with an IAM user's key (not with SSO keys), the IAM policy that caps the VM Import role of every lab (each user of such a key creates it once, see [docs/aws-identity.md](docs/aws-identity.md#the-limit-of-the-vm-import-role-ep-studio-vmimport-boundaryjson)); empty: no boundary, the role is created as harvester-cloud does |
| `EP_STUDIO_PUBLIC_URL` | (unset) | the Studio's external URL (e.g. `https://studio.example.com`) when it runs behind a proxy |
| `EP_STUDIO_DEMO_HOME` | `~/.ep-studio-dev` | data folder of the web demo (`studio web` without GitHub login); never the same as `EP_STUDIO_HOME` |
| `FAKE_TF_DELAY` | `3` in the demo | seconds per step of the demo's fake Terraform: `1` for faster demos |
| `EP_STUDIO_REAPER_INTERVAL` | `60` | seconds between two TTL checks of `studio web`; `0` disables automatic destroys (see [Auto-destroy](#auto-destroy-ttl)) |
| `EP_STUDIO_SOURCE` | `https://github.com/rancher/harvester-cloud.git` | **tests only**: a local folder with `modules/` and `projects/`. Do not set it for real labs |

```bash
# example: separate data folder for an experiment
export EP_STUDIO_HOME=~/.ep-studio-experiment
studio init
```

```bash
# back to defaults
unset EP_STUDIO_HOME EP_STUDIO_TERRAFORM_BIN EP_STUDIO_MASTER_KEY EP_STUDIO_SOURCE EP_STUDIO_PUBLIC_URL
unset EP_STUDIO_GITHUB_CLIENT_ID EP_STUDIO_GITHUB_CLIENT_SECRET EP_STUDIO_GITHUB_ORG
```

## Web UI

```bash
studio web                     # without GitHub settings: DEMO on http://127.0.0.1:8080 (fake terraform, no AWS, no costs, ~/.ep-studio-dev)
```

```bash
scripts/dev-ui.sh              # the same DEMO, with a fake GitHub login (users alice, bob; admin carol)
```

With the GitHub settings, `studio web` is the real thing: see [Login](#login-github).

Server-rendered pages (FastAPI + Jinja2 + [HTMX](https://htmx.org), styled with
[Pico CSS](https://picocss.com)): everything is Python, no Node.js. Three sections:

| Section | What you do there |
|---|---|
| **Cloud credentials** | paste an access key (env-variables or credentials-file format); it is verified with STS and stored encrypted. Recommends a **technical IAM user** in your own AWS account (does not expire, minimal policy and the VM Import role's boundary downloadable from the page, see [docs/aws-identity.md](docs/aws-identity.md)) over the SSO keys of the AWS access portal, and warns when the saved keys are temporary |
| **Instances** | list of your labs (admins: tick *all users* to also see everybody's, read only, with an *Owner* column) (auto-refresh) with the time left before the automatic destroy and a **+24h** button; each lab page has the TTL with **Extend**, URLs, generated node password (user `rancher`: SSH and VM console; the Harvester UI admin password is chosen at the first login), kubeconfig download, Destroy (type the id to confirm), Retry after a failure, the live Terraform log and the run history |
| **Create** | only 4 inputs (`prefix`, `region`, `spot_instance`, `harvester_node_count`) plus **Auto-destroy after** (default 24h, see [Auto-destroy](#auto-destroy-ttl)) and the optional **Allowed IPs** (see [Lab firewall](#lab-firewall-allowed-ips)); after submit the same page shows the deploy live |

The nodes' password (`harvester_password`, user `rancher`) and the join token are generated per lab (never the public
example values). The Harvester UI has its own admin password, chosen at the first login: do it as soon as
the lab is active, since its URL is open to everybody.
htmx and Pico CSS are loaded from the jsDelivr CDN, so the browser needs internet access (it needs
it anyway to reach AWS and the lab).

The same features are available as a JSON API (interactive docs at <http://127.0.0.1:8080/docs>). With
the login on, the API uses the same session cookie as the pages: without it every endpoint answers
`401`. API tokens for scripts are not there yet.

| Endpoint | Purpose |
|---|---|
| `GET/PUT /api/credentials` | status / save AWS credentials (paste the portal block in `text`); `kind`: `temporary` or `long-lived`; `GET ?check=true` also asks AWS whether they work now (`state`: `valid`, `rejected`, `unchecked`, `missing`) |
| `GET /api/options` | regions, node counts, prefix rule, defaults |
| `GET/POST /api/deployments` | list your labs (`?scope=all`: everybody's, admins only, with `owner`) / create a lab (returns 202, apply runs in background); `ttl` in the body (default `24h`), `allowed_ips` (list, optional) |
| `POST /api/deployments/{id}/extend` | postpone the automatic destroy: `{"ttl": "24h"}` |
| `GET /api/deployments/{id}` | status, outputs, runs |
| `POST /api/deployments/{id}/apply`, `/destroy` | retry / destroy (202, background) |
| `PUT /api/deployments/{id}/allowed-ips` | change the firewall of a running lab: `{"allowed_ips": [...]}` (202, background, see [Lab firewall](#lab-firewall-allowed-ips)) |
| `GET /api/deployments/{id}/logs[/stream]` | full log / live log (Server-Sent Events) |
| `GET /api/deployments/{id}/kubeconfig`, `/secrets` | kubeconfig download, node password (owner only) |

## Login (GitHub)

`studio web` has two modes: the real one needs the GitHub login, everything else is a demo.

| Mode | How | What it does |
|---|---|---|
| **Demo** | `studio web` with no `EP_STUDIO_GITHUB_*` variable set (no login), or `scripts/dev-ui.sh` (fake GitHub login: `alice`, `bob` users, `carol` admin, `mallory` refused) | **nothing real**: always the fake Terraform shipped with the Studio (whatever `EP_STUDIO_TERRAFORM_BIN` says), no AWS call, any text accepted as credentials, its own data folder `~/.ep-studio-dev` (never your real labs). A banner on every page says so. Localhost only |
| **GitHub** | the 3 variables `EP_STUDIO_GITHUB_CLIENT_ID`, `_CLIENT_SECRET`, `_ORG` set | real labs on AWS; every page and endpoint needs a login with GitHub. Half a configuration is an error, never a silent demo or "open to everybody" |

The CLI is never a demo: `studio deploy` and the other commands always work for real, on
`~/.ep-studio`.

**Setup and first login, step by step: [docs/github-login.md](docs/github-login.md)** (organisation,
teams, OAuth App, commands, troubleshooting).

**Who may log in**: the members of two teams of one GitHub organisation, read **at login time**:

| Team (default name) | Role |
|---|---|
| `studio-users` (`EP_STUDIO_GITHUB_TEAM`) | their own labs and AWS credentials, nothing else; other users' labs answer "not found" |
| `studio-admins` (`EP_STUDIO_GITHUB_ADMIN_TEAM`) | their own labs like a user, plus **read-only** view of every lab: status, log, run history and the owner's GitHub account (linked, to contact them) |

Admins **cannot** destroy, extend or retry another user's lab, nor see its node password or
kubeconfig: a lab runs in its owner's AWS account with the owner's credentials, so only the owner acts
on it. The only thing acting on every lab is the [TTL](#auto-destroy-ttl), a rule each user accepts
when creating the lab, with their own credentials. AWS credentials are per user and never shown to
anybody, admins included. Every run records who started it (*By* column: the owner or `ttl-reaper`).

**Sessions**: after the login the Studio keeps nothing from GitHub (the token is used once, then
revoked). The session is a random value in an `HttpOnly` cookie, stored only as a hash, valid
**12 hours**; then you log in again (one click while GitHub remembers you). Removing someone from
the teams takes effect at their next login; to cut them off at once:

```bash
studio sessions                      # who is logged in
studio sessions --revoke <login>     # log one GitHub user out
studio sessions --all                # log everybody out
```

**On another address than localhost** (`--host`): only with the login on, and use HTTPS (a reverse
proxy, later the Kubernetes ingress) with `EP_STUDIO_PUBLIC_URL=https://...`, otherwise cookies travel
in clear (the Studio prints a warning). Requests that change something (POST, PUT, DELETE) coming
from a page of another site are refused in every mode.

**The CLI does not log in**: it is the local tool of whoever has the machine (and its `master.key`),
works as the `local` user and does not see the labs of GitHub users. Exceptions, because they are
upkeep, not user actions: `studio reap` handles the expired labs of every user, `studio sessions`
manages web logins.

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
| `studio creds status` | whether credentials are configured, when they were set, whether they are temporary or an IAM user key that does not expire, and whether **AWS accepts them now** (never the values). Exit code 1 if AWS rejects them |

### Lifecycle

| Command | What it does |
|---|---|
| `studio deploy --tfvars FILE [--name NAME] [--ttl 24h]` | creates a **new** deployment (new id) and runs `init` + `apply` with live logs. Destroyed automatically after `--ttl` (default `24h`) |
| `studio extend ID [--ttl 24h]` | postpones the automatic destroy by `--ttl` (from now if already expired) |
| `studio reap [-v]` | destroys **now** the labs whose TTL has expired, of every user (`studio web` does it every minute; use this without the web UI, e.g. from cron) |
| `studio apply ID` | re-runs `init` + `apply` on an **existing** deployment (after an error, Ctrl-C, `interrupted`) |
| `studio allowed-ips ID [IP ...]` | changes the allowed IPs of an `active` lab (only its firewall, in seconds); no IP = harvester-cloud's default. See [Lab firewall](#lab-firewall-allowed-ips) |
| `studio destroy ID [--yes]` | `destroy` from the saved workdir; without `--yes` asks you to type the id. On success the archive is deleted |
| `studio recover` | saves workdirs left by a crash and releases stale locks (also runs automatically on every command) |
| `studio sessions [--revoke LOGIN \| --all]` | web UI logins: list them, log one GitHub user or everybody out (see [Login](#login-github)) |

### Inspection

| Command | What it does |
|---|---|
| `studio list [--all]` | your deployments, with the time left before the automatic destroy (`EXPIRES IN`); `--all` includes `destroyed` ones |
| `studio show ID` | status, prefix, region, commit, last error, outputs (sensitive ones masked), runs |
| `studio logs ID [--run N]` | full log of the latest run, or of run N (numbers in `show`) |
| `studio kubeconfig ID [-o NAME-kubeconfig.yml] [--force]` | **extracts** the Harvester kubeconfig (created by harvester-cloud during the apply, stored encrypted in the archive) to `./<prefix>-kubeconfig.yml`, or to `-o`, whose name **must end with `-kubeconfig.yml`** (mode 0600); `--force` overwrites. See [kubeconfig naming](#kubeconfig-naming-convention) and [storage-lifecycle](docs/storage-lifecycle.md#the-kubeconfig-created-once-extracted-on-demand) |
| `studio --help`, `studio <command> --help` | help |

### Deployment statuses

| Status | Meaning | Next |
|---|---|---|
| `pending` | created, never applied | `apply`, or `destroy` (instant) |
| `applying` / `destroying` | Terraform running | `logs`, `show` |
| `updating` | the lab's firewall is changing (allowed IPs); the lab keeps running | `logs`, `show`; back to `active` when done |
| `active` | lab ready | `show`, `kubeconfig`, `destroy`, `apply` (re-apply) |
| `failed` | apply failed or interrupted (workdir saved) | `logs`, then `apply` or `destroy` |
| `destroy_failed` | destroy failed (archive kept) | `logs`, then `destroy` again |
| `interrupted` | process died, workdir recovered | `apply` or `destroy` |
| `destroyed` | everything removed, archive included | visible only with `list --all` |

### Kubeconfig naming convention

Every kubeconfig the Studio hands out is named **`<name>-kubeconfig.yml`**:

- `studio kubeconfig <id>` → `./<prefix>-kubeconfig.yml`;
- `studio kubeconfig <id> -o ~/labs/demo-kubeconfig.yml` → any path, but the name must end with
  `-kubeconfig.yml` (otherwise the command refuses);
- the web UI download → `<prefix>-kubeconfig.yml`.

A kubeconfig gives cluster-admin access, so the convention exists to make one `.gitignore` rule
(`*-kubeconfig.yml`) enough to keep them out of any repository. Still, prefer keeping them outside
repositories and delete them after the destroy.

### tfvars rules

Start from the upstream example
([`projects/aws/terraform.tfvars.example`](https://github.com/rancher/harvester-cloud/blob/main/projects/aws/terraform.tfvars.example)).
Keep it outside git (`*.tfvars` is ignored).

- change `harvester_password` and `harvester_first_node_token` from the example values;
- `ssh_private_key_path` / `ssh_public_key_path` must stay `null` (the key must live in the workdir);
- `prefix` + `region` must be unique among your live deployments (AWS names would collide). When a lab is
  created, the Studio also asks AWS whether the names harvester-cloud gives after the prefix are free:
  the S3 bucket `opensuse-vhd-<prefix>` (global across all AWS accounts), the IAM role `<prefix>-vmimport`
  (the whole account), the key pair `<prefix>-key` and the AMI `<prefix>-opensuse-harv-ami` (the region).
  A taken name stops the creation right away, instead of failing the apply minutes later; this also
  catches labs of colleagues on the same account, labs made outside the Studio and leftovers;
- no AWS credentials in the tfvars: they come from `studio creds set`;
- `public_ip_source_addresses` (optional): who else may reach the lab, see [Lab firewall](#lab-firewall-allowed-ips).

## Auto-destroy (TTL)

A lab nobody remembers keeps costing money. So every lab has a **time to live (TTL)**: when it is
over, the Studio destroys the lab automatically, exactly like `studio destroy`.

- **Default: 24 hours**, counted from when the lab is created (the deploy itself takes ~25 minutes).
- **Need a lab for longer? Set a longer TTL** when you create it: `studio deploy --ttl 3d`, or pick it
  in *Auto-destroy after* on the Create page (4h, 8h, 24h, 3d, 7d). The CLI and the API accept any
  value as a number plus `m`, `h` or `d` (`90m`, `12h`, `10d`), up to **30 days**.
- **Extend** at any time: `studio extend <id> --ttl 24h`, the **+24h** button in the list, or
  *Extend* on the lab page. The time is added to the current expiry (to now if it already expired),
  never beyond 30 days from now.
- **Where to see it**: `studio list` (`EXPIRES IN`), `studio show`, the *Auto-destroy* column and the
  lab page. When a lab expires within one hour the web UI shows a warning.

Who does the destroy:

| | |
|---|---|
| `studio web` with GitHub login running | a background check every minute (`EP_STUDIO_REAPER_INTERVAL`) destroys the expired labs of every user, CLI ones (`local`) included. The destroy is a normal run: it shows up live on the lab page and in its run history |
| CLI only | nothing happens by itself: run `studio reap` (by hand or from cron / launchd). If neither runs, expired labs stay up. The demo (`studio web` without login) only handles its own fake labs |

What can stop it:

| Case | What happens |
|---|---|
| AWS credentials expired (common: SSO keys last a few hours, a TTL often more) | nothing is touched; the lab shows *TTL expired: automatic destroy waiting for valid AWS credentials*. Save fresh credentials and the destroy runs within a minute (with `studio web`) or at the next `studio reap` |
| another operation running on the lab | skipped, retried at the next check |
| the automatic destroy itself fails (`destroy_failed`) | **not retried automatically**: a failed destroy needs someone to read its log. The lab page says so; fix and run the destroy by hand |
| lab created before TTLs existed | no TTL, never destroyed automatically; set one with `studio extend` or *Set TTL* |

## Lab firewall (allowed IPs)

harvester-cloud opens to everybody only the Harvester UI on HTTPS (443). SSH (22), HTTP (80), the
Kubernetes API (6443, what the kubeconfig uses) and the VM consoles (6080) are open only to a list of
addresses: by default the public IP of whoever runs Terraform. That is fine on your machine, but a
Studio on Kubernetes runs Terraform from the cluster: without a list, only the cluster reaches those
ports, and the lab's kubeconfig times out from your machine.

| Where | How |
|---|---|
| web UI | **Allowed IPs** in Create, e.g. `203.0.113.10, 198.51.100.0/24`; **Add my IP** fills in the address your browser comes from (shown only when it is a public one) |
| API | `"allowed_ips": ["203.0.113.10"]` in `POST /api/deployments` |
| CLI | `public_ip_source_addresses = ["203.0.113.10/32"]` in the tfvars |

- IPv4 addresses (`/32` is added) or networks, up to 10.
- The Studio **always adds its own public IP**: harvester-cloud uses the list *instead of* its own
  address, and Terraform needs SSH to the lab during the apply. The run log shows the final list
  (`# Lab firewall open to: ...`).
- Empty list: nothing changes, harvester-cloud allows only the Studio's IP.
- The lab page shows the list.

**On a running lab** the list can be changed (owner only, lab `active`): the new list replaces the old
one, and the Studio's IP is added again as above.

| Where | How |
|---|---|
| web UI | lab page → **Change the allowed IPs** → **Update firewall**; an empty box goes back to harvester-cloud's default |
| API | `PUT /api/deployments/{id}/allowed-ips` with `{"allowed_ips": ["203.0.113.10"]}` (202, background) |
| CLI | `studio allowed-ips ID 203.0.113.10 198.51.100.0/24`; no address = back to the default |

The Studio runs a Terraform apply limited to the lab's security group
(`-target=module.harvester_node.aws_security_group.sg`): it takes seconds, the rules change in place and
nothing else of the lab is touched. Meanwhile the lab shows `updating`. If the update fails, the lab stays
`active` with the old rules and the error says so: look at the log and try again.

The Studio's IP is asked to `icanhazip.com` (as harvester-cloud does) before each apply. If that is not
the address AWS sees (e.g. a cluster with several exit IPs), set `EP_STUDIO_EGRESS_IP`.

## Credentials check

SSO credentials expire after a few hours and the export from the AWS access portal does not contain
the expiry time, so the Studio cannot show a countdown. Instead it **asks AWS** (`aws sts
get-caller-identity`, about one second) whether the saved credentials still work:

| When | What happens if AWS rejects them |
|---|---|
| saving them (`creds set`, Cloud credentials page) | not saved |
| `studio deploy`, Create page, `POST /api/deployments` | refused, **no deployment is created** |
| every `apply` / `destroy` (CLI, UI buttons, API) | refused **before Terraform starts**: same status, same archive, no new run. The reason is shown as the deployment's last error |
| `studio creds status` | prints `REJECTED`, exit code 1 |
| web UI | the badge in the top bar says *credentials expired* (re-checked every 5 minutes and after every refusal) |

Without this check, Terraform would fail halfway through, after creating part of the resources.
Fix: save fresh credentials and run the same command / click the same button again. The check needs
the `aws` CLI (if it is missing the check is skipped) and is disabled in demo mode and in the tests
(`EP_STUDIO_SKIP_CREDS_VERIFY=1`).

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
- **Per-user scoping**: every deployment and credential belongs to one user (`local` for the CLI,
  `gh-<GitHub id>` for web users); each user reaches only their own, admins can also view (not change) every lab.

| Path in `~/.ep-studio` | Content |
|---|---|
| `master.key` | master key (0600). **Back it up**: without it nothing can be decrypted, nothing can be destroyed |
| `studio.db` | SQLite: users, encrypted credentials, deployments, runs, web login sessions (hashed) |
| `storage/` | encrypted blobs (will become an S3 bucket) |
| `runs/`, `live-logs/` | plaintext, only during a run |
| `cache/` | harvester-cloud clone, shared Terraform provider cache |

## Tests

```bash
.venv/bin/pytest -q
```

Tests use `src/ep_studio/fake_terraform.py` (the same fake Terraform as the web demo), which mimics harvester-cloud on disk (writes the `.pem`, the
kubeconfig and the state in the cwd, and fails destroy if the `.pem` is missing). They run in a few
seconds and cost nothing.

## Known limits

- Temporary AWS credentials (`ASIA…`) expire, and the AWS portal export does not say when. The Studio
  checks them before every operation (see [Credentials check](#credentials-check)), but if they expire
  *during* a 25-minute apply, Terraform still fails mid-run: save fresh ones and retry the apply / destroy.
- The credentials check needs the `aws` CLI; without it the Studio skips the check.
- Auto-destroy needs `studio web` with GitHub login running (or `studio reap` scheduled) **and** valid AWS
  credentials at that moment. With temporary SSO keys the second part is the weak spot: use a
  long-lived IAM user with a minimal policy instead, see [docs/aws-identity.md](docs/aws-identity.md).
- The API has no tokens for scripts yet: it uses the browser session cookie.
- Team membership is checked at login: someone removed from the teams keeps their session up to
  12 hours, unless you run `studio sessions --revoke <login>`.

Code layout: see [docs/repository-structure.md](docs/repository-structure.md).
