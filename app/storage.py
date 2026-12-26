"""
Object storage interface for DataLens.

Large files (uploaded datasets, normalized Parquet intermediates, large analysis
results, exported CSV/PDF/HTML) live here, not in PostgreSQL or Redis. The
models only keep a reference (URI or path) plus enough metadata to serve them.

Two backends are available, chosen per call from the environment:

- Local disk (``DATALENS_DATA_DIR``): used in dev when there is no object
  storage configured. Files live under a directory inside the API/worker
  container. This is fine for development and for single-instance deploys that
  do not need independent storage scaling.
- S3-compatible (``DATALENS_OBJECT_STORAGE_URL``): used in production. The
  URL looks like ``s3://bucket-name[/prefix]`` and boto3 reads
  ``AWS_ACCESS_KEY_ID`` / ``AWS_SECRET_ACCESS_KEY`` / ``AWS_DEFAULT_REGION``
  (or your provider's equivalent) from the environment.

A storage URI is data: it is persisted in a database row and can come back on a
later request. Both backends therefore treat it as untrusted input. The local
backend resolves a path and refuses anything that lands outside
``DATALENS_DATA_DIR`` (absolute paths, ``..`` components) instead of silently
normalising it, and the S3 backend refuses a URI that names a bucket other than
the configured one, so a tampered reference cannot make the API read or delete
an unrelated object with our credentials.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import uuid
from pathlib import Path, PurePath, PurePosixPath
from typing import BinaryIO

BUCKET_ENV = "DATALENS_OBJECT_STORAGE_URL"
DATA_DIR_ENV = "DATALENS_DATA_DIR"
DEFAULT_DATA_DIR = "/app/data"
LOCAL_SCHEME = "datalens://"
S3_SCHEME = "s3://"


def _local_backend() -> str:
    return os.environ.get(DATA_DIR_ENV, DEFAULT_DATA_DIR)


def _object_storage_url() -> str | None:
    value = os.environ.get(BUCKET_ENV, "").strip()
    if not value:
        return None
    if value.startswith(S3_SCHEME):
        return value
    return None


def backend_name() -> str:
    if _object_storage_url():
        return "s3"
    return "local"


# ---------------------------------------------------------------------------
# Path and key helpers
# ---------------------------------------------------------------------------


def _safe_segment(value: str, fallback: str) -> str:
    """One path segment with nothing that can climb out of a directory.

    Used for names that ultimately come from a user (an uploaded filename, an
    owner or dataset id), so ``..`` becomes ``_`` rather than being dropped and
    a name that sanitises to nothing falls back to a fixed label.
    """
    cleaned = "".join(c if c.isalnum() or c in "-_." else "_" for c in str(value))
    cleaned = cleaned.replace("..", "_").strip("._")
    return cleaned[:200] or fallback


def _safe_key(key: str) -> str:
    """A relative object key: every segment sanitised, no empty segments."""
    parts = [_safe_segment(part, "") for part in str(key).replace("\\", "/").split("/")]
    return "/".join(part for part in parts if part)


def _local_root() -> Path:
    return Path(_local_backend())


def _local_path_for(uri: str) -> Path:
    """Turn an internal ``datalens://...`` URI into a path inside the data dir."""
    if not isinstance(uri, str) or not uri.startswith(LOCAL_SCHEME):
        raise ValueError(f"Not a local storage URI: {uri!r}")
    rel = PurePosixPath(uri[len(LOCAL_SCHEME):])
    if not rel.parts or rel.is_absolute() or rel.anchor or ".." in rel.parts:
        raise ValueError(f"Storage URI is outside {DATA_DIR_ENV}: {uri!r}")
    root = _local_root().resolve()
    path = (root / Path(*rel.parts)).resolve()
    if path != root and root not in path.parents:
        raise ValueError(f"Storage URI is outside {DATA_DIR_ENV}: {uri!r}")
    return path


def _local_uri_for(path: PurePath | Path) -> str:
    root = _local_root().resolve()
    resolved = Path(path).resolve()
    try:
        rel = resolved.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"Path is outside {DATA_DIR_ENV}: {path}") from exc
    return LOCAL_SCHEME + PurePosixPath(*rel.parts).as_posix()


# ---------------------------------------------------------------------------
# S3 target
# ---------------------------------------------------------------------------


