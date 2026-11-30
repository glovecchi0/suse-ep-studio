"""Time to live (TTL) of a lab: after it, the Studio destroys the lab automatically.

A TTL is written as a number plus a unit: `90m`, `8h`, `24h`, `3d`. Every new lab gets
DEFAULT_TTL unless another one is chosen; it can be extended later. The clock starts
when the lab is created (deploy included, ~25 minutes).
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

DEFAULT_TTL = "24h"
# Longest TTL accepted, also when extending: a lab can never be set to live more than this from now.
MAX_TTL = timedelta(days=30)
# Choices offered by the web UI (the CLI and the API accept any value up to MAX_TTL).
UI_CHOICES = ("4h", "8h", "24h", "3d", "7d")
# The web UI warns when a lab expires within this time.
WARN_BEFORE = timedelta(hours=1)

_TTL_RE = re.compile(r"^\s*(\d+)\s*([mhd])\s*$")
_UNITS = {"m": "minutes", "h": "hours", "d": "days"}


class TTLError(ValueError):
    pass


def parse_ttl(text: str) -> timedelta:
    """'24h' -> timedelta(hours=24). Raises TTLError for anything else."""
    match = _TTL_RE.match(text or "")
    if not match:
        raise TTLError(f"invalid TTL {text!r}: use a number and a unit, e.g. 90m, 8h, 24h, 3d")
    value = timedelta(**{_UNITS[match.group(2)]: int(match.group(1))})
    if value <= timedelta(0):
        raise TTLError("TTL must be greater than zero")
    if value > MAX_TTL:
        raise TTLError(f"TTL {text!r} is longer than the maximum ({MAX_TTL.days}d)")
    return value


def now() -> datetime:
    return datetime.now(UTC).replace(microsecond=0)


def expires_at(ttl: str, start: datetime | None = None) -> str:
    """ISO timestamp (UTC) `ttl` after `start` (default: now)."""
    return ((start or now()) + parse_ttl(ttl)).isoformat()


def extended(current: str | None, ttl: str) -> str:
    """New expiry when extending by `ttl`: added to the current expiry, or to now if already expired.

    Capped at MAX_TTL from now.
    """
    base = now()
    if current:
        base = max(base, datetime.fromisoformat(current))
    new = base + parse_ttl(ttl)
    return min(new, now() + MAX_TTL).isoformat()


def is_expired(expiry: str | None, at: datetime | None = None) -> bool:
    return expiry is not None and datetime.fromisoformat(expiry) <= (at or now())


def remaining(expiry: str | None, at: datetime | None = None) -> str:
    """Human 'expires in' text: '2h 15m', '3d 4h', 'expired', or 'no TTL'."""
    if expiry is None:
        return "no TTL"
    seconds = int((datetime.fromisoformat(expiry) - (at or now())).total_seconds())
    if seconds <= 0:
        return "expired"
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    minutes = rest // 60
    if days:
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {minutes}m"
    return f"{max(minutes, 1)}m"


def expires_soon(expiry: str | None, at: datetime | None = None) -> bool:
    if expiry is None:
        return False
    left = datetime.fromisoformat(expiry) - (at or now())
    return timedelta(0) < left <= WARN_BEFORE
