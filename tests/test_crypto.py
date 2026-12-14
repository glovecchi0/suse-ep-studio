import base64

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


def test_master_key_from_the_environment(tmp_path, monkeypatch):
    path = tmp_path / "master.key"
    key = base64.b64encode(crypto.generate_key()).decode()
    monkeypatch.setenv("EP_STUDIO_MASTER_KEY", key)
    # From a Secret: no file is created next to the data.
    assert crypto.init_master_key(path) is False and not path.exists()
    assert crypto.load_master_key(path) == base64.b64decode(key)
    # Moving an existing key into the Secret: the leftover file may be the same key...
    path.write_text(key)
    assert crypto.load_master_key(path) == base64.b64decode(key)
    # ...but never another one.
    path.write_text(base64.b64encode(crypto.generate_key()).decode())
    with pytest.raises(crypto.CryptoError, match="two different master keys"):
        crypto.load_master_key(path)
    monkeypatch.setenv("EP_STUDIO_MASTER_KEY", "not base64!")
    with pytest.raises(crypto.CryptoError, match="EP_STUDIO_MASTER_KEY is not valid base64"):
        crypto.load_master_key(tmp_path / "none.key")


def test_wrong_master_key_stops_the_studio(settings, monkeypatch, capsys):
    from ep_studio.cli import main
    from ep_studio.engine import Engine

    right = settings.master_key_file.read_text()
    settings.master_key_file.unlink()
    monkeypatch.setenv("EP_STUDIO_MASTER_KEY", right)
    Engine.init_home(settings)  # the same key, now from the environment: fine
    assert not settings.master_key_file.exists()

    monkeypatch.setenv("EP_STUDIO_MASTER_KEY", base64.b64encode(crypto.generate_key()).decode())
    with pytest.raises(crypto.CryptoError, match="not the one the Studio's data was encrypted with"):
        Engine.init_home(settings)
    assert main(["init"]) == 2
    assert "not the one the Studio's data was encrypted with" in capsys.readouterr().err
