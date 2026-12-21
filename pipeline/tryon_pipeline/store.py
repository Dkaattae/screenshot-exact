"""Where a run keeps its files: an S3 bucket (Nebius Object Storage) or a local folder.

Keys look like runs/<run_id>/<record_id>/still-front-a1.png. The video Job sees the same keys
under /data, because the bucket is mounted there.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Protocol

from tryon_pipeline.config import Settings


class Store(Protocol):
    def put(self, key: str, data: bytes, content_type: str = "application/octet-stream") -> None: ...
    def get(self, key: str) -> bytes | None: ...
    def exists(self, key: str) -> bool: ...
    def where(self, key: str) -> str: ...


def put_json(store: Store, key: str, value: Any) -> None:
    store.put(key, json.dumps(value, indent=2, default=str).encode(), "application/json")


def get_json(store: Store, key: str) -> Any | None:
    data = store.get(key)
    return None if data is None else json.loads(data)


class LocalStore:
    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    def _path(self, key: str) -> Path:
        path = (self.root / key).resolve()
        if not path.is_relative_to(self.root.resolve()):
            raise ValueError(f"key outside the store: {key}")
        return path

    def put(self, key: str, data: bytes, content_type: str = "application/octet-stream") -> None:
        path = self._path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".part")
        tmp.write_bytes(data)
        tmp.replace(path)  # never leave a half-written file under the real name

    def get(self, key: str) -> bytes | None:
        path = self._path(key)
        return path.read_bytes() if path.exists() else None

    def exists(self, key: str) -> bool:
        return self._path(key).exists()

    def where(self, key: str) -> str:
        return str(self._path(key))


class S3Store:
    def __init__(self, bucket: str, endpoint_url: str | None, region: str | None) -> None:
        import boto3

        self.bucket = bucket
        self.s3 = boto3.client("s3", endpoint_url=endpoint_url, region_name=region)
        self.s3.head_bucket(Bucket=bucket)

    def put(self, key: str, data: bytes, content_type: str = "application/octet-stream") -> None:
        self.s3.put_object(Bucket=self.bucket, Key=key, Body=data, ContentType=content_type)

    def get(self, key: str) -> bytes | None:
        from botocore.exceptions import ClientError

        try:
            obj = self.s3.get_object(Bucket=self.bucket, Key=key)
        except ClientError as e:
            if e.response["Error"]["Code"] in {"NoSuchKey", "404"}:
                return None
            raise
        with obj["Body"] as body:
            return body.read()

    def exists(self, key: str) -> bool:
        from botocore.exceptions import ClientError

        try:
            self.s3.head_object(Bucket=self.bucket, Key=key)
            return True
        except ClientError as e:
            if e.response["Error"]["Code"] in {"NoSuchKey", "404", "NotFound"}:
                return False
            raise

    def where(self, key: str) -> str:
        return f"s3://{self.bucket}/{key}"


def make_store(settings: Settings, *, local: bool = False) -> Store:
    if settings.bucket and not local:
        return S3Store(settings.bucket, settings.s3_endpoint, settings.s3_region)
    return LocalStore(settings.local_dir)
