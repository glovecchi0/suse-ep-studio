"""`studio` command line: a thin layer over the Engine (the web UI will be another one)."""

from __future__ import annotations

import argparse
import configparser
import getpass
import os
import signal
import sys
from pathlib import Path

from . import crypto, ttl
from .config import load_settings
from .engine import REAPER_ACTOR, Engine, StudioError
from .source import SourceError

MASK = "********"


def _print_line(line: str) -> None:
    print(line, flush=True)


# Engines opened by the current command; main() closes them (and their DB connection) when it ends.
_OPEN_ENGINES: list[Engine] = []


def _engine() -> Engine:
    settings = load_settings()
    if not settings.database_url and not settings.db_path.exists():
        raise StudioError("Studio not initialised: run 'studio init' first")
    engine = Engine(settings)
    _OPEN_ENGINES.append(engine)
    for msg in engine.recover():  # self-heal after a crash before doing anything else
        print(f"[recover] {msg}", file=sys.stderr)
    return engine


def cmd_init(args: argparse.Namespace) -> int:
    settings = load_settings()
    created = Engine.init_home(settings)
    print(f"Studio home: {settings.home}")
    if created:
        print(f"Master key created at {settings.master_key_file} (mode 0600). Back it up: without it nothing can be decrypted.")
    else:
        print("Master key already present, left untouched.")
    return 0


def _creds_from_profile(profile: str) -> tuple[str, str, str | None]:
    """Read static/temporary keys of a profile from ~/.aws/credentials (no aws CLI needed)."""
    path = Path(os.environ.get("AWS_SHARED_CREDENTIALS_FILE", "~/.aws/credentials")).expanduser()
    parser = configparser.ConfigParser()
    if not parser.read(path) or profile not in parser:
        raise StudioError(f"profile {profile!r} not found in {path}")
    section = parser[profile]
    return (
        section.get("aws_access_key_id", "").strip(),
        section.get("aws_secret_access_key", "").strip(),
        section.get("aws_session_token", "").strip() or None,
    )


TEMPORARY_KEYS_WARNING = (
    "Warning: these are temporary keys (session token): they expire within a few hours. When they do, an apply\n"
    "in progress stops halfway and the automatic destroy of your labs cannot run, so labs stay on and keep\n"
    "costing. A technical IAM user in your own AWS account is strongly recommended: see docs/aws-identity.md."
)


def cmd_creds_set(args: argparse.Namespace) -> int:
    engine = _engine()
    if args.from_env:
        access_key_id = os.environ.get("AWS_ACCESS_KEY_ID", "").strip()
        secret = os.environ.get("AWS_SECRET_ACCESS_KEY", "").strip()
        token = os.environ.get("AWS_SESSION_TOKEN", "").strip() or None
        if not access_key_id or not secret:
            raise StudioError("AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY are not set in this shell")
    elif args.profile:
        access_key_id, secret, token = _creds_from_profile(args.profile)
    else:
        # Note: macOS limits a typed/pasted line to 1024 chars; long STS session tokens
        # get truncated here. Use --from-env or --profile for temporary credentials.
        print("AWS credentials (stored encrypted, never printed; typing is invisible).")
        access_key_id = getpass.getpass("AWS access key id: ").strip()
        secret = getpass.getpass("AWS secret access key: ").strip()
        token = getpass.getpass("AWS session token (optional, Enter to skip): ").strip() or None

    if not args.no_verify:
        ok, message = engine.verify_aws_credentials(access_key_id, secret, token)
        print(message)
        if not ok:
            raise StudioError("credentials NOT saved: AWS rejected them (expired or truncated session token?)")
    engine.set_aws_credentials(access_key_id, secret, token)
    print("Saved.")
    if engine.aws_credentials_kind() == "temporary":
        print(TEMPORARY_KEYS_WARNING)
    if args.from_env:
        print("Tip: run 'unset AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY AWS_SESSION_TOKEN' to clear them from this shell.")
    return 0


def cmd_creds_status(args: argparse.Namespace) -> int:
    engine = _engine()
    info = engine.aws_credentials_info()
    if info is None:
        print("AWS credentials: not configured")
        return 0
    print(f"AWS credentials: configured (updated {info['updated_at']})")
    kind = engine.aws_credentials_kind()
    print(f"Kind:            {'IAM user key, does not expire' if kind == 'long-lived' else 'temporary, expires within hours'}")
    state, message = engine.check_aws_credentials()
    if state == "valid":
        print(f"AWS check:       valid ({message})")
    elif state == "rejected":
        print(f"AWS check:       REJECTED, probably expired ({message})")
        print("Save fresh ones: studio creds set --from-env")
        return 1
    else:
        print(f"AWS check:       not checked ({message})")
    return 0


