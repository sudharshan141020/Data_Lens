"""
Object storage interface for DataLens.

Large files (uploaded datasets, normalized Parquet intermediates, large analysis
results, exported CSV/PDF/HTML) live here, not in PostgreSQL or Redis. The
models only keep a reference (URI or path) plus enough metadata to serve them.

Two backends are available:

- Local disk (``DATALENS_DATA_DIR``): used in dev when there is no object
  storage configured. Files live under a directory inside the API/worker
  container. This is fine for development and for single-instance deploys that
  do not need independent storage scaling.
- S3-compatible (``DATALENS_OBJECT_STORAGE_URL``): used in production. The
  URL looks like ``s3://bucket-name[/prefix]`` and boto3 reads
  ``AWS_ACCESS_KEY_ID`` / ``AWS_SECRET_ACCESS_KEY`` / ``AWS_DEFAULT_REGION``
  (or your provider's equivalent) from the environment.

The backend is selected at import time from the environment. In dev with no
object storage configured, the local backend is used automatically.
"""

from __future__ import annotations

import hashlib
import json
import os
import uuid
from pathlib import PurePath, PurePosixPath, Path
from typing import BinaryIO

BUCKET_ENV = "DATALENS_OBJECT_STORAGE_URL"
DATA_DIR_ENV = "DATALENS_DATA_DIR"
DEFAULT_DATA_DIR = "/app/data"


def _local_backend() -> str:
    return os.environ.get(DATA_DIR_ENV, DEFAULT_DATA_DIR)


def _object_storage_url() -> str | None:
    value = os.environ.get(BUCKET_ENV, "").strip()
    if not value:
        return None
    if value.startswith("s3://"):
        return value
    return None


def backend_name() -> str:
    if _object_storage_url():
        return "s3"
    return "local"


# ---------------------------------------------------------------------------
# Local disk backend
# ---------------------------------------------------------------------------


def _local_root() -> PurePath:
    return PurePath(_local_backend())


def _local_path_for(uri: str) -> PurePath:
    """Turn an internal ``datalens://...`` URI into a local path."""
    if not uri.startswith("datalens://"):
        raise ValueError(f"Not a local storage URI: {uri}")
    return _local_root() / PurePath(uri[len("datalens://"):])


def _local_uri_for(path: PurePath) -> str:
    try:
        rel = path.relative_to(_local_root())
    except ValueError:
        rel = path
    return f"datalens://{Path(rel).as_posix()}"


def object_exists(uri: str) -> bool:
    if backend_name() == "s3":
        return _s3_exists(uri)
    return Path(_local_path_for(uri)).is_file()


def _local_exists(uri: str) -> bool:
    return Path(_local_path_for(uri)).is_file()


def _local_delete(uri: str) -> bool:
    path = Path(_local_path_for(uri))
    if not path.is_file():
        return False
    path.unlink()
    return True


def storage_info(uri: str) -> dict:
    if backend_name() == "s3":
        return _s3_info(uri)
    path = Path(_local_path_for(uri))
    if not path.is_file():
        raise FileNotFoundError(f"Storage object not found: {uri}")
    return {
        "uri": uri,
        "size": path.stat().st_size,
        "content_type": _guess_content_type(path),
    }


# ---------------------------------------------------------------------------
# S3 backend (boto3)
# ---------------------------------------------------------------------------

_S3_CLIENT = None


def _s3_client():
    global _S3_CLIENT
    if _S3_CLIENT is None:
        import boto3  # lazy — only imported when the S3 backend is used

        url = _object_storage_url()
        assert url is not None
        parsed = url[len("s3://"):]
        bucket, _, prefix = parsed.partition("/")
        _S3_CLIENT = {
            "client": boto3.client(
                "s3",
                endpoint_url=os.environ.get("AWS_ENDPOINT_URL_S3"),
                region_name=os.environ.get("AWS_DEFAULT_REGION", "us-east-1"),
            ),
            "bucket": bucket,
            "prefix": prefix.rstrip("/") + "/" if prefix else "",
        }
    return _S3_CLIENT


# ---------------------------------------------------------------------------
# Public interface
# ---------------------------------------------------------------------------


def storage_uri_for_upload(filename: str, owner_id: str | None, dataset_id: uuid.UUID | str) -> str:
    """Return the storage URI a dataset should use for its canonical file.

    The URI is deterministic enough to be reusable, but namespaced by owner so
    one owner cannot collide with another's path. The actual file is written by
    ``write_dataset_file`` / ``store_object``.
    """
    safe_name = "".join(c if c.isalnum() or c in "-_." else "_" for c in filename).strip("._")
    if not safe_name:
        safe_name = "upload"
    ext = PurePath(safe_name).suffix.lower()
    key = f"{owner_id or 'anonymous'}/{dataset_id}/{safe_name}"
    if backend_name() == "s3":
        return f"s3://{key}"
    return _local_uri_for(_local_root() / key)


def write_dataset_file(uri: str, source: BinaryIO | bytes, size: int) -> str:
    """Write the canonical dataset file to storage and return the URI confirmed.

    ``source`` is a file-like object or bytes. The written file is the thing the
    worker reads when it runs an analysis.
    """
    if backend_name() == "s3":
        return _s3_write(uri, source, size)
    return _local_write(uri, source, size)


