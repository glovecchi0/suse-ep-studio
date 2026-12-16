# Testing

Why the Studio has automated tests, what they check, how to run them, and how they relate to the
manual tests you do on AWS.

## Two kinds of tests

| | Automated tests (`pytest`) | Manual test on AWS |
|---|---|---|
| Checks | that **the Studio** behaves correctly in every case, errors included | that the whole chain Studio + harvester-cloud + AWS really works |
| Runs against | a fake Terraform, in a temporary folder | real Terraform, real AWS account |
| Time / cost | ~6 seconds, free | 25+ minutes per lab, paid |
| When | after every change | from time to time, before a release |

Neither replaces the other:

- the automated tests **do not** check that AWS creates resources or that Harvester boots: that is
  the job of the manual test;
- the manual test **cannot** reasonably cover a crash in the middle of a destroy, a tampered archive,
  two labs racing for the same prefix, or a 1500-character session token on every change: that is the
  job of the automated tests.

## Why they matter here

1. **Protect what already works.** The Studio holds the only copy of the Terraform state of running
   labs. A bug in the save/restore path means cloud resources nobody can destroy. Every change
   (Garage instead of the local folder, GitHub login, Kubernetes Jobs…) is checked against that
   before it is merged.
2. **Cover the hard cases.** Failures, crashes and races are exactly what is hard to reproduce by
   hand, and exactly where state gets lost.