def cmd_deploy(args: argparse.Namespace) -> int:
    engine = _engine()
    tfvars = Path(args.tfvars).read_text()
    engine.require_valid_aws_credentials()  # fail before creating a deployment
    dep_id = engine.create_deployment(tfvars, name=args.name, ttl_value=args.ttl)
    expiry = engine.get(dep_id)["expires_at"]
    print(f"Deployment {dep_id} created (auto-destroy at {expiry}, in {ttl.remaining(expiry)}; "
          f"'studio extend {dep_id} --ttl 24h' to keep it longer), running terraform apply...")
    status = engine.apply(dep_id, on_line=_print_line)
    return _report(engine, dep_id, status)


def cmd_apply(args: argparse.Namespace) -> int:
    engine = _engine()
    status = engine.apply(args.id, on_line=_print_line)
    return _report(engine, args.id, status)


def cmd_allowed_ips(args: argparse.Namespace) -> int:
    """Change who may reach a running lab (besides this Studio), then update its firewall."""
    engine = _engine()
    cidrs = engine.set_allowed_ips(args.id, args.ips)
    print(f"Allowed IPs: {', '.join(cidrs) or 'none'} (+ this Studio). Updating the firewall...")
    status = engine.firewall(args.id, on_line=_print_line)
    rc = _report(engine, args.id, status)
    return 1 if engine.get(args.id)["last_error"] else rc  # a failed update leaves the lab active


def cmd_destroy(args: argparse.Namespace) -> int:
    engine = _engine()
    dep = engine.get(args.id)
    if not args.yes:
        answer = input(f"Destroy {dep['id']} ({dep['name']}, prefix={dep['prefix']}, region={dep['region']})? Type the id to confirm: ")
        if answer.strip() != dep["id"]:
            print("Aborted.")
            return 1
    status = engine.destroy(args.id, on_line=_print_line)
    return _report(engine, args.id, status)


def _report(engine: Engine, dep_id: str, status: str) -> int:
    dep = engine.get(dep_id)
    print(f"\nDeployment {dep_id}: {status}")
    if dep["last_error"]:
        print(f"Error: {dep['last_error']}")
    if status == "active":
        print(f"Run 'studio show {dep_id}' for URLs and 'studio kubeconfig {dep_id}' for the kubeconfig.")
        if dep["expires_at"]:
            print(f"Auto-destroy in {ttl.remaining(dep['expires_at'])} ({dep['expires_at']}): "
                  f"'studio extend {dep_id} --ttl 24h' to keep it longer.")
    elif status in ("failed", "destroy_failed"):
        print(f"The workdir was saved: check 'studio logs {dep_id}', then retry.")
    return 0 if status in ("active", "destroyed") else 1


def cmd_list(args: argparse.Namespace) -> int:
    rows = _engine().list(include_destroyed=args.all)
    if not rows:
        print("No deployments.")
        return 0
    print(f"{'ID':<12} {'NAME':<20} {'STATUS':<15} {'REGION':<12} {'EXPIRES IN':<11} {'CREATED':<25}")
    for r in rows:
        expires = "-" if r["status"] == "destroyed" else ttl.remaining(r["expires_at"])
        print(f"{r['id']:<12} {r['name'][:20]:<20} {r['status']:<15} {(r['region'] or '-'):<12} "
              f"{expires:<11} {r['created_at']:<25}")
    return 0


def cmd_extend(args: argparse.Namespace) -> int:
    engine = _engine()
    expiry = engine.extend(args.id, args.ttl)
    print(f"{args.id}: auto-destroy at {expiry} (in {ttl.remaining(expiry)}).")
    return 0


def cmd_reap(args: argparse.Namespace) -> int:
    """Destroy the labs whose TTL has expired, now (for use without `studio web`, e.g. from cron).

    Like the web reaper it serves every user: labs created from the web UI (GitHub users) too.
    """
    engine = _engine()
    results: dict[str, str] = {}

    def destroy(owner: str, dep_id: str) -> None:
        with Engine(engine.settings, owner, actor=REAPER_ACTOR) as e:
            try:
                results[dep_id] = e.destroy(dep_id, on_line=_print_line if args.verbose else None)
            except StudioError as exc:
                results[dep_id] = f"error: {exc}"

    messages = Engine.reap_all(engine.settings, destroy)
    if not messages:
        print("No expired labs.")
        return 0
    for message in messages:
        print(message)
    for dep_id, result in results.items():
        print(f"{dep_id}: {result}")
    failed = [m for m in messages if "waiting" in m] + [r for r in results.values() if r != "destroyed"]
    return 1 if failed else 0


