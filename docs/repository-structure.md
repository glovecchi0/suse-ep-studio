# Repository structure

A map of the code for people joining the project: what each folder is for, how the pieces talk to
each other, and where to look when you want to change something.

For *using* the Studio see [getting-started.md](getting-started.md); for what is stored on disk see
[storage-lifecycle.md](storage-lifecycle.md).

## The big picture

One Python package, `ep_studio`, with a single **engine** and two thin front-ends on top of it:

```
   browser ──HTTP──▶  ui.py   (HTML pages, HTMX)  ─┐   both ask auth.py: who is logged in
                      web.py  (JSON API, jobs, SSE) ┤   (GitHub), may they do this?
   terminal ────────▶ cli.py  (`studio` command)  ─┤
                                                   ▼
                                    engine.py  (deploy / destroy lifecycle)
             ┌──────────────┬──────────────┬───────┴──────┬──────────────┬─────────────┐
          crypto.py      storage.py       db.py        source.py      runner.py      lab.py
       (AES-GCM,       (encrypted     (SQLite:      (fetch         (run            (4-input lab,
        master key)     blobs)         metadata)     harvester-     terraform,      tfvars,
                                                     cloud main)    stream logs)    passwords)
                                                                         │
                                                                     terraform ──▶ AWS
```

Rule of thumb: **all the logic lives in the engine and the modules below it**. `cli.py`, `web.py` and
`ui.py` only translate user input into engine calls and engine results into output. A feature added
to the engine is available to every front-end.

## Top level

```
suse-ep-studio/
├── src/ep_studio/        the application (Python package)
│   ├── templates/        HTML pages of the web UI (Jinja2)
│   └── static/           JS and CSS served to the browser
├── tests/                pytest suite + a fake terraform
├── docs/                 user and contributor documentation
├── scripts/              developer helpers (demo mode)
├── deploy/               Kubernetes manifests (kustomize), HTTPS certificate and master key scripts
├── .github/workflows/    CI: tests, DCO sign-off check, container image
├── Dockerfile            container image (published to ghcr.io by the Image pipeline, run by hand)
├── .dockerignore         what the image build may see (allow-list)
├── pyproject.toml        package metadata, dependencies, `studio` entry point
├── .gitignore            keeps secrets and local data out of git
└── README.md             overview + command / API reference
```

Not in the repository, but created at runtime: `~/.ep-studio/` (real data: master key, DB, encrypted
archives), `~/.ep-studio-dev/` (web demo data, `EP_STUDIO_DEMO_HOME`), `.venv/` (Python virtualenv).

## `src/ep_studio/`: the application

### The engine and its building blocks

