"""TTL parsing and expiry arithmetic (pure functions, no I/O)."""

from datetime import UTC, datetime, timedelta

import pytest

from ep_studio import ttl

T0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


@pytest.mark.parametrize(("text", "expected"), [
    ("90m", timedelta(minutes=90)), ("8h", timedelta(hours=8)), ("24h", timedelta(hours=24)),
    ("3d", timedelta(days=3)), (" 30d ", timedelta(days=30)),
])
def test_parse_valid(text, expected):
    assert ttl.parse_ttl(text) == expected


@pytest.mark.parametrize("text", ["", "24", "h", "1w", "-1h", "0h", "31d", "1.5h", "24 hours"])
def test_parse_invalid(text):
    with pytest.raises(ttl.TTLError):
        ttl.parse_ttl(text)


def test_extend_adds_to_current_expiry_or_to_now(monkeypatch):
    monkeypatch.setattr(ttl, "now", lambda: T0)
    future = (T0 + timedelta(hours=2)).isoformat()
    past = (T0 - timedelta(hours=5)).isoformat()
    assert ttl.extended(future, "24h") == (T0 + timedelta(hours=26)).isoformat()
    assert ttl.extended(past, "24h") == (T0 + timedelta(hours=24)).isoformat()   # expired: from now
    assert ttl.extended(None, "8h") == (T0 + timedelta(hours=8)).isoformat()     # no TTL yet
    # Never more than MAX_TTL from now, however many times it is extended.
    near_max = (T0 + timedelta(days=29)).isoformat()
    assert ttl.extended(near_max, "7d") == (T0 + ttl.MAX_TTL).isoformat()


def test_remaining_and_warnings():
    def at(**delta):
        return (T0 + timedelta(**delta)).isoformat()

    assert ttl.remaining(None, T0) == "no TTL"
    assert ttl.remaining(at(minutes=-1), T0) == "expired"
    assert ttl.remaining(at(seconds=30), T0) == "1m"
    assert ttl.remaining(at(minutes=45), T0) == "45m"
    assert ttl.remaining(at(hours=2, minutes=15), T0) == "2h 15m"
    assert ttl.remaining(at(days=3, hours=4), T0) == "3d 4h"
    assert ttl.expires_soon(at(minutes=30), T0) and not ttl.expires_soon(at(hours=2), T0)
    assert not ttl.expires_soon(at(minutes=-1), T0)  # already expired is not "soon"
    assert ttl.is_expired(at(seconds=0), T0) and not ttl.is_expired(None, T0)