def _s3_target() -> tuple[str, str]:
    """The configured bucket and key prefix."""
    url = _object_storage_url()
    if url is None:
        raise RuntimeError(f"{BUCKET_ENV} is not set to an s3:// URL")
    bucket, _, prefix = url[len(S3_SCHEME):].strip("/").partition("/")
    if not bucket:
        raise RuntimeError(f"{BUCKET_ENV} names no bucket: {url!r}")
    prefix = prefix.strip("/")
    return bucket, (prefix + "/" if prefix else "")


def _s3_uri_for_key(key: str) -> str:
    bucket, prefix = _s3_target()
    return f"{S3_SCHEME}{bucket}/{prefix}{_safe_key(key)}"


def _s3_parse(uri: str) -> tuple[str, str]:
    """Bucket and key named by a stored URI, refusing anything not ours."""
    bucket, _prefix = _s3_target()
    if not isinstance(uri, str) or not uri.startswith(S3_SCHEME):
        raise ValueError(f"Not an S3 storage URI: {uri!r}")
    uri_bucket, _, key = uri[len(S3_SCHEME):].partition("/")
    if uri_bucket != bucket:
        raise ValueError(
            f"Refusing storage URI for bucket {uri_bucket!r}: "
            f"the configured bucket is {bucket!r}"
        )
    if not key or key.startswith("/") or ".." in PurePosixPath(key).parts:
        raise ValueError(f"Invalid S3 object key: {uri!r}")
    return bucket, key


# ---------------------------------------------------------------------------
# S3 backend (boto3)
# ---------------------------------------------------------------------------

_S3_CLIENT = None


def _s3_client():
    global _S3_CLIENT
    if _S3_CLIENT is None:
        import boto3  # lazy — only imported when the S3 backend is used

        bucket, prefix = _s3_target()
        _S3_CLIENT = {
            "client": boto3.client(
                "s3",
                endpoint_url=os.environ.get("AWS_ENDPOINT_URL_S3"),
                region_name=os.environ.get("AWS_DEFAULT_REGION", "us-east-1"),
            ),
            "bucket": bucket,
            "prefix": prefix,
        }
    return _S3_CLIENT


# ---------------------------------------------------------------------------
# Public interface
# ---------------------------------------------------------------------------


def storage_uri_for_upload(filename: str, owner_id: str | None, dataset_id: uuid.UUID | str) -> str:
    """Return the storage URI a dataset should use for its canonical file.

    The URI is namespaced by owner so one owner cannot collide with another's
    path, and every part is sanitised: a filename or owner value containing
    ``..`` or a slash cannot place the file outside the data directory.
    """
    safe_name = _safe_segment(PurePath(str(filename)).name, "upload")
    owner = _safe_segment(owner_id or "anonymous", "anonymous")
    dataset = _safe_segment(str(dataset_id), "dataset")
    key = f"{owner}/{dataset}/{safe_name}"
    if backend_name() == "s3":
        return _s3_uri_for_key(key)
    return _local_uri_for(_local_root() / key)


def write_dataset_file(uri: str, source: BinaryIO | bytes, size: int) -> str:
    """Write the canonical dataset file to storage and return the URI confirmed.

    ``source`` is a file-like object or bytes. The written file is the thing the
    worker reads when it runs an analysis.
    """
    if backend_name() == "s3":
        return _s3_write(uri, source)
    return _local_write(uri, source)


def read_dataset_file(uri: str) -> bytes:
    """Read a stored file back as bytes. Used by the worker when it loads a
    dataset for analysis, and by exports that need the original file."""
    if backend_name() == "s3":
        return _s3_read(uri)
    return _local_read(uri)


def object_uri_for(bucket: str, key: str) -> str:
    """The URI ``store_object`` would use, without writing anything yet.

    A queued write needs the URI in its row before the object exists: the row
    commits first, the object is written second, and only then is the task
    published (F-4). ``bucket`` is a logical namespace (``shares``,
    ``exports``), not an S3 bucket.
    """
    logical = _safe_key(bucket)
    object_key = _safe_key(f"{logical}/{key}" if logical else key)
    if backend_name() == "s3":
        return _s3_uri_for_key(object_key)
    return LOCAL_SCHEME + object_key


def write_object(uri: str, data: bytes, content_type: str = "application/octet-stream") -> str:
    """Write an object at a URI returned by ``object_uri_for`` or ``store_object``."""
    if isinstance(uri, str) and uri.startswith(S3_SCHEME):
        client = _s3_client()["client"]
        bucket, key = _s3_parse(uri)
        client.put_object(Bucket=bucket, Key=key, Body=data, ContentType=content_type)
        return uri
    if isinstance(uri, str) and uri.startswith(LOCAL_SCHEME):
        return _local_write(uri, data)
    raise ValueError(f"Not a storage object URI: {uri!r}")