| File | Role | Read it when you want to… |
|---|---|---|
| **`engine.py`** | The heart of the Studio. `Engine.create_deployment` / `create_lab` register a deployment; `apply` and `destroy` run Terraform; `recover` repairs what a crash left behind; `outputs`, `log`, `kubeconfig`, `lab_secrets` read results back. The module docstring describes the 5-step lifecycle of every operation. | understand or change how a deployment works |
| `crypto.py` | AES-256-GCM encryption with envelope keys: the master key wraps a per-deployment data key. `init_master_key` / `load_master_key` handle the key file or `EP_STUDIO_MASTER_KEY` (then no file is created, and a different leftover file is refused); `make_key_check` / `key_matches` let the Studio refuse a wrong key at start. | touch anything security-related |
| `storage.py` | Where encrypted blobs go: `LocalStorage` (a folder) or `S3Storage` (a bucket on Garage), same 4 methods (`put`, `get`, `delete`, `exists`). `make_storage` picks one from the settings (`EP_STUDIO_S3_*`). | change where blobs go |
| `db.py` | Schema and queries, on SQLite (a file) or Postgres (`EP_STUDIO_DATABASE_URL`): `Connection` is the only place that knows which, the SQL is written once for both. Tables: `users`, `credentials`, `deployments`, `runs`, `sessions` (web logins, hashed), `meta` (the master key check). Every user query is scoped by `user_id`; the few that are not (admin list, owner lookup, reaper, recover) say so. Also the per-deployment lock (`try_lock` / `unlock`, held by a process or a Kubernetes Job) and `log_chunks`, the encrypted live log of a run in a Job. | add a field or a query |
| `source.py` | Gets harvester-cloud (`main`) into a workdir: cached git clone + `git archive` of `modules/` and `projects/`. | change what is copied from upstream |
| `runner.py` | Runs `terraform` as a subprocess with a clean environment (only the user's AWS credentials; no machine `AWS_*`, no `EP_STUDIO_*` secrets), streams every line to the log, handles Ctrl-C gracefully (and SIGTERM in a Job: `interrupt_terraform`). | change how Terraform is invoked |
| `awscheck.py` | Before a lab is created: asks AWS (read-only, the user's credentials) whether the names harvester-cloud gives after the prefix are taken (S3 bucket, IAM role, key pair, AMI). Called by `Engine.create_deployment` when the credentials checks are on. | harvester-cloud names a new resource after the prefix |
| `kube.py` | Terraform in Kubernetes Jobs (`EP_STUDIO_RUNNER=kubernetes`). `KubeJobs` starts a Job per run (volume, Job with the Studio's own image, Secret with that lab's keys only) and `reconcile` looks after them every minute (leave running ones, clean finished ones, recover lost ones); `run_in_job` is what the Job's pod runs (`studio job-run`). The module docstring tells the whole story. | change how the Jobs are built or looked after |
| `ttl.py` | Time to live of a lab: parsing `24h` / `3d`, expiry and extend arithmetic, "expires in" text. Pure functions, no I/O | change the TTL rules or the UI choices |
| `lab.py` | The simplified lab used by the UI: the 4 inputs and the allowed IPs (`LabSpec`), their validation, the allowed regions and node counts, tfvars generation and the generated node password (`harvester_password`) and join token. | add or change a UI input |
| `credentials.py` | Parses AWS credentials pasted from the AWS access portal (env-variables, credentials-file or PowerShell format). | support another credentials format |
| `config.py` | `Settings`: all paths under `~/.ep-studio` and the `EP_STUDIO_*` environment variables, including the GitHub login ones (`auth_mode`: local / github / fake). `demo_settings` turns settings into the harmless web demo (own folder, fake Terraform, no AWS). | add a setting or a path |
| `fake_terraform.py` | A stand-in for the `terraform` binary that mimics harvester-cloud on disk (state, `.pem`, kubeconfig in the workdir; refuses to destroy without the `.pem`). Run as a script by the tests and by the web demo, never imported. `FAKE_TF_FAIL_APPLY`, `FAKE_TF_FAIL_DESTROY` simulate failures; `FAKE_TF_DELAY` makes runs slow and chatty. | teach the tests a new harvester-cloud behaviour |

**How an `apply` flows through these files** (`engine.py` → `Engine.apply`):

1. `db.try_lock` takes the deployment lock;
2. `source.prepare_source` (first time) or the decrypted archive (later) builds `runs/<id>/`;
3. the tfvars is decrypted from `storage` and written into the workdir;
4. `runner.run_terraform` runs `init` then `apply`, writing the live log;
5. `_finish_session` tars the workdir, `crypto.encrypt`s it, `storage.put`s it, encrypts the log,
   updates `db` and releases the lock, **whatever happened before**.

### The front-ends

| File | Role |
|---|---|
| `cli.py` | The `studio` command (`argparse`). One `cmd_*` function per subcommand; `build_parser` lists them all. Also enforces the `<name>-kubeconfig.yml` naming convention. |
| `auth.py` | The web login: `GitHubOAuth` (the real github.com, standard library only), `FakeGitHub` (demo and tests), the login check (`login_with_code`: user or admin team?), sessions (`start_session`, `session_user`, `end_session`) and the access rule `resolve_owner` (own labs; admins can also view every lab, never act on it or see its secrets). The module docstring describes the login step by step. |
| `web.py` | FastAPI application (`create_app`). The login middleware (every request needs a session, except `/login`, `/auth/...`, `/static/`; cross-site POSTs refused), JSON API under `/api/...`, the `Jobs` class that runs apply/destroy in background threads (or `kube.KubeJobs`, with `EP_STUDIO_RUNNER=kubernetes`), the `Reaper` thread that destroys labs whose TTL expired (every minute), and `_log_events`, the Server-Sent Events log stream (tails the live log, or the encrypted pieces a Job sends to the database, then finishes from the encrypted log). Started by `studio web`: with GitHub login for real, otherwise as the demo (`web_settings`), which refuses non-localhost addresses (`check_listen_address`). |
| `ui.py` | The HTML pages: `/login` and the GitHub redirects (`/auth/login`, `/auth/callback`, `/logout`), `/credentials`, `/instances`, `/instances/{id}`, `/create`. Calls the engine directly and reuses `Jobs` from `web.py`. Some routes (`/instances/table`, `/instances/{id}/summary`, `/instances/{id}/secrets`, the POSTs) return page fragments that HTMX swaps in place. |

### `templates/`: the web pages (Jinja2)

Full pages extend `base.html` (top bar, navigation, CSS/JS includes). Files starting with `_` are
**fragments**: pieces of a page that HTMX swaps in place without a full reload.

| Template | Used for |
|---|---|
| `base.html` | layout shared by every page (navigation, logged-in user, Log out) |
| `login.html`, `fake_github.html` | login page; the fake GitHub "Authorize" page of the demo mode |
| `credentials.html`, `_credentials_status.html` | Cloud credentials page; status box refreshed after saving |
| `instances.html`, `_instances_table.html` | lab list; the table re-renders every 5 s |
| `instance.html`, `_instance_summary.html`, `_secrets.html` | lab page: summary (status, URLs, actions, runs), password reveal |
| `create.html`, `_create_form.html`, `_create_progress.html` | create form; after submit the form is replaced by the live progress |
| `_log_viewer.html` | the live Terraform log box, reused by the create and lab pages |
| `not_found.html` | unknown lab id |

### `static/`

| File | Role |
|---|---|
| `app.js` | The only custom JavaScript: connects each log viewer to its SSE stream (live lines, current step, time since the run started, final status), copy buttons, and showing 4xx messages from HTMX actions. |
| `style.css` | Small additions on top of Pico CSS: SUSE green, status badges, notices, log box. |

htmx and Pico CSS themselves are loaded from the jsDelivr CDN (see `base.html`).

## `tests/`

Run with `.venv/bin/pytest -q`. Everything runs in a few seconds against a temporary home folder;
no AWS, no real Terraform. Each test is described in [testing.md](testing.md).

| File | Covers |
|---|---|
| `conftest.py` | Shared fixtures: temporary `EP_STUDIO_HOME` and `EP_STUDIO_DEMO_HOME`, a Postgres schema and S3 prefix per test when `scripts/test-backends.sh` runs them, a fake harvester-cloud checkout, a wrapper around `src/ep_studio/fake_terraform.py`, an engine with credentials, `web_settings` for web tests. |
| `test_crypto.py` | encryption round trip, tamper detection, master key file |
| `test_engine.py` | the lifecycle: deploy/destroy from the archive, failures and retries, locks, crash recovery, tfvars rules, user isolation, credentials check, TTL and reaper |
| `test_cli.py` | credentials from env/profile (long session tokens), STS verification, kubeconfig naming, TTL commands |
| `test_ttl.py` | TTL parsing and expiry arithmetic |
| `test_web.py` | JSON API: credentials, validation, full lifecycle with the log stream, two labs in parallel |
| `test_ui.py` | HTML pages and forms, destroy confirmation, retry button, log stream after an action |
| `test_vmimport_boundary.py` | the permissions boundary of harvester-cloud's VM Import role (IAM user keys only), and the two IAM policies users download |
| `test_backends.py` | S3 storage (moto), the backend switch, Terraform never seeing the Studio's secrets |
| `test_auth.py` | GitHub login (fake GitHub), sessions, users isolated, admin rights, cross-site requests, listen address, the real GitHub client against canned answers |

## `docs/`

| File | For whom |
|---|---|
| `getting-started.md` | users: first lab on AWS with the CLI, with real outputs and troubleshooting |
| `container-image.md` | whoever runs the Studio: what is in the container image, where it is published, how to try it locally |
| `kubernetes.md` | whoever runs the Studio: install on a cluster from `deploy/`, day-to-day commands, limits |
| `github-login.md` | whoever runs the Studio: GitHub organisation, teams, OAuth App, first login, troubleshooting |
| `aws-identity.md` | users: a long-lived AWS IAM user for the Studio, with the minimal policy for harvester-cloud labs (the policies themselves are `src/ep_studio/static/ep-studio-key-policy.json` and `ep-studio-vmimport-boundary.json`, so the Studio can offer them for download) |
| `storage-lifecycle.md` | users and contributors: what is saved, when, and how the kubeconfig is handled |
| `repository-structure.md` | contributors: this page |
| `testing.md` | contributors: why the automated tests exist, what each one checks, how to add one, the CI |

## `deploy/`

Kubernetes manifests, generic (no address, no secret): `kubectl kustomize deploy`, with the address
filled in at install time. How to use them: [kubernetes.md](kubernetes.md).

| File | Role |
|---|---|
| `kustomization.yaml` | lists the files below, namespace `ep-studio`, image tag |
| `namespace.yaml`, `deployment.yaml`, `service.yaml`, `ingress.yaml` | the Studio: one replica, no volume, HTTPS access |
| `rbac.yaml` | the Studio's ServiceAccount and its rights: Jobs, their volumes, create their Secrets, read its own pod |
| `tls-self-signed.sh` | creates the self-signed HTTPS certificate Secret for a host |
| `postgres.yaml` | the database: a 2-instance Postgres run by the CloudNativePG operator, which creates the Secret with its URL |
| `garage/`, `garage.sh` | the S3 store (3-node Garage StatefulSet, its discovery objects and rights); the script makes its shared secret, then joins the nodes and creates the bucket and the Studio's key |
| `master-key.sh` | the master key Secret, with its copy in AWS Secrets Manager: `create`, `restore`, `backup` |
| `longhorn/` | optional, for Longhorn clusters: hourly and daily snapshots of the Postgres and Garage volumes (`kubectl apply -k deploy/longhorn`) |

## `scripts/`

| File | Role |
|---|---|
| `test-backends.sh` | Runs the whole test suite on Postgres and Garage, in throw-away containers (needs Docker); also run by the CI. |
| `dev-ui.sh` | Shortcut for the web **demo** with the fake GitHub login (alice, bob, carol the admin, mallory refused): `studio web` with `EP_STUDIO_FAKE_GITHUB=1` and any real `EP_STUDIO_GITHUB_*` removed. The demo itself (own data folder, fake terraform, no AWS) is what `studio web` does without GitHub settings. |

## Where to start, by task

| I want to… | Start from |
|---|---|
| understand the product end to end | `README.md`, then `engine.py` (module docstring) |
| change what happens during deploy/destroy | `engine.py` (`apply`, `destroy`, `_session`, `_finish_session`) |
| add a field to the Create form | `lab.py` (`LabSpec`, `build_tfvars`), `_create_form.html`, `ui.py` (`create_submit`) |
| change a page | the template in `templates/`, its route in `ui.py` |
| add an API endpoint | `web.py` (`create_app`) |
| add a CLI command | `cli.py` (`cmd_*` + `build_parser`) |
| change the S3 / Garage storage | `storage.py` |
| change a query (it must work on SQLite and Postgres: `scripts/test-backends.sh`) | `db.py` |
| change who may log in or what admins can do | `auth.py` (`login_with_code`, `resolve_owner`) |
| add an API token for scripts | `web.py` (`authenticate` middleware), `auth.py` |
| change how Terraform runs on Kubernetes | `kube.py`, then `Engine.run_job` in `engine.py` |
| test without AWS | `src/ep_studio/fake_terraform.py`, `studio web` without GitHub settings, `scripts/dev-ui.sh` |

## Conventions

- **Secrets never in clear at rest**: anything sensitive goes through `crypto.encrypt` before
  `storage` or `db`. Plaintext exists only under `runs/` and `live-logs/` while Terraform runs (in a
  Job: in its own volume, deleted once the run is saved).
- **Engine first**: logic goes in the engine; front-ends stay thin.
- **Per-user scoping**: every DB read of a deployment goes through `user_id`. The web layer picks the
  user from the session and, for a lab, its owner through `auth.resolve_owner`, then builds
  `Engine(settings, owner, actor=<who asked>)`: an engine never mixes two users. Only the owner
  changes a lab; admins only read.
- **Kubeconfig files** handed to users are always named `<name>-kubeconfig.yml` (git-ignored).
- **Tests use the fake terraform**: a change to the lifecycle comes with a test in `test_engine.py`.