def cmd_show(args: argparse.Namespace) -> int:
    engine = _engine()
    dep = engine.get(args.id)
    for key in ("id", "name", "status", "prefix", "region", "source_ref", "source_commit", "created_at", "updated_at", "last_error"):
        print(f"{key:<14} {dep[key] if dep[key] is not None else '-'}")
    if dep["status"] != "destroyed":
        expiry = dep["expires_at"]
        print(f"{'expires_at':<14} {expiry or '-'} ({ttl.remaining(expiry)})")
    outputs = engine.outputs(args.id)
    if outputs:
        print("\nOutputs:")
        for name, out in outputs.items():
            value = MASK if out.get("sensitive") else out.get("value")
            print(f"  {name:<28} {value}")
    print("\nRuns:")
    for run in engine.runs(args.id):
        print(f"  #{run['id']:<4} {run['action']:<8} {run['status']:<10} {run['started_at']} -> {run['finished_at'] or '...'}")
    return 0


def cmd_logs(args: argparse.Namespace) -> int:
    sys.stdout.write(_engine().log(args.id, args.run))
    return 0


KUBECONFIG_SUFFIX = "-kubeconfig.yml"


def cmd_kubeconfig(args: argparse.Namespace) -> int:
    engine = _engine()
    data = engine.kubeconfig(args.id)
    # Naming convention: every exported kubeconfig ends with "-kubeconfig.yml",
    # so a single .gitignore rule keeps them out of any repository.
    if args.output:
        out = Path(args.output).expanduser()
        if not out.name.endswith(KUBECONFIG_SUFFIX) or out.name == KUBECONFIG_SUFFIX:
            raise StudioError(f"the file name must end with '{KUBECONFIG_SUFFIX}' (e.g. mylab{KUBECONFIG_SUFFIX})")
    else:
        out = Path(f"{engine.get(args.id)['prefix'] or args.id}{KUBECONFIG_SUFFIX}")
    if out.exists() and not args.force:
        raise StudioError(f"{out} exists, use --force to overwrite")
    fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
    path = out.resolve()
    print(f"Kubeconfig written to {path} (mode 0600). Use: export KUBECONFIG={path}")
    return 0


def cmd_recover(args: argparse.Namespace) -> int:
    _engine()  # recovery runs automatically when the engine is built
    print("Recovery check done.")
    return 0


def cmd_job_run(args: argparse.Namespace) -> int:
    """Inside a Kubernetes Job's pod (see kube.py): run one apply/destroy started by the Studio."""
    from . import kube, runner

    # Kubernetes stops a pod with SIGTERM (node drained, deadline): Terraform is asked to stop cleanly,
    # as with Ctrl-C, and the run ends as a failed one, with its state saved.
    signal.signal(signal.SIGTERM, lambda _sig, _frame: runner.interrupt_terraform())
    status = kube.run_in_job(os.environ, args.id, args.run, recover=args.recover)
    print(f"{args.id} run {args.run}: {status}")
    return 0


def cmd_sessions(args: argparse.Namespace) -> int:
    """Web UI login sessions: list them, or log users out (e.g. right after removing someone from the team)."""
    engine = _engine()
    if args.revoke is None and not args.all:
        rows = engine.db.list_sessions()
        if not rows:
            print("No active web sessions.")
            return 0
        print(f"{'LOGIN':<24} {'ROLE':<6} {'SIGNED IN':<26} EXPIRES")
        for r in rows:
            print(f"{r['login'] or r['user_id']:<24} {'admin' if r['is_admin'] else 'user':<6} {r['created_at']:<26} {r['expires_at']}")
        return 0
    count = engine.db.delete_sessions(None if args.all else args.revoke)
    print(f"{count} session(s) closed.")
    return 0


