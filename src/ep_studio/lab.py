"""The simplified lab definition used by the UI: 4 inputs, everything else = harvester-cloud defaults.

The Studio generates the Harvester password and join token per deployment, so a
lab reachable from the internet never runs with the public example values.
"""

from __future__ import annotations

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


class LabError(ValueError):
    pass


@dataclass(frozen=True)
class LabSpec:
    prefix: str
    region: str
    spot_instance: bool
    harvester_node_count: int

    def validate(self) -> None:
        errors = []
        if not PREFIX_RE.match(self.prefix) or "--" in self.prefix:
            errors.append("prefix: 3-20 chars, lowercase letters, digits and single '-', start with a letter")
        if self.region not in REGIONS:
            errors.append(f"region: must be one of {', '.join(REGIONS)}")
        if self.harvester_node_count not in NODE_COUNTS:
            errors.append("harvester_node_count: must be 1, 3 or 5")
        if errors:
            raise LabError("; ".join(errors))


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
    )


def read_lab_secrets(tfvars_text: str) -> dict[str, str]:
    """Extract the generated Harvester password/token back from a tfvars (for the UI 'reveal')."""
    out = {}
    for key in ("harvester_password", "harvester_first_node_token"):
        match = re.search(rf'^\s*{key}\s*=\s*"([^"]*)"', tfvars_text, re.MULTILINE)
        if match:
            out[key] = match.group(1)
    return out