3. **Keep the bugs we found fixed.** Each problem met during the first real tests got its own test,
   so it cannot come back unnoticed (see [Regression tests](#regression-tests)).
4. **Verify AI-assisted changes.** The code is developed with an AI assistant: a green test run is
   the quick way to know a change kept the expected behaviour without reading every line.

## Running them

```bash
cd ~/suse/suse-ep-studio && .venv/bin/pytest -q
```

```
.............................................                            [100%]
146 passed in 23.50s
```

Useful variants:

```bash
.venv/bin/pytest -q tests/test_engine.py              # one file
.venv/bin/pytest -q -k destroy                        # tests whose name contains "destroy"
.venv/bin/pytest -q -x                                # stop at the first failure
.venv/bin/pytest -v                                   # one line per test, with its name
```

Each test runs in its own temporary folder: your real `~/.ep-studio` and `~/.ep-studio-dev` are never
touched, and no request reaches AWS.

### On Postgres and Garage (the Kubernetes backends)

The plain run uses what the CLI uses: SQLite and a folder. On Kubernetes the Studio uses Postgres and
an S3 bucket on Garage instead (`EP_STUDIO_DATABASE_URL`, `EP_STUDIO_S3_*`). To run the **same** suite
there, start Docker (or Rancher Desktop) and:

```bash
cd ~/suse/suse-ep-studio && scripts/test-backends.sh -q
```

It starts a Postgres and a one-node Garage in throw-away containers (random passwords and keys, made
for this run), runs `pytest` with `EP_STUDIO_TEST_DATABASE_URL` and `EP_STUDIO_TEST_S3_*` pointing at
them, and removes them. Each test gets its own Postgres schema and its own key prefix in the bucket.
Extra arguments go to `pytest` (`scripts/test-backends.sh -k s3`).

**Warnings are errors.** `pyproject.toml` sets `filterwarnings = ["error"]`: any warning fails the
run, locally and in the CI. A deprecation warning today is a breakage after the next upgrade of a
dependency, and a `ResourceWarning` is a leak (a database connection or a file left open). The first
run with this setting found both: the old `httpx` test client and some SQLite connections and
Terraform output pipes that were never closed. If a warning comes from a library and cannot be fixed
on our side yet, ignore that one warning explicitly in `pyproject.toml`, with a comment saying why.

## The fake Terraform

`src/ep_studio/fake_terraform.py` replaces the `terraform` binary. It lives in the package, not in
`tests/`, because the web demo (`studio web` without GitHub login) uses it too. It behaves on disk like harvester-cloud,
which is what the Studio cares about:

| Command | What the fake does |
|---|---|
| `init` | creates `.terraform/` (with a dummy provider) and `.terraform.lock.hcl` |
| `apply` | fails without AWS credentials in the environment; writes `<prefix>-ssh_private_key.pem`, `<prefix>_kube_config.yml` and `terraform.tfstate` in the working directory, like harvester-cloud does with `path.cwd` |
| `output -json` | returns `harvester_url` (normal) and `harvester_password` (sensitive) |
| `destroy` | **refuses to run if the `.pem` is missing**, like harvester-cloud's `data "local_file" "ssh_private_key"`; this is what proves that the Studio really restores the whole workdir |

Switches (environment variables):

| Variable | Effect |
|---|---|
| `FAKE_TF_FAIL_APPLY=1` | apply writes a partial state and fails (resources "half created") |
| `FAKE_TF_FAIL_DESTROY=1` | destroy fails (e.g. an AWS dependency error) |
| `FAKE_TF_DELAY=<seconds>` | prints realistic progress lines slowly; used by the UI demo mode |

The same fake is used by the web demo (`studio web` without GitHub login, `scripts/dev-ui.sh`): the UI
you click in the demo runs exactly the code paths the tests check.

## What each file tests

### `test_crypto.py`: encryption

| Test | Checks that… |
|---|---|
| `test_roundtrip` | data encrypted can be decrypted, and the ciphertext does not contain the plaintext |
| `test_wrong_context_is_rejected` | a blob of deployment A cannot be decrypted as deployment B |
| `test_tampering_is_detected` | changing one bit of an archive makes decryption fail |
| `test_master_key_file_is_private_and_not_overwritten` | the master key file is 0600 and `studio init` never replaces an existing key |
| `test_master_key_from_the_environment` | with `EP_STUDIO_MASTER_KEY` no key file is created; a leftover file with the same key is accepted, a different one refused; bad base64 names its source |
| `test_wrong_master_key_stops_the_studio` | the same key moved from the file to the environment works; another key stops `init_home` (and `studio init` with a clear error) before anything is changed |

### `test_ttl.py`: TTL arithmetic

| Test | Checks that… |
|---|---|
| `test_parse_valid` / `test_parse_invalid` | `90m`, `8h`, `3d`, `30d` are accepted; empty, no unit, weeks, zero, negative, over 30 days, decimals are refused |
| `test_extend_adds_to_current_expiry_or_to_now` | extend adds to the current expiry, starts from now if expired or unset, never goes beyond 30 days |
| `test_remaining_and_warnings` | the "expires in" text (`45m`, `2h 15m`, `3d 4h`, `expired`, `no TTL`) and the one-hour warning |

### `test_engine.py`: the deployment lifecycle

| Test | Checks that… |
|---|---|
| `test_deploy_then_destroy_from_saved_workdir` | **the core promise**: deploy, plaintext workdir removed, nothing secret in clear in storage, outputs and kubeconfig readable, destroy rebuilt from the archive, archive deleted afterwards |
| `test_archive_excludes_provider_cache_and_docs` | the archive has state, `.pem`, modules and lock file, but not the `.terraform/` provider cache nor upstream docs |
| `test_failed_apply_keeps_partial_state_and_can_be_destroyed` | a failed apply still saves the state of the half-created resources, so they can be destroyed |
| `test_failed_apply_can_be_retried` | `apply` again on a failed deployment works and both runs are recorded |
| `test_failed_destroy_keeps_archive_and_can_be_retried` | a failed destroy keeps the archive; retrying works |
| `test_destroy_of_never_applied_deployment` | destroying a deployment that never ran is immediate |
| `test_operation_refused_while_locked` | two operations on the same deployment cannot run at once |
| `test_recover_saves_workdir_of_dead_process` | after a crash mid-destroy, `recover` saves the newest state left on disk and releases the lock |
| `test_tfvars_with_external_ssh_key_is_rejected` | a tfvars pointing to an SSH key outside the workdir is refused (it would not be saved) |
| `test_same_prefix_and_region_is_rejected` | two live labs cannot share prefix + region (AWS names would collide) |
| `test_temporary_credentials_require_session_token` | `ASIA…` keys without a session token are refused |
| `test_credentials_kind` | saved keys are told apart: `temporary` (session token / `ASIA…`) or `long-lived` (IAM user key) |
| `test_missing_credentials` | nothing starts without AWS credentials |
| `test_users_are_isolated` | a user can neither list nor destroy another user's deployment |
| `test_credentials_check_states` | the credentials check returns `missing`, `valid`, `rejected` (expired) and `unchecked` (check disabled) |
| `test_new_deployment_gets_ttl_and_old_databases_are_migrated` | a new lab expires after 24h (or the chosen TTL), a bad TTL is refused, an old database gets the new column and its labs no TTL |
| `test_extend` | extend moves the expiry later; bad TTL refused; a destroyed lab cannot be extended |
| `test_reap_destroys_only_expired_labs` | the reaper destroys expired active and never-applied labs, leaves `destroy_failed` to a human and does not touch the others |
| `test_reap_waits_for_valid_credentials` | with expired AWS credentials the reaper starts nothing and records why; with fresh ones the next run destroys the lab |
| `test_expired_credentials_stop_apply_and_destroy_before_terraform` | with expired credentials apply and destroy stop before Terraform: same status, archive kept, no new run, reason recorded; with fresh ones the destroy works |

### `test_cli.py`: the `studio` command

| Test | Checks that… |
|---|---|
| `test_creds_from_env_keeps_long_session_token` | `creds set --from-env` keeps a token longer than 1024 chars, prints the verified identity and never the secrets |
| `test_rejected_credentials_are_not_saved` | credentials rejected by AWS STS (e.g. truncated token) are not stored |
| `test_creds_from_profile` | `creds set --profile` reads `~/.aws/credentials`; unknown profile is an error |
| `test_temporary_keys_get_a_warning` | `creds set` warns that temporary keys expire and recommends an IAM user; not for an IAM user key |
| `test_allowed_ips_command` | `studio allowed-ips` changes the list of a running lab and exits 1 when the update fails |
| `test_kubeconfig_naming_convention` | `studio kubeconfig` writes `<prefix>-kubeconfig.yml` (0600), refuses names not ending with `-kubeconfig.yml`, needs `--force` to overwrite |
| `test_from_env_without_variables` | a clear error when the variables are not set in the shell |
| `test_ttl_commands` | `deploy --ttl`, `EXPIRES IN` in `list`, `extend`, `reap` (nothing to do, then destroys an expired lab), bad and too long TTLs |
| `test_creds_status_and_deploy_with_expired_credentials` | `creds status` shows valid / `REJECTED` (exit code 1); `deploy` with expired credentials creates nothing |

### `test_web.py`: the JSON API

| Test | Checks that… |
|---|---|
| `test_parse_portal_exports_and_credentials_file` | the 3 formats copied from the AWS portal are understood (macOS/Linux, credentials file, PowerShell) |
| `test_invalid_prefixes` | 7 bad prefixes are refused (too short/long, uppercase, leading digit, trailing or double `-`, injection attempt) |
| `test_tfvars_has_only_the_4_inputs_plus_generated_secrets` | the generated tfvars contains only the 4 inputs plus the generated password/token |
| `test_credentials_flow` | saving credentials through the API, without echoing them back |
| `test_create_requires_credentials` | creating a lab without credentials is refused |
| `test_validation_errors` | invalid inputs return 400 with a readable message |
| `test_full_lifecycle_with_log_stream` | create → live log stream to the end → outputs (sensitive ones never sent) → generated password → kubeconfig download → destroy → listed as destroyed |
| `test_two_labs_in_parallel` | two labs deploy at the same time; a third with a used prefix is refused |
| `test_failed_apply_then_retry` | failed apply visible with its error and log; retry through the API works |
| `test_unknown_deployment` | unknown ids return 404 |
| `test_ttl_create_extend_and_reaper` | `ttl` in create (bad value → 400), `extend` endpoint, the web reaper destroys only after expiry, as a normal job |
| `test_web_without_login_is_only_a_demo` | without GitHub settings the web UI refuses the real settings; its demo settings use their own data folder and the fake terraform shipped with the Studio; a lab created there never reaches the real data folder; the demo folder can never be the real one |
| `test_expired_credentials_are_refused_before_terraform` | `GET /api/credentials?check=true` reports the state; with expired credentials create, apply and destroy return 400 and change nothing |

### `test_ui.py`: the web pages

| Test | Checks that… |
|---|---|
| `test_pages_render` | every page renders; `/` goes to Instances; unknown lab shows a "not found" page |
| `test_credentials_form` | pasting the portal block saves the credentials without showing them; garbage gives a clear error |
| `test_credentials_page_recommends_a_technical_iam_user` | the page explains both kinds of key and links the two policies; saved temporary keys get the warning, an IAM user key does not; the API says which kind |
| `test_create_disabled_without_credentials` | the Create page points to Cloud credentials first |
| `test_create_form_validation_keeps_values` | an invalid prefix shows the error and keeps what the user typed |
| `test_create_follow_and_destroy` | create → lab page with URL, kubeconfig and password → destroy refused with a wrong confirmation, accepted with the right id → page shows `destroyed` |
| `test_retry_button_after_failure` | after a failed apply the Retry button appears and works |
| `test_stream_after_waits_for_the_new_run` | after clicking Destroy, the live log follows the new destroy run, not the old apply |
| `test_ttl_in_pages` | TTL choice in the Create form, *Auto-destroy* column and **+24h** in the list, Extend on the lab page, "expired" notices |
| `test_credentials_badge_and_expired_credentials` | the top-bar badge and the credentials page show none / valid / expired; with expired credentials Create shows the error and Destroy is refused |

### `test_allowed_ips.py`: the lab firewall

| Test | Checks that… |
|---|---|
| `test_parse_allowed_ips` | addresses and networks are normalised (`/32`, host bits dropped, duplicates removed); bad text, IPv6 and more than 10 entries are refused |
| `test_tfvars_has_the_list_only_when_given` | `public_ip_source_addresses` is written only when there are allowed IPs, so harvester-cloud's default is untouched otherwise |
| `test_apply_adds_the_studio_ip` | the apply writes the final list (Studio's IP first) in `ep-studio.auto.tfvars`, saved with the workdir, and logs it |
| `test_without_allowed_ips_nothing_changes` | no list, no extra file |
| `test_studio_ip_already_in_the_list_is_not_repeated` | the Studio's IP is not added twice |
| `test_cli_tfvars_with_a_bad_list_is_rejected` | a bad list in a CLI tfvars is refused at creation, not minutes into the apply |
| `test_egress_ip_lookup` | the Studio's IP is read from the lookup URL; a wrong answer gives an error that names `EP_STUDIO_EGRESS_IP` |
| `test_failed_lookup_fails_the_apply_before_terraform` | if the IP cannot be found, the apply fails with that reason before Terraform starts |
| `test_create_form_field_and_lab_page` | the Create field, its error keeping what was typed, the list on the lab page |
| `test_add_my_ip_button_for_a_public_client` | **Add my IP** appears only for a public browser address |
| `test_api_accepts_allowed_ips` | the API takes `allowed_ips`, refuses IPv6, shows the limit in `/api/options` |
| `test_change_the_allowed_ips_of_a_running_lab` | on a running lab the new list replaces the old one in the saved tfvars, a targeted apply touches only the security group, the lab goes back to `active`; an empty list removes the line |
| `test_a_failed_firewall_update_leaves_the_lab_active` | a failed update keeps the lab `active`, with an error saying the old rules still apply |
| `test_allowed_ips_change_only_on_an_active_lab` | refused on a lab that is not `active`, and on one that is busy |
| `test_change_the_allowed_ips_from_the_lab_page_and_the_api` | the lab page form and the API endpoint start the update; bad addresses are refused |

### `test_vmimport_boundary.py`: the VM Import role is capped with an IAM user's key

harvester-cloud creates an IAM role for each lab. With an IAM user's key the Studio gives it a permissions
boundary, so that key can never create an all-powerful role; with SSO keys nothing changes (see
[aws-identity.md](aws-identity.md)).

| Test | Checks that… |
|---|---|
| `test_the_role_gets_the_boundary` | the override file names harvester-cloud's role and the boundary policy of the key's own account; the log says so |
| `test_without_a_boundary_the_files_go_away` | with `EP_STUDIO_VMIMPORT_BOUNDARY=""` the files of an earlier run are removed; the default name is `ep-studio-vmimport-boundary` |
| `test_sso_keys_change_nothing` | with SSO keys no boundary is written, and the files of an earlier run with an IAM user's key are removed |
| `test_sso_keys_need_no_boundary_policy` | a lab with SSO keys is created as before: no boundary, no policy needed |
| `test_a_harvester_cloud_without_the_role_is_refused` | if harvester-cloud moves the role, the Studio stops before Terraform instead of creating it without a boundary |
| `test_an_apply_writes_it_and_explains_a_missing_boundary_policy` | when AWS refuses the role because the boundary policy does not exist, the error says to create it; then the retry works |
| `test_the_policies_keep_the_key_minimal` | the key's policy: every EC2 permission limited to the Studio's regions, only `m8i` instance types, roles only with the boundary, no other way to change IAM, assuming roles denied, within AWS's size limit; the boundary: only reading `opensuse-vhd-*` and VM Import's snapshot actions |

### `test_backends.py`: Postgres, Garage and the Terraform environment

| Test | Checks that… |
|---|---|
| `test_s3_storage_put_get_delete` | `S3Storage` (on moto, an in-memory S3) stores, reads and deletes under its prefix; a missing object gives the same error as on disk |
| `test_s3_storage_refuses_bad_keys` | empty, absolute and `..` keys are refused, as on disk |
| `test_make_storage_picks_the_backend` | a folder without `EP_STUDIO_S3_ENDPOINT`, S3 with it; a half-configured S3 names what is missing |
| `test_s3_credentials_are_the_studio_ones_not_the_machine_ones` | the S3 client uses `EP_STUDIO_S3_*`, never the machine's `AWS_*` |
| `test_terraform_never_sees_the_studio_settings` | Terraform gets no `EP_STUDIO_*` variable (master key, GitHub, database, S3 secrets) and no machine `AWS_*`, only the user's credentials |
| `test_demo_always_uses_its_own_sqlite_and_folder` | the demo ignores the Postgres and S3 settings |
| `test_the_suite_runs_on_the_backends_asked_for` | with `scripts/test-backends.sh` the engine really uses Postgres and S3, not a silent SQLite fallback |

### `test_kube.py`: Terraform in Kubernetes Jobs

A fake cluster (`FakeCluster`) runs each Job's pod in a thread: the real `studio job-run` code, with
only the environment the Job's manifest gives it (its Secret included) and a folder for its volume. It
can lose a pod (`PodKilled`: the pod dies on the spot, no clean-up of the Studio's code runs), run out
of retries, or refuse to create a Job.

| Test | Checks that… |
|---|---|
| `test_apply_and_destroy_run_in_jobs` | apply and destroy work end to end in Jobs; the live log pieces are gone once the log is stored; finished Jobs are deleted with their Secret and volume |
| `test_the_job_never_gets_the_master_key` | neither the Job nor its Secret carries the master key, only the lab's own key and its owner's AWS credentials; with those keys the Job can read its lab and no other; no Kubernetes token in the pod; started only once its Secret exists |
| `test_the_studio_shows_the_live_log_of_a_job` | the Job's log reaches the database encrypted, and the Studio shows it live (API and log stream) |
| `test_a_studio_restart_leaves_running_jobs_alone` | the Studio starting again touches no running Job; the Job finishes on its own |
| `test_a_lost_pod_loses_no_state` | **the core promise on Kubernetes**: a pod killed after Terraform ran, before saving; the next pod saves the folder, runs Terraform no second time, the lab is `interrupted` and can then be destroyed with the saved state |
| `test_a_job_out_of_retries_is_recovered_by_the_studio` | a Job that failed with the lab still locked gets a recovery Job from the Studio, on the same volume; then everything is cleaned up |
| `test_a_lost_pod_after_a_finished_destroy` | a pod lost after a finished destroy: the lab ends `destroyed`, not stuck |
| `test_a_job_that_cannot_be_created_releases_the_lab` | if Kubernetes refuses the Job, the lab is released with its previous status and the reason, and no volume is left |
| `test_a_job_that_never_started_is_cleaned_up` | a lab locked for a Job that never appeared (the Studio stopped at that moment) is released after the start timeout |
| `test_destroying_a_never_applied_lab_needs_no_job` | nothing to destroy, no Job |
| `test_a_busy_lab_gets_no_second_job` | one Job per lab at a time |
| `test_a_stopping_job_starts_no_terraform` | after SIGTERM no new Terraform starts |
| `test_the_kubernetes_runner_needs_postgres_and_s3` | the Kubernetes runner refuses to start without Postgres and S3 |
| `test_jobs_run_the_studio_image_by_digest` | the Jobs use the Studio pod's own image, by digest |
| `test_a_volume_being_deleted_is_deleted_once` | a volume Kubernetes is still removing is not deleted again; the routine clean-up is logged, not reported |
| `test_a_volume_left_without_a_job_is_reported` | a volume whose Job never came is deleted, and reported |
| `test_the_firewall_of_a_running_lab_changes_in_a_job` | the allowed-IPs update runs in a Job too, and the lab is `active` again after it |

### `test_awscheck.py`: is the prefix free in AWS?

AWS is moto, an in-memory AWS: no request leaves the machine.

| Test | Checks that… |
|---|---|
| `test_free_prefix` | nothing in AWS: no clash |
| `test_every_name_harvester_cloud_uses_is_checked` | the bucket, IAM role, key pair and AMI of a prefix are all found; bucket and role from any region, key pair and AMI only in the lab's region; another prefix is not confused with it |
| `test_a_bucket_of_another_account_is_a_clash` | a bucket name owned by another AWS account (403) blocks too; a check AWS does not allow is skipped |
| `test_creating_a_lab_refuses_a_taken_prefix` | a taken prefix stops the creation with the names found, and registers nothing; the user's own credentials are used |
| `test_no_aws_call_without_credentials_checks` | with the checks off (tests, demo) AWS is never called |

### `test_auth.py`: login and who sees what

GitHub is replaced by `FakeGitHub` (the same one as the demo mode): no network.

| Test | Checks that… |
|---|---|
| `test_every_page_and_endpoint_needs_a_session` | without a session pages redirect to `/login` (keeping where you were going), the API answers 401, HTMX actions get a redirect to the login; only `/login` and `/static` are public |
| `test_login_flow_opens_a_session_and_keeps_no_token` | the full login dance works, the GitHub token is revoked right away, only a hash of the cookie is stored |
| `test_login_refusals` | someone in no team is refused; a callback with a forged or expired `state`, or cancelled on GitHub, opens nothing; no redirect to another site after the login |
| `test_logout_and_expiry_end_the_session` | after logout or after 12 h the old cookie is useless |
| `test_cross_site_posts_are_refused` (+ `_in_local_mode_too`) | a POST/PUT from a page of another site is refused, also without login |
| `test_users_see_only_their_own_labs_and_credentials` | another user's lab is "not found" for every page and endpoint; credentials are per user; prefixes are unique per user |
| `test_admin_only_views_other_users_labs` | an admin lists every lab with its owner (GitHub profile link), sees its status and log, and nothing more: no password, kubeconfig, destroy, extend, retry or firewall change, from the API or the pages; the owner still manages it and the run records who started it |
| `test_reaper_serves_every_user` | the TTL reaper destroys expired labs of web users too, recorded as `ttl-reaper` |
| `test_listen_address_and_settings_rules` | no non-localhost address without login, demo login localhost only, warning without HTTPS, half GitHub configuration refused |
| `test_sessions_command` | `studio sessions` lists, revokes one user, revokes everybody |
| `test_github_client` | the real GitHub client builds the right requests and reads GitHub's answers right (token, profile, team membership active/pending/absent, errors, revoke), with `urlopen` replaced by canned answers |

## Regression tests

Problems met during the first real runs, and the test that now guards each one:

| Problem seen | Guarded by |
|---|---|
| SSO session token silently truncated by the terminal prompt (1024-char limit) | `test_creds_from_env_keeps_long_session_token`, `test_rejected_credentials_are_not_saved` |
| `ASIA…` key saved without its session token | `test_temporary_credentials_require_session_token` |
| new deploy with the prefix of a not-yet-destroyed lab | `test_same_prefix_and_region_is_rejected`, `test_two_labs_in_parallel` |
| kubeconfig files saved in the repo with names git did not ignore | `test_kubeconfig_naming_convention` |
| SSO credentials expired between two operations: Terraform failed halfway | `test_expired_credentials_stop_apply_and_destroy_before_terraform` |
| harvester-cloud reads the SSH key from disk during destroy | `test_deploy_then_destroy_from_saved_workdir` (the fake refuses destroy without the `.pem`) |

## Adding a test

When the behaviour of the Studio changes, a test changes with it:

- lifecycle (apply, destroy, storage, crypto) → `test_engine.py`;
- a new input, endpoint or page → `test_web.py` / `test_ui.py`, plus who may reach it in `test_auth.py`;
- a CLI command → `test_cli.py`;
- a new failure mode of harvester-cloud → teach it to `fake_terraform.py` first, then test it.

Shared setup (temporary home, fake harvester-cloud checkout, fake terraform, engine with
credentials) comes from the fixtures in `tests/conftest.py`: a new test usually needs only
`engine`, `settings`, `tfvars` or `client` as arguments.

The AWS credentials check is **off** in every test (`EP_STUDIO_SKIP_CREDS_VERIFY=1`, set by the
`settings` fixture), so no test ever calls AWS, even on a machine with the `aws` CLI installed. Tests
about the check use the `fake_sts` fixture: it turns the check on and puts a fake `aws` command first
in `PATH`, which accepts any credentials unless `FAKE_AWS_REJECT=1` (expired SSO keys). It also
replaces the check of the prefix's names in AWS (`awscheck.py`) with one that finds them all free: that
check is tested against moto in `test_awscheck.py`.

## Continuous integration (GitHub Actions)

Two workflows in `.github/workflows/` run on every push and pull request to `main`:

| Workflow | What it checks |
|---|---|
| `tests.yaml` (**Tests**) | installs the Studio in a fresh virtualenv on a Linux runner and runs `pytest -v` twice: on SQLite and a folder, and on Postgres and Garage in containers (`scripts/test-backends.sh`). No AWS, no secrets: it uses the fake Terraform like your local run |
| `verify-signed-off.yaml` (**Verify Signed-off-by**) | every commit of the PR has a `Signed-off-by:` trailer (DCO, see [CONTRIBUTING.md](../CONTRIBUTING.md)). Adapted from harvester-cloud |

A PR is ready to merge only when both are green. If the sign-off check fails, add the trailer and
force-push the branch:

```bash
git commit --amend -s --no-edit            # only the last commit
git rebase --signoff origin/main           # every commit of the branch
git push --force-with-lease
```

A third workflow, `image.yaml` (**Image**), runs **only when started by hand** (Actions → Image → Run
workflow, from `main`): it builds the container image ([Dockerfile](../Dockerfile)), checks that
`studio`, `terraform`, `aws`, `git`, `curl` work inside it and that it refuses to start without GitHub
login, then publishes it to ghcr.io as `latest` (see [container-image.md](container-image.md)).

Real deploys on AWS are **not** part of the CI: they cost money and need cloud credentials stored in
GitHub. They stay a manual check before a release (see [Two kinds of tests](#two-kinds-of-tests)).
