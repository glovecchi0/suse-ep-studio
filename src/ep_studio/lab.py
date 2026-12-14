"""The simplified lab definition used by the UI: 4 inputs, everything else = harvester-cloud defaults.

The Studio generates the Harvester password and join token per deployment, so a
lab reachable from the internet never runs with the public example values.
"""

from __future__ import annotations

import re
import secrets
import string
from dataclasses import dataclass

# Regions offered in the UI.
AWS_REGIONS = ("eu-central-1", "eu-west-1", "us-east-1", "us-east-2", "us-west-2")
DO_REGIONS = ("fra1", "ams3", "lon1", "nyc1", "nyc2", "nyc3", "sfo2", "sfo3", "sgp1", "tor1", "blr1", "syd1")
PROVIDER_REGIONS = {
    "aws": AWS_REGIONS,
    "digitalocean": DO_REGIONS,
}
REGIONS = AWS_REGIONS
NODE_COUNTS = (1, 3, 5)
CLUSTER_SIZES = ("small", "medium")
DEFAULT_HARVESTER_VERSION = "v1.9.1"

# The prefix ends up in AWS / DO names and in the sslip.io hostname.
PREFIX_RE = re.compile(r"^[a-z][a-z0-9-]{1,18}[a-z0-9]$")


class LabError(ValueError):
    pass


@dataclass(frozen=True)
class LabSpec:
    prefix: str
    region: str
    spot_instance: bool
    harvester_node_count: int
    provider: str = "aws"
    harvester_cluster_size: str = "small"
    data_disk_count: int = 1
    data_disk_size: int = 350
    harvester_version: str = DEFAULT_HARVESTER_VERSION
    harvester_airgapped: bool = False
    harvester_witness_node: bool = False

    def validate(self) -> None:
        errors = []
        if not PREFIX_RE.match(self.prefix) or "--" in self.prefix:
            errors.append("prefix: 3-20 chars, lowercase letters, digits and single '-', start with a letter")
        if self.provider not in PROVIDER_REGIONS:
            errors.append("provider: must be 'aws' or 'digitalocean'")
        valid_regions = PROVIDER_REGIONS.get(self.provider, AWS_REGIONS)
        if self.region not in valid_regions:
            errors.append(f"region: must be one of {', '.join(valid_regions)}")
        if self.harvester_node_count not in NODE_COUNTS:
            errors.append("harvester_node_count: must be 1, 3 or 5")
        if self.harvester_cluster_size not in CLUSTER_SIZES:
            errors.append("harvester_cluster_size: must be 'small' or 'medium'")
        if self.data_disk_count < 1:
            errors.append("data_disk_count: must be at least 1")
        if self.data_disk_size < 10:
            errors.append("data_disk_size: must be at least 10 GB")
        if not self.harvester_version or not self.harvester_version.startswith("v"):
            errors.append("harvester_version: must start with 'v' (e.g. v1.9.1)")
        if self.harvester_witness_node and self.harvester_node_count != 3:
            errors.append("harvester_witness_node: when true, harvester_node_count must be 3")
        if errors:
            raise LabError("; ".join(errors))


def generate_secret(length: int = 20) -> str:
    """Random alphanumeric secret with at least one lowercase, one uppercase and one digit."""
    alphabet = string.ascii_letters + string.digits
    while True:
        value = "".join(secrets.choice(alphabet) for _ in range(length))
        if any(c.islower() for c in value) and any(c.isupper() for c in value) and any(c.isdigit() for c in value):
            return value


def build_tfvars(spec: LabSpec, harvester_password: str, join_token: str, do_token: str | None = None) -> str:
    spec.validate()
    lines = [
        f'prefix                     = "{spec.prefix}"',
        f'region                     = "{spec.region}"',
    ]
    if spec.provider == "aws":
        lines.append(f"spot_instance              = {'true' if spec.spot_instance else 'false'}")
    lines.extend([
        f"harvester_node_count       = {spec.harvester_node_count}",
        f'harvester_cluster_size     = "{spec.harvester_cluster_size}"',
        f"data_disk_count            = {spec.data_disk_count}",
        f"data_disk_size             = {spec.data_disk_size}",
        f'harvester_version          = "{spec.harvester_version}"',
        f"harvester_airgapped        = {'true' if spec.harvester_airgapped else 'false'}",
        f"harvester_witness_node     = {'true' if spec.harvester_witness_node else 'false'}",
        f'harvester_password         = "{harvester_password}"',
        f'harvester_first_node_token = "{join_token}"',
    ])
    if spec.provider == "digitalocean" and do_token:
        lines.append(f'do_token                   = "{do_token}"')
    return "\n".join(lines) + "\n"


def read_lab_secrets(tfvars_text: str) -> dict[str, str]:
    """Extract the generated Harvester password/token back from a tfvars (for the UI 'reveal')."""
    out = {}
    for key in ("harvester_password", "harvester_first_node_token"):
        match = re.search(rf'^\s*{key}\s*=\s*"([^"]*)"', tfvars_text, re.MULTILINE)
        if match:
            out[key] = match.group(1)
    return out
