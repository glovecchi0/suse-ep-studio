import pytest

from ep_studio import crypto


def test_roundtrip():
    key = crypto.generate_key()
    blob = crypto.encrypt(key, b"state", "workdir:a")
    assert b"state" not in blob
    assert crypto.decrypt(key, blob, "workdir:a") == b"state"


def test_wrong_context_is_rejected():
    # A blob of deployment A cannot be decrypted as deployment B.
    key = crypto.generate_key()
    blob = crypto.encrypt(key, b"state", "workdir:a")
    with pytest.raises(crypto.CryptoError):
        crypto.decrypt(key, blob, "workdir:b")


def test_tampering_is_detected():
    key = crypto.generate_key()
    blob = bytearray(crypto.encrypt(key, b"state", "ctx"))
    blob[-1] ^= 1
    with pytest.raises(crypto.CryptoError):
        crypto.decrypt(key, bytes(blob), "ctx")


def test_master_key_file_is_private_and_not_overwritten(tmp_path):
    path = tmp_path / "master.key"
    assert crypto.init_master_key(path) is True
    assert path.stat().st_mode & 0o777 == 0o600
    first = crypto.load_master_key(path)
    assert crypto.init_master_key(path) is False
    assert crypto.load_master_key(path) == first
