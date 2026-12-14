"""Parse cloud credentials (AWS pasted from portal/credentials file, DigitalOcean API token)."""

from __future__ import annotations

import re

_ENV_KEYS = {
    "AWS_ACCESS_KEY_ID": "access_key_id",
    "AWS_SECRET_ACCESS_KEY": "secret_access_key",
    "AWS_SESSION_TOKEN": "session_token",
}
_FILE_KEYS = {
    "aws_access_key_id": "access_key_id",
    "aws_secret_access_key": "secret_access_key",
    "aws_session_token": "session_token",
}

# export AWS_X="value" | AWS_X=value | $Env:AWS_X="value" | set AWS_X=value
_ENV_LINE = re.compile(r"""^\s*(?:export\s+|set\s+|\$Env:)?(AWS_[A-Z_]+)\s*=\s*["']?([^"'\s]+)["']?\s*$""", re.IGNORECASE)
# aws_x = value  (the "[profile]" block of ~/.aws/credentials)
_FILE_LINE = re.compile(r"^\s*(aws_[a-z_]+)\s*=\s*(\S+)\s*$")

# DigitalOcean token patterns:
# export DO_TOKEN="dop_v1_..." | DIGITALOCEAN_TOKEN=... | do_token = "..."
_DO_ENV_LINE = re.compile(
    r"""^\s*(?:export\s+|set\s+|\$Env:)?(?:DIGITALOCEAN_TOKEN|DIGITALOCEAN_ACCESS_TOKEN|DO_TOKEN|do_token)\s*=\s*["']?([^"'\s]+)["']?\s*$""",
    re.IGNORECASE | re.MULTILINE,
)


def parse_credentials_text(text: str) -> dict[str, str]:
    """Return {access_key_id, secret_access_key, session_token?} from any of the portal formats."""
    found: dict[str, str] = {}
    for line in text.splitlines():
        if m := _ENV_LINE.match(line):
            key = _ENV_KEYS.get(m.group(1).upper())
        elif m := _FILE_LINE.match(line):
            key = _FILE_KEYS.get(m.group(1).lower())
        else:
            continue
        if key:
            found[key] = m.group(2)
    return found


def parse_do_token(text: str) -> str | None:
    """Return DigitalOcean API token if present in text (assignment or standalone token)."""
    text = text.strip()
    if not text:
        return None
    if m := _DO_ENV_LINE.search(text):
        return m.group(1).strip("\"'")
    lines = [line.strip() for line in text.splitlines() if line.strip() and not line.strip().startswith("#")]
    if len(lines) == 1:
        candidate = lines[0].strip("\"'")
        if " " not in candidate and "=" not in candidate:
            if candidate.startswith(("dop_v1_", "doo_v1_")) or len(candidate) >= 16:
                return candidate
    return None

