"""Private Cloudflare archive access for day-pack reads and writes."""

from __future__ import annotations

import logging
import os
from typing import Any

log = logging.getLogger(__name__)


def archive_credentials_ready() -> bool:
    return bool(
        (os.environ.get("R2_ACCOUNT_ID") or "").strip()
        and (os.environ.get("R2_ACCESS_KEY_ID") or "").strip()
        and (os.environ.get("R2_SECRET_ACCESS_KEY") or "").strip()
    )


def archive_bucket_name() -> str:
    explicit = (os.environ.get("R2_ARCHIVE_BUCKET") or "").strip()
    if explicit:
        return explicit
    base = (os.environ.get("R2_BUCKET") or "").strip()
    if not base:
        return ""
    return f"{base}-archive"[:63].strip("-")


def _endpoint_url() -> str:
    account = (os.environ.get("R2_ACCOUNT_ID") or "").strip()
    return f"https://{account}.r2.cloudflarestorage.com"


def _timeout(env_key: str, default: float) -> float:
    raw = (os.environ.get(env_key) or "").strip()
    if not raw:
        return default
    try:
        return max(1.0, float(raw))
    except ValueError:
        return default


def _client():
    try:
        import boto3
        from botocore.config import Config
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError("boto3 is required for archive pack uploads; pip install boto3") from exc

    return boto3.client(
        "s3",
        endpoint_url=_endpoint_url(),
        aws_access_key_id=(os.environ.get("R2_ACCESS_KEY_ID") or "").strip(),
        aws_secret_access_key=(os.environ.get("R2_SECRET_ACCESS_KEY") or "").strip(),
        region_name=(os.environ.get("R2_REGION") or "auto").strip() or "auto",
        config=Config(
            signature_version="s3v4",
            connect_timeout=_timeout("R2_CONNECT_TIMEOUT_SECONDS", 5.0),
            read_timeout=_timeout("R2_ARCHIVE_READ_TIMEOUT_SECONDS", 60.0),
            retries={"max_attempts": 3, "mode": "standard"},
        ),
    )


def _bucket() -> str:
    if not archive_credentials_ready():
        raise RuntimeError("R2 archive credentials are not configured")
    bucket = archive_bucket_name()
    if not bucket:
        raise RuntimeError("Set R2_ARCHIVE_BUCKET or R2_BUCKET so the archive bucket has a name")
    return bucket


def put_archive_bytes(*, key: str, data: bytes, content_type: str) -> None:
    bucket = _bucket()
    if not data:
        raise ValueError("empty upload body")
    _client().put_object(
        Bucket=bucket,
        Key=key,
        Body=data,
        ContentType=content_type,
        CacheControl="private, max-age=0, no-store",
    )
    log.info("Uploaded archive object s3://%s/%s (%s bytes)", bucket, key, len(data))


def delete_archive_key(key: str) -> None:
    if not key:
        return
    _client().delete_object(Bucket=_bucket(), Key=key)


def get_archive_bytes(key: str) -> bytes:
    if not key:
        raise RuntimeError("Archive object key is missing")
    response = _client().get_object(Bucket=_bucket(), Key=key)
    body = response.get("Body")
    if body is None:
        raise RuntimeError(f"Archive object {key} has no body")
    data = body.read()
    if not data:
        raise RuntimeError(f"Archive object {key} is empty")
    return data
