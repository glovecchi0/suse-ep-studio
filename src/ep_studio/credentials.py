"""Parse AWS credentials pasted from the AWS access portal (or a credentials file)."""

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