def read_dataset_file(uri: str) -> bytes:
    """Read a stored file back as bytes. Used by the worker when it loads a
    dataset for analysis, and by exports that need the original file."""
    if backend_name() == "s3":
        return _s3_read(uri)
    return _local_read(uri)


def store_object(bucket: str, key: str, data: bytes, content_type: str = "application/octet-stream") -> str:
    """Store an arbitrary object (analysis result, export artifact) and return
    its URI. ``bucket`` is only used by the S3 backend; in local mode it is
    ignored and the object lives under ``DATALENS_DATA_DIR``."""
    if backend_name() == "s3":
        return _s3_store_object(bucket, key, data, content_type)
    local_key = f"{bucket}/{key}" if bucket else key
    return _local_write(f"datalens://{local_key}", data, len(data))


def read_object(uri: str, expected_sha256: str | None = None) -> bytes:
    """Read a stored object (result or export) back as bytes, optionally
    verifying its SHA-256."""
    data = read_dataset_file(uri)
    if expected_sha256 and hashlib.sha256(data).hexdigest() != expected_sha256:
        raise ValueError("Stored object SHA-256 does not match the reference")
    return data


def object_exists(uri: str) -> bool:
    if backend_name() == "s3":
        return _s3_exists(uri)
    return Path(_local_path_for(uri)).is_file()


def delete_object(uri: str) -> bool:
    if backend_name() == "s3":
        return _s3_delete(uri)
    return _local_delete(uri)


def storage_info(uri: str) -> dict:
    """Return enough metadata to serve the object: its size and content type."""
    if backend_name() == "s3":
        return _s3_info(uri)
    path = Path(_local_path_for(uri))
    if not path.is_file():
        raise FileNotFoundError(f"Storage object not found: {uri}")
    return {
        "uri": uri,
        "size": path.stat().st_size,
        "content_type": _guess_content_type(path),
    }


# ---------------------------------------------------------------------------
# Local backend implementations
# ---------------------------------------------------------------------------


def _local_write(uri: str, source, size: int) -> str:
    path = Path(_local_path_for(uri))
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(source, bytes):
        data = source
    else:
        data = source.read()
    path.write_bytes(data)
    return uri


def _local_read(uri: str) -> bytes:
    return Path(_local_path_for(uri)).read_bytes()


def _local_exists(uri: str) -> bool:
    return Path(_local_path_for(uri)).is_file()


def _local_delete(uri: str) -> bool:
    path = Path(_local_path_for(uri))
    if not path.is_file():
        return False
    path.unlink()
    return True


# ---------------------------------------------------------------------------
# S3 backend implementations
# ---------------------------------------------------------------------------


def _s3_write(uri: str, source, size: int) -> str:
    s3 = _s3_client()
    bucket, _, key = uri[len("s3://"):].partition("/")
    if isinstance(source, bytes):
        s3["client"].put_object(Bucket=bucket or s3["bucket"], Key=s3["prefix"] + key, Body=source)
    else:
        s3["client"].upload_fileobj(source, Bucket=bucket or s3["bucket"], Key=s3["prefix"] + key)
    return uri


def _s3_read(uri: str) -> bytes:
    s3 = _s3_client()
    bucket, _, key = uri[len("s3://"):].partition("/")
    obj = s3["client"].get_object(Bucket=bucket or s3["bucket"], Key=s3["prefix"] + key)
    return obj["Body"].read()


def _s3_store_object(bucket: str, key: str, data: bytes, content_type: str) -> str:
    s3 = _s3_client()
    full_bucket = bucket or s3["bucket"]
    full_key = s3["prefix"] + key
    s3["client"].put_object(Bucket=full_bucket, Key=full_key, Body=data, ContentType=content_type)
    return f"s3://{full_bucket}/{full_key}"


def _s3_exists(uri: str) -> bool:
    s3 = _s3_client()
    bucket, _, key = uri[len("s3://"):].partition("/")
    try:
        s3["client"].head_object(Bucket=bucket or s3["bucket"], Key=s3["prefix"] + key)
    except s3["client"].exceptions.ClientError as exc:
        if getattr(exc, "response", {}).get("Error", {}).get("Code") == "404":
            return False
        raise
    return True


def _s3_delete(uri: str) -> bool:
    s3 = _s3_client()
    bucket, _, key = uri[len("s3://"):].partition("/")
    s3["client"].delete_object(Bucket=bucket or s3["bucket"], Key=s3["prefix"] + key)
    return True


def _s3_info(uri: str) -> dict:
    s3 = _s3_client()
    bucket, _, key = uri[len("s3://"):].partition("/")
    obj = s3["client"].head_object(Bucket=bucket or s3["bucket"], Key=s3["prefix"] + key)
    return {
        "uri": uri,
        "size": obj["ContentLength"],
        "content_type": obj.get("ContentType", "application/octet-stream"),
    }


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _guess_content_type(path: PurePath) -> str:
    ext = path.suffix.lower()
    return {
        ".csv": "text/csv",
        ".tsv": "text/tab-separated-values",
        ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        ".xls": "application/vnd.ms-excel",
        ".json": "application/json",
        ".parquet": "application/vnd.apache.parquet",
        ".pdf": "application/pdf",
        ".html": "text/html",
        ".py": "text/x-python",
    }.get(ext, "application/octet-stream")