def cmd_web(args: argparse.Namespace) -> int:
    from .web import serve

    serve(host=args.host, port=args.port)  # prints the URL after checking the login settings
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="studio", description="SUSE EP Studio - harvester-cloud labs on AWS")
    sub = p.add_subparsers(dest="command", required=True)

    sub.add_parser("init", help="create the Studio home, master key and database").set_defaults(func=cmd_init)

    creds = sub.add_parser("creds", help="manage your AWS credentials").add_subparsers(dest="creds_cmd", required=True)
    cs = creds.add_parser("set", help="store AWS credentials (encrypted); verified with STS if the aws CLI is installed")
    src = cs.add_mutually_exclusive_group()
    src.add_argument("--from-env", action="store_true",
                     help="read AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY / AWS_SESSION_TOKEN from this shell")
    src.add_argument("--profile", help="read a profile from ~/.aws/credentials")
    cs.add_argument("--no-verify", action="store_true", help="skip the STS check")
    cs.set_defaults(func=cmd_creds_set)
    creds.add_parser("status", help="show whether credentials are configured").set_defaults(func=cmd_creds_status)

    d = sub.add_parser("deploy", help="create a deployment from a tfvars file and apply it")
    d.add_argument("--tfvars", required=True, help="path to a harvester-cloud projects/aws terraform.tfvars")
    d.add_argument("--name", help="friendly name (default: the tfvars prefix)")
    d.add_argument("--ttl", default=ttl.DEFAULT_TTL,
                   help=f"destroy the lab automatically after this time, e.g. 8h, 3d (default {ttl.DEFAULT_TTL}, "
                        f"max {ttl.MAX_TTL.days}d)")
    d.set_defaults(func=cmd_deploy)

    e = sub.add_parser("extend", help="postpone the automatic destroy of a lab")
    e.add_argument("id")
    e.add_argument("--ttl", default=ttl.DEFAULT_TTL,
                   help=f"time to add, e.g. 8h, 3d (default {ttl.DEFAULT_TTL}); counted from now if already expired")
    e.set_defaults(func=cmd_extend)

    r = sub.add_parser("reap", help="destroy now the labs whose TTL has expired (studio web does it every minute)")
    r.add_argument("-v", "--verbose", action="store_true", help="print the Terraform output")
    r.set_defaults(func=cmd_reap)

    a = sub.add_parser("apply", help="re-run terraform apply on an existing deployment (e.g. after a failure)")
    a.add_argument("id")
    a.set_defaults(func=cmd_apply)

    ai = sub.add_parser("allowed-ips", help="change who may reach a running lab (replaces the list) and update its firewall")
    ai.add_argument("id")
    ai.add_argument("ips", nargs="*", help="IPv4 addresses or networks; none: this Studio only")
    ai.set_defaults(func=cmd_allowed_ips)

    x = sub.add_parser("destroy", help="terraform destroy using the saved workdir")
    x.add_argument("id")
    x.add_argument("--yes", action="store_true", help="skip the confirmation prompt")
    x.set_defaults(func=cmd_destroy)

    ls = sub.add_parser("list", help="list your deployments")
    ls.add_argument("--all", action="store_true", help="include destroyed deployments")
    ls.set_defaults(func=cmd_list)

    s = sub.add_parser("show", help="status, outputs and runs of a deployment")
    s.add_argument("id")
    s.set_defaults(func=cmd_show)

    lg = sub.add_parser("logs", help="print the log of a run (default: latest)")
    lg.add_argument("id")
    lg.add_argument("--run", type=int, help="run number (see 'studio show')")
    lg.set_defaults(func=cmd_logs)

    k = sub.add_parser("kubeconfig", help="extract the Harvester kubeconfig to <name>-kubeconfig.yml")
    k.add_argument("id")
    k.add_argument("-o", "--output", help="file name ending with -kubeconfig.yml (default: ./<prefix>-kubeconfig.yml)")
    k.add_argument("--force", action="store_true")
    k.set_defaults(func=cmd_kubeconfig)

    sub.add_parser("recover", help="save workdirs left by a crash and release stale locks").set_defaults(func=cmd_recover)

    jr = sub.add_parser("job-run", help=argparse.SUPPRESS)  # started by the Studio in a Kubernetes Job only
    jr.add_argument("id")
    jr.add_argument("run", type=int)
    jr.add_argument("--recover", action="store_true")
    jr.set_defaults(func=cmd_job_run)

    ss = sub.add_parser("sessions", help="list web UI login sessions, or log users out")
    who = ss.add_mutually_exclusive_group()
    who.add_argument("--revoke", metavar="LOGIN", help="log out this GitHub user (all their browsers)")
    who.add_argument("--all", action="store_true", help="log out everybody")
    ss.set_defaults(func=cmd_sessions)

    w = sub.add_parser("web", help="start the web UI and its API")
    w.add_argument("--host", default="127.0.0.1", help="listen address (default: localhost only)")
    w.add_argument("--port", type=int, default=8080)
    w.set_defaults(func=cmd_web)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except (StudioError, crypto.CryptoError, SourceError, FileNotFoundError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        if args.func in (cmd_deploy, cmd_apply, cmd_destroy):
            print("\nInterrupted. The workdir has been saved; check 'studio list'.", file=sys.stderr)
        else:
            print("\nInterrupted.", file=sys.stderr)
        return 130
    finally:
        while _OPEN_ENGINES:
            _OPEN_ENGINES.pop().close()


if __name__ == "__main__":
    sys.exit(main())
