"""Encryption helpers (AES-256-GCM with envelope encryption).

- A single master key protects everything. Locally it lives in a 0600 file;
  on Kubernetes it comes from a Secret via EP_STUDIO_MASTER_KEY, and no file is created.
- Each deployment gets its own random data key (DEK). The DEK encrypts the
  workdir archive, logs and outputs; the master key only encrypts ("wraps") DEKs.
- Every ciphertext is bound to a context string (AAD), so a blob of one
  deployment cannot be swapped in for another without decryption failing.
"""

from __future__ import annotations

import base64
import os
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

KEY_SIZE = 32  # 256-bit keys
NONCE_SIZE = 12
FORMAT_VERSION = b"\x01"


class CryptoError(Exception):
    pass


def generate_key() -> bytes:
    return AESGCM.generate_key(bit_length=KEY_SIZE * 8)


def encrypt(key: bytes, plaintext: bytes, context: str) -> bytes:
    """Return version || nonce || ciphertext+tag."""
    nonce = os.urandom(NONCE_SIZE)
    ciphertext = AESGCM(key).encrypt(nonce, plaintext, context.encode())
    return FORMAT_VERSION + nonce + ciphertext


def decrypt(key: bytes, blob: bytes, context: str) -> bytes:
    if not blob.startswith(FORMAT_VERSION):
        raise CryptoError("unknown encryption format")
    nonce = blob[1 : 1 + NONCE_SIZE]
    ciphertext = blob[1 + NONCE_SIZE :]
    try:
        return AESGCM(key).decrypt(nonce, ciphertext, context.encode())
    except InvalidTag as exc:
        raise CryptoError("decryption failed: wrong key, wrong context or tampered data") from exc


MASTER_KEY_ENV = "EP_STUDIO_MASTER_KEY"


def init_master_key(path: Path) -> bool:
    """Create the master key file (0600) if missing. Returns True if it was created. Never prints the key.

    With EP_STUDIO_MASTER_KEY set nothing is created: the key lives outside the data (a Kubernetes
    Secret), and a file next to the data would defeat that.
    """
    if os.environ.get(MASTER_KEY_ENV) is not None or path.exists():
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(base64.b64encode(generate_key()))
    return True


def load_master_key(path: Path) -> bytes:
    """Read the master key from EP_STUDIO_MASTER_KEY (base64) or from the key file."""
    raw = os.environ.get(MASTER_KEY_ENV)
    if raw is None:
        if not path.exists():
            raise CryptoError(f"master key not found at {path}: run 'studio init' first")
        return _decode_key(path.read_text(), str(path))
    key = _decode_key(raw, MASTER_KEY_ENV)
    # Moving the key out of the data folder: a leftover file must be the same key, then deleted.
    if path.exists() and _decode_key(path.read_text(), str(path)) != key:
        raise CryptoError(
            f"{MASTER_KEY_ENV} and {path} hold two different master keys: keep the one the data was "
            f"encrypted with in {MASTER_KEY_ENV}, then delete {path}"
        )
    return key


def _decode_key(raw: str, source: str) -> bytes:
    try:
        key = base64.b64decode(raw.strip(), validate=True)
    except ValueError as exc:
        raise CryptoError(f"master key in {source} is not valid base64") from exc
    if len(key) != KEY_SIZE:
        raise CryptoError(f"master key in {source} must be {KEY_SIZE} bytes")
    return key


# Encrypted with the master key once, then checked at every start: a wrong key (e.g. a Secret restored
# from the wrong copy) stops the Studio at once instead of failing on every lab later.
KEY_CHECK_PLAINTEXT = b"ep-studio master key check"
KEY_CHECK_CONTEXT = "key-check"


def make_key_check(key: bytes) -> bytes:
    return encrypt(key, KEY_CHECK_PLAINTEXT, KEY_CHECK_CONTEXT)


def key_matches(key: bytes, check: bytes) -> bool:
    try:
        return decrypt(key, check, KEY_CHECK_CONTEXT) == KEY_CHECK_PLAINTEXT
    except CryptoError:
        return False
