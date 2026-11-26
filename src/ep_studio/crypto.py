"""Encryption helpers (AES-256-GCM with envelope encryption).

- A single master key protects everything. Locally it lives in a 0600 file;
  on Kubernetes it will come from a Secret via EP_STUDIO_MASTER_KEY.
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


def init_master_key(path: Path) -> bool:
    """Create the master key file (0600) if missing. Returns True if it was created. Never prints the key."""
    if path.exists():
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(base64.b64encode(generate_key()))
    return True


def load_master_key(path: Path) -> bytes:
    """Read the master key from EP_STUDIO_MASTER_KEY (base64) or from the key file."""
    raw = os.environ.get("EP_STUDIO_MASTER_KEY")
    if raw is None:
        if not path.exists():
            raise CryptoError(f"master key not found at {path}: run 'studio init' first")
        raw = path.read_text().strip()
    try:
        key = base64.b64decode(raw, validate=True)
    except ValueError as exc:
        raise CryptoError("master key is not valid base64") from exc
    if len(key) != KEY_SIZE:
        raise CryptoError(f"master key must be {KEY_SIZE} bytes")
    return key
