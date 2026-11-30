# Repository structure

A map of the code for people joining the project: what each folder is for, how the pieces talk to
each other, and where to look when you want to change something.

For *using* the Studio see [getting-started.md](getting-started.md); for what is stored on disk see
[storage-lifecycle.md](storage-lifecycle.md).

## The big picture

One Python package, `ep_studio`, with a single **engine** and two thin front-ends on top of it:

```
   browser ──HTTP──▶  ui.py   (HTML pages, HTMX)  ─┐
                      web.py  (JSON API, jobs, SSE) ┤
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
├── .github/workflows/    CI: tests and DCO sign-off check on every PR
├── pyproject.toml        package metadata, dependencies, `studio` entry point
├── .gitignore            keeps secrets and local data out of git
└── README.md             overview + command / API reference
```

Not in the repository, but created at runtime: `~/.ep-studio/` (real data: master key, DB, encrypted
archives), `~/.ep-studio-dev/` (demo mode data), `.venv/` (Python virtualenv).

## `src/ep_studio/`: the application

### The engine and its building blocks

| File | Role | Read it when you want to… |
|---|---|---|
| **`engine.py`** | The heart of the Studio. `Engine.create_deployment` / `create_lab` register a deployment; `apply` and `destroy` run Terraform; `recover` repairs what a crash left behind; `outputs`, `log`, `kubeconfig`, `lab_secrets` read results back. The module docstring describes the 5-step lifecycle of every operation. | understand or change how a deployment works |
| `crypto.py` | AES-256-GCM encryption with envelope keys: the master key wraps a per-deployment data key. `init_master_key` / `load_master_key` handle the key file or `EP_STUDIO_MASTER_KEY`. | touch anything security-related |
| `storage.py` | Where encrypted blobs go. `LocalStorage` is a folder; an S3 (Garage) implementation with the same 4 methods (`put`, `get`, `delete`, `exists`) will replace it. | add S3 / Garage |
| `db.py` | SQLite schema and queries: `users`, `credentials`, `deployments`, `runs`. Every query is scoped by `user_id`. Also the per-deployment lock (`try_lock` / `unlock`). | add a field, move to Postgres |
| `source.py` | Gets harvester-cloud (`main`) into a workdir: cached git clone + `git archive` of `modules/` and `projects/`. | change what is copied from upstream |
| `runner.py` | Runs `terraform` as a subprocess with a clean environment (only the user's AWS credentials), streams every line to the log, handles Ctrl-C gracefully. | change how Terraform is invoked |
| `ttl.py` | Time to live of a lab: parsing `24h` / `3d`, expiry and extend arithmetic, "expires in" text. Pure functions, no I/O | change the TTL rules or the UI choices |
| `lab.py` | The simplified lab used by the UI: the 4 inputs (`LabSpec`), their validation, the allowed regions and node counts, tfvars generation and the generated Harvester password/token. | add or change a UI input |
| `credentials.py` | Parses AWS credentials pasted from the AWS access portal (env-variables, credentials-file or PowerShell format). | support another credentials format |
| `config.py` | `Settings`: all paths under `~/.ep-studio` and the `EP_STUDIO_*` environment variables. | add a setting or a path |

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
| `web.py` | FastAPI application (`create_app`). JSON API under `/api/...`, the `Jobs` class that runs apply/destroy in background threads, the `Reaper` thread that destroys labs whose TTL expired (every minute), and `_log_events`, the Server-Sent Events log stream (tails the live log, then finishes from the encrypted one). Started by `studio web`. |
| `ui.py` | The HTML pages: `/credentials`, `/instances`, `/instances/{id}`, `/create`. Calls the engine directly and reuses `Jobs` from `web.py`. Some routes (`/instances/table`, `/instances/{id}/summary`, `/instances/{id}/secrets`, the POSTs) return page fragments that HTMX swaps in place. |

### `templates/`: the web pages (Jinja2)

Full pages extend `base.html` (top bar, navigation, CSS/JS includes). Files starting with `_` are
**fragments**: pieces of a page that HTMX swaps in place without a full reload.

| Template | Used for |
|---|---|
| `base.html` | layout shared by every page |
| `credentials.html`, `_credentials_status.html` | Cloud credentials page; status box refreshed after saving |
| `instances.html`, `_instances_table.html` | lab list; the table re-renders every 5 s |
| `instance.html`, `_instance_summary.html`, `_secrets.html` | lab page: summary (status, URLs, actions, runs), password reveal |
| `create.html`, `_create_form.html`, `_create_progress.html` | create form; after submit the form is replaced by the live progress |
| `_log_viewer.html` | the live Terraform log box, reused by the create and lab pages |
| `not_found.html` | unknown lab id |

### `static/`

| File | Role |
|---|---|
| `app.js` | The only custom JavaScript: connects each log viewer to its SSE stream (live lines, current step, elapsed time, final status), copy buttons, and showing 4xx messages from HTMX actions. |
| `style.css` | Small additions on top of Pico CSS: SUSE green, status badges, notices, log box. |

htmx and Pico CSS themselves are loaded from the jsDelivr CDN (see `base.html`).

## `tests/`

Run with `.venv/bin/pytest -q`. Everything runs in a few seconds against a temporary home folder;
no AWS, no real Terraform. Each test is described in [testing.md](testing.md).

| File | Covers |
|---|---|
| `fake_terraform.py` | **Not a test**: a stand-in for the `terraform` binary that mimics harvester-cloud on disk (writes the state, the `.pem` and the kubeconfig in the workdir, refuses to destroy without the `.pem`). `FAKE_TF_FAIL_APPLY`, `FAKE_TF_FAIL_DESTROY` simulate failures; `FAKE_TF_DELAY` makes runs slow and chatty for UI work. |
| `conftest.py` | Shared fixtures: temporary `EP_STUDIO_HOME`, a fake harvester-cloud checkout, the fake terraform wrapper, an engine with credentials. |
| `test_crypto.py` | encryption round trip, tamper detection, master key file |
| `test_engine.py` | the lifecycle: deploy/destroy from the archive, failures and retries, locks, crash recovery, tfvars rules, user isolation, credentials check, TTL and reaper |
| `test_cli.py` | credentials from env/profile (long session tokens), STS verification, kubeconfig naming, TTL commands |
| `test_ttl.py` | TTL parsing and expiry arithmetic |
| `test_web.py` | JSON API: credentials, validation, full lifecycle with the log stream, two labs in parallel |
| `test_ui.py` | HTML pages and forms, destroy confirmation, retry button, log stream after an action |

## `docs/`

| File | For whom |
|---|---|
| `getting-started.md` | users: first lab on AWS with the CLI, with real outputs and troubleshooting |
| `storage-lifecycle.md` | users and contributors: what is saved, when, and how the kubeconfig is handled |
| `repository-structure.md` | contributors: this page |
| `testing.md` | contributors: why the automated tests exist, what each one checks, how to add one, the CI |

## `scripts/`

| File | Role |
|---|---|
| `dev-ui.sh` | Starts the web UI in **demo mode**: separate data folder `~/.ep-studio-dev`, fake terraform with `FAKE_TF_DELAY`, no AWS calls, any credentials accepted. The fastest way to work on the UI. |

## Where to start, by task

| I want to… | Start from |
|---|---|
| understand the product end to end | `README.md`, then `engine.py` (module docstring) |
| change what happens during deploy/destroy | `engine.py` (`apply`, `destroy`, `_session`, `_finish_session`) |
| add a field to the Create form | `lab.py` (`LabSpec`, `build_tfvars`), `_create_form.html`, `ui.py` (`create_submit`) |
| change a page | the template in `templates/`, its route in `ui.py` |
| add an API endpoint | `web.py` (`create_app`) |
| add a CLI command | `cli.py` (`cmd_*` + `build_parser`) |
| support S3 / Garage | `storage.py` (new class with the same 4 methods) |
| move to Postgres | `db.py` |
| add login (GitHub OAuth) | `web.py` / `ui.py` (who is the user), then pass `user_id` to `Engine` |
| run Terraform somewhere else (Kubernetes Jobs) | `runner.py` and `Jobs` in `web.py` |
| test without AWS | `tests/fake_terraform.py`, `scripts/dev-ui.sh` |

## Conventions

- **Secrets never in clear at rest**: anything sensitive goes through `crypto.encrypt` before
  `storage` or `db`. Plaintext exists only under `runs/` and `live-logs/` while Terraform runs.
- **Engine first**: logic goes in the engine; front-ends stay thin.
- **Per-user scoping**: every DB read of a deployment goes through `user_id`.
- **Kubeconfig files** handed to users are always named `<name>-kubeconfig.yml` (git-ignored).
- **Tests use the fake terraform**: a change to the lifecycle comes with a test in `test_engine.py`.
