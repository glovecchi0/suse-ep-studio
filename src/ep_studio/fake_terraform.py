"""A tiny stand-in for the terraform binary, mimicking what harvester-cloud does on disk.

Used by the tests and by the demo (`studio web` without GitHub login): it never calls AWS and
creates nothing outside its working directory. It is run as a script, not imported.

- apply: writes terraform.tfstate, the generated SSH key and the kubeconfig into the cwd
  (like harvester-cloud does with path.cwd).
- destroy: refuses to run if the SSH key file is missing, like the real project
  does via `data "local_file" "ssh_private_key"`. This is the property the
  Studio must preserve by archiving the whole workdir.

Behaviour switches (env): FAKE_TF_FAIL_APPLY, FAKE_TF_FAIL_DESTROY,
FAKE_TF_DELAY=<seconds per simulated step> (UI development: makes apply/destroy
take a while and print progress like the real thing).
"""

import json
import os
import re
import sys
import time
from pathlib import Path

DELAY = float(os.environ.get("FAKE_TF_DELAY", "0"))

AWS_STEPS = [
    "module.harvester_node.aws_vpc.vpc",
    "module.harvester_node.aws_security_group.sg",
    "module.harvester_node.aws_s3_object.vhd",
    "module.harvester_node.aws_ebs_snapshot_import.opensuse_snapshot",
    "module.harvester_node.aws_instance.instance",
    "null_resource.harvester_node_startup",
]

DO_STEPS = [
    "module.harvester_node.digitalocean_vpc.vpc",
    "module.harvester_node.digitalocean_droplet.harvester",
    "module.harvester_node.digitalocean_volume.data",
    "module.harvester_node.digitalocean_firewall.fw",
    "null_resource.harvester_node_startup",
]


def progress(verb: str, is_do: bool = False) -> None:
    """Print Terraform-like progress lines, slowly when FAKE_TF_DELAY is set."""
    if not DELAY:
        return
    steps = DO_STEPS if is_do else AWS_STEPS
    for step in steps:
        print(f"{step}: {verb}...", flush=True)
        for i in range(1, 3):
            time.sleep(DELAY)
            print(f"{step}: Still {verb.lower()}... [{i * 10}s elapsed]", flush=True)
        print(f"{step}: {verb} complete", flush=True)

STATE = Path("terraform.tfstate")


def prefix() -> str:
    text = Path("terraform.tfvars").read_text()
    return re.search(r'^\s*prefix\s*=\s*"([^"]*)"', text, re.MULTILINE).group(1)


def main() -> int:
    cmd = sys.argv[1]
    if cmd == "init":
        Path(".terraform/providers").mkdir(parents=True, exist_ok=True)
        Path(".terraform/providers/huge-provider-binary").write_bytes(b"x" * 1024)
        Path(".terraform.lock.hcl").write_text("# lock\n")
        print("Terraform has been successfully initialized!")
        return 0

    has_aws_creds = bool(os.environ.get("AWS_ACCESS_KEY_ID") and os.environ.get("AWS_SECRET_ACCESS_KEY"))
    has_do_creds = False
    if Path("terraform.tfvars").exists():
        tfvars_text = Path("terraform.tfvars").read_text()
        m = re.search(r'^\s*do_token\s*=\s*"([^"]+)"', tfvars_text, re.MULTILINE)
        if m and m.group(1):
            has_do_creds = True

    if not has_aws_creds and not has_do_creds:
        print("Error: No valid credential sources found")
        return 1

    if cmd == "apply":
        p = prefix()
        key = Path(f"{p}-ssh_private_key.pem")
        key.write_text("-----BEGIN FAKE KEY-----\n")
        key.chmod(0o600)
        is_do = has_do_creds and not has_aws_creds
        res_name = "digitalocean_droplet.harvester" if is_do else "aws_instance.harvester"
        print(f"{res_name}: Creating...")
        progress("Creating", is_do=is_do)
        if os.environ.get("FAKE_TF_FAIL_APPLY"):
            STATE.write_text(json.dumps({"resources": [res_name]}))
            print("Error: timeout while waiting for Harvester")
            return 1
        Path(f"{p}_kube_config.yml").write_text(f"apiVersion: v1\nclusters: [{p}]\n")
        STATE.write_text(json.dumps({"resources": [res_name, "local_file.kube_config_yaml"]}))
        print("Apply complete! Resources: 2 added, 0 changed, 0 destroyed.")
        return 0

    if cmd == "output":
        p = prefix()
        print(json.dumps({
            "harvester_url": {"value": f"https://{p}.1.2.3.4.sslip.io", "sensitive": False, "type": "string"},
            "harvester_password": {"value": "super-secret", "sensitive": True, "type": "string"},
        }))
        return 0

    if cmd == "destroy":
        p = prefix()
        if not Path(f"{p}-ssh_private_key.pem").exists():
            print("Error: open ssh_private_key.pem: no such file or directory")
            return 1
        if not STATE.exists():
            print("Error: no state")
            return 1
        is_do = has_do_creds and not has_aws_creds
        print(f"destroying {json.loads(STATE.read_text())['resources']}")
        progress("Destroying", is_do=is_do)
        if os.environ.get("FAKE_TF_FAIL_DESTROY"):
            print("Error: DependencyViolation")
            return 1
        STATE.write_text(json.dumps({"resources": []}))
        print("Destroy complete!")
        return 0

    print(f"fake terraform: unsupported command {cmd}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
