"""The simplified lab definition used by the UI: 4 inputs and the allowed IPs, everything else =
harvester-cloud defaults.

The Studio generates the Harvester password and join token per deployment, so a
lab reachable from the internet never runs with the public example values.
"""

from __future__ import annotations

import ipaddress
import re
import secrets
import string
from dataclasses import dataclass

# Regions offered in the UI. eu-central-1 is the one validated on real runs;
# extend the list once m8i instances are confirmed in other regions.
REGIONS = ("eu-central-1", "eu-west-1", "us-east-1", "us-east-2", "us-west-2")
NODE_COUNTS = (1, 3, 5)

# The prefix ends up in AWS names (S3 bucket "opensuse-vhd-<prefix>", IAM role
# "<prefix>-vmimport", key pair) and in the sslip.io hostname.
PREFIX_RE = re.compile(r"^[a-z][a-z0-9-]{1,18}[a-z0-9]$")

# harvester-cloud's variable for the lab's firewall: who may reach SSH (22), HTTP (80), the Kubernetes
# API (6443) and the VM consoles (6080). HTTPS (443) is open to everybody anyway. Unset, harvester-cloud
# allows only the public IP Terraform runs from; set, the list REPLACES that IP, so the Studio always
# adds its own (see engine.Engine.apply).
ALLOWED_IPS_VAR = "public_ip_source_addresses"
# Each address becomes one rule per port (4) in one AWS security group (60 rules at most), and the
# Studio adds its own: 10 is a safe limit.
MAX_ALLOWED_IPS = 10


class LabError(ValueError):
    pass


@dataclass(frozen=True)
class LabSpec:
    prefix: str
    region: str
    spot_instance: bool
    harvester_node_count: int
    # Extra addresses allowed through the lab's firewall, as normalised CIDRs (see parse_allowed_ips).
    allowed_ips: tuple[str, ...] = ()

    def validate(self) -> None:
        errors = []
        if not PREFIX_RE.match(self.prefix) or "--" in self.prefix:
            errors.append("prefix: 3-20 chars, lowercase letters, digits and single '-', start with a letter")
        if self.region not in REGIONS:
            errors.append(f"region: must be one of {', '.join(REGIONS)}")
        if self.harvester_node_count not in NODE_COUNTS:
            errors.append("harvester_node_count: must be 1, 3 or 5")
        try:
            parse_allowed_ips(self.allowed_ips)
        except LabError as exc:
            errors.append(str(exc))
        if errors:
            raise LabError("; ".join(errors))


def parse_allowed_ips(text: str | list[str] | tuple[str, ...]) -> tuple[str, ...]:
    """Turn "1.2.3.4, 5.6.7.0/24" (or a list) into ("1.2.3.4/32", "5.6.7.0/24"): IPv4 only, no duplicates.

    Separators: commas, spaces or new lines. A single address becomes a /32; host bits of a network are
    dropped (5.6.7.8/24 -> 5.6.7.0/24), as AWS would do.
    """
    items = text if isinstance(text, (list, tuple)) else [text]
    out: list[str] = []
    for item in items:
        for token in re.split(r"[\s,;]+", str(item).strip()):
            if not token:
                continue
            try:
                net = ipaddress.ip_network(token, strict=False)
            except ValueError:
                raise LabError(
                    f"allowed_ips: {token!r} is not an IPv4 address or network (e.g. 203.0.113.10 or 198.51.100.0/24)"
                ) from None
            if net.version != 4:
                raise LabError(f"allowed_ips: {token!r} is IPv6, harvester-cloud accepts IPv4 only")
            cidr = str(net)
            if cidr not in out:
                out.append(cidr)
    if len(out) > MAX_ALLOWED_IPS:
        raise LabError(f"allowed_ips: at most {MAX_ALLOWED_IPS} addresses or networks")
    return tuple(out)


def read_allowed_ips(tfvars_text: str) -> tuple[str, ...]:
    """The addresses a tfvars sets in public_ip_source_addresses (empty when unset or [])."""
    match = re.search(rf"^\s*{ALLOWED_IPS_VAR}\s*=\s*\[([^\]]*)\]", tfvars_text, re.MULTILINE)
    if not match:
        return ()
    return parse_allowed_ips(re.findall(r'"([^"]*)"', match.group(1)))


def allowed_ips_tfvars(cidrs: tuple[str, ...] | list[str]) -> str:
    quoted = ", ".join(f'"{c}"' for c in cidrs)
    return f"{ALLOWED_IPS_VAR} = [{quoted}]\n"


def generate_secret(length: int = 20) -> str:
    """Random alphanumeric secret with at least one lowercase, one uppercase and one digit."""
    alphabet = string.ascii_letters + string.digits
    while True:
        value = "".join(secrets.choice(alphabet) for _ in range(length))
        if any(c.islower() for c in value) and any(c.isupper() for c in value) and any(c.isdigit() for c in value):
            return value


def build_tfvars(spec: LabSpec, harvester_password: str, join_token: str) -> str:
    spec.validate()
    return (
        f'prefix                     = "{spec.prefix}"\n'
        f'region                     = "{spec.region}"\n'
        f"spot_instance              = {'true' if spec.spot_instance else 'false'}\n"
        f"harvester_node_count       = {spec.harvester_node_count}\n"
        f'harvester_password         = "{harvester_password}"\n'
        f'harvester_first_node_token = "{join_token}"\n'
    ) + (allowed_ips_tfvars(spec.allowed_ips) if spec.allowed_ips else "")


def read_lab_secrets(tfvars_text: str) -> dict[str, str]:
    """Extract the generated Harvester password/token back from a tfvars (for the UI 'reveal')."""
    out = {}
    for key in ("harvester_password", "harvester_first_node_token"):
        match = re.search(rf'^\s*{key}\s*=\s*"([^"]*)"', tfvars_text, re.MULTILINE)
        if match:
            out[key] = match.group(1)
    return out