def store_object(bucket: str, key: str, data: bytes, content_type: str = "application/octet-stream") -> str:
    """Store an arbitrary object (analysis result, export artifact) and return
    its URI. ``bucket`` is a logical namespace (``shares``, ``exports``), not an
    S3 bucket: in S3 mode it becomes part of the key under the configured
    bucket, which is the only bucket this process is allowed to touch."""
    return write_object(object_uri_for(bucket, key), data, content_type)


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
    return _local_path_for(uri).is_file()


def delete_object(uri: str) -> bool:
    if backend_name() == "s3":
        return _s3_delete(uri)
    return _local_delete(uri)


def storage_info(uri: str) -> dict:
    """Return enough metadata to serve the object: its size and content type."""
    if backend_name() == "s3":
        return _s3_info(uri)
    path = _local_path_for(uri)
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


def _local_write(uri: str, source) -> str:
    path = _local_path_for(uri)
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(source, (bytes, bytearray, memoryview)):
        path.write_bytes(bytes(source))
    else:
        # Streamed, so an upload is not read into memory a second time.
        with path.open("wb") as out:
            shutil.copyfileobj(source, out, length=1024 * 1024)
    return uri


def _local_read(uri: str) -> bytes:
    path = _local_path_for(uri)
    if not path.is_file():
        raise FileNotFoundError(f"Storage object not found: {uri}")
    return path.read_bytes()


def _local_delete(uri: str) -> bool:
    path = _local_path_for(uri)
    if not path.is_file():
        return False
    path.unlink()
    return True


# ---------------------------------------------------------------------------
# S3 backend implementations
# ---------------------------------------------------------------------------


def _s3_write(uri: str, source) -> str:
    client = _s3_client()["client"]
    bucket, key = _s3_parse(uri)
    client.put_object(
        Bucket=bucket,
        Key=key,
        Body=source,
        ContentType=_guess_content_type(PurePath(key)),
    )
    return uri


def _s3_read(uri: str) -> bytes:
    client = _s3_client()["client"]
    bucket, key = _s3_parse(uri)
    try:
        obj = client.get_object(Bucket=bucket, Key=key)
    except Exception as exc:  # noqa: BLE001 - translated to the local contract
        if _is_not_found(exc):
            raise FileNotFoundError(f"Storage object not found: {uri}") from exc
        raise
    return obj["Body"].read()


def _s3_store_object(key: str, data: bytes, content_type: str) -> str:
    client = _s3_client()["client"]
    bucket, prefix = _s3_target()
    full_key = prefix + _safe_key(key)
    client.put_object(Bucket=bucket, Key=full_key, Body=data, ContentType=content_type)
    return f"{S3_SCHEME}{bucket}/{full_key}"


def _s3_exists(uri: str) -> bool:
    client = _s3_client()["client"]
    bucket, key = _s3_parse(uri)
    try:
        client.head_object(Bucket=bucket, Key=key)
    except Exception as exc:  # noqa: BLE001 - translated to the local contract
        if _is_not_found(exc):
            return False
        raise
    return True


def _s3_delete(uri: str) -> bool:
    client = _s3_client()["client"]
    bucket, key = _s3_parse(uri)
    client.delete_object(Bucket=bucket, Key=key)
    return True


def _s3_info(uri: str) -> dict:
    client = _s3_client()["client"]
    bucket, key = _s3_parse(uri)
    try:
        obj = client.head_object(Bucket=bucket, Key=key)
    except Exception as exc:  # noqa: BLE001 - translated to the local contract
        if _is_not_found(exc):
            raise FileNotFoundError(f"Storage object not found: {uri}") from exc
        raise
    return {
        "uri": uri,
        "size": obj["ContentLength"],
        "content_type": obj.get("ContentType", "application/octet-stream"),
    }


def _is_not_found(exc: Exception) -> bool:
    """boto3 signals a missing object as a ClientError with one of these codes;
    ``app.share_store`` treats FileNotFoundError as "the link is lost", so the
    S3 backend has to speak the same language as the local one."""
    code = getattr(exc, "response", {}).get("Error", {}).get("Code")
    return code in {"404", "NoSuchKey", "NotFound"}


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
