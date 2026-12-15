"""Blob storage for encrypted archives and logs.

Only opaque, already-encrypted bytes go through here. LocalStorage writes to a
folder (CLI, local web UI, demo); S3Storage writes to an S3 bucket (Garage, on
Kubernetes). make_storage picks one from the settings.
"""

from __future__ import annotations

import os
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from .config import Settings


class Storage(Protocol):
    def put(self, key: str, data: bytes) -> None: ...
    def get(self, key: str) -> bytes: ...
    def delete(self, key: str) -> None: ...
    def exists(self, key: str) -> bool: ...


def check_key(key: str) -> PurePosixPath:
    parts = PurePosixPath(key).parts
    if not parts or key.startswith("/") or ".." in parts:
        raise ValueError(f"invalid storage key: {key!r}")
    return PurePosixPath(*parts)


class LocalStorage:
    def __init__(self, root: Path) -> None:
        self.root = root

    def _path(self, key: str) -> Path:
        return self.root.joinpath(*check_key(key).parts)

    def put(self, key: str, data: bytes) -> None:
        # Write to a temp file then rename: a crash never leaves a half-written archive.
        path = self._path(key)
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = path.with_name(path.name + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)

    def get(self, key: str) -> bytes:
        return self._path(key).read_bytes()

    def delete(self, key: str) -> None:
        self._path(key).unlink(missing_ok=True)

    def exists(self, key: str) -> bool:
        return self._path(key).exists()


class S3Storage:
    """An S3 bucket (Garage). A put is a single PUT: the object appears whole or not at all."""

    def __init__(self, client, bucket: str, prefix: str = "") -> None:
        self.client = client
        self.bucket = bucket
        self.prefix = prefix.strip("/")

    def _key(self, key: str) -> str:
        key = str(check_key(key))
        return f"{self.prefix}/{key}" if self.prefix else key

    def put(self, key: str, data: bytes) -> None:
        self.client.put_object(Bucket=self.bucket, Key=self._key(key), Body=data)

    def get(self, key: str) -> bytes:
        try:
            return self.client.get_object(Bucket=self.bucket, Key=self._key(key))["Body"].read()
        except self.client.exceptions.NoSuchKey:
            raise FileNotFoundError(key) from None  # as LocalStorage

    def delete(self, key: str) -> None:
        self.client.delete_object(Bucket=self.bucket, Key=self._key(key))  # no error if missing

    def exists(self, key: str) -> bool:
        from botocore.exceptions import ClientError

        try:
            self.client.head_object(Bucket=self.bucket, Key=self._key(key))
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") in ("404", "NoSuchKey", "NotFound"):
                return False
            raise
        return True


def make_storage(settings: Settings) -> Storage:
    """S3 (Garage) when EP_STUDIO_S3_ENDPOINT is set, else a folder under the Studio home."""
    if not settings.s3_endpoint:
        return LocalStorage(settings.storage_dir)
    missing = [name for name, value in (("EP_STUDIO_S3_BUCKET", settings.s3_bucket),
                                        ("EP_STUDIO_S3_ACCESS_KEY_ID", settings.s3_access_key_id),
                                        ("EP_STUDIO_S3_SECRET_ACCESS_KEY", settings.s3_secret_access_key))
               if not value]
    if missing:
        raise ValueError(f"EP_STUDIO_S3_ENDPOINT is set but {', '.join(missing)} not")
    import boto3
    from botocore.config import Config

    client = boto3.client(
        "s3",
        endpoint_url=settings.s3_endpoint,
        region_name=settings.s3_region,
        # Explicit credentials: boto3 must not pick up AWS_* or ~/.aws (the machine's identity).
        aws_access_key_id=settings.s3_access_key_id,
        aws_secret_access_key=settings.s3_secret_access_key,
        config=Config(s3={"addressing_style": "path"}, retries={"max_attempts": 5, "mode": "standard"}),
    )
    return S3Storage(client, settings.s3_bucket, settings.s3_prefix)
