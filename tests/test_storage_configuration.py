"""H-6: object-storage configuration fails fast and consistently.

A missing or empty DATALENS_OBJECT_STORAGE_URL selects the documented local
backend. Any non-empty unsupported or malformed value must stop API, worker and
migration startup instead of silently falling back to local disk. Error messages
must not echo the configured URL, credentials or secret values.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import storage
from app.main import app

PROJECT_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def clean_storage_env(monkeypatch):
    monkeypatch.delenv(storage.BUCKET_ENV, raising=False)
    monkeypatch.delenv(storage.ENDPOINT_ENV, raising=False)
    monkeypatch.setattr(storage, "_S3_CLIENT", None)
    return monkeypatch


@pytest.mark.parametrize("value", [None, "", "   "])
def test_unset_or_empty_storage_url_selects_local_backend(clean_storage_env, value):
    if value is not None:
        clean_storage_env.setenv(storage.BUCKET_ENV, value)
    storage.validate_configuration()
    assert storage.backend_name() == "local"
    assert storage.object_uri_for("exports", "a.json").startswith(storage.LOCAL_SCHEME)


def test_valid_s3_url_selects_s3_backend(clean_storage_env):
    clean_storage_env.setenv(storage.BUCKET_ENV, "s3://datalens-bucket/prefix/sub")
    clean_storage_env.setenv(storage.ENDPOINT_ENV, "https://s3.example.test:9000")
    storage.validate_configuration()
    assert storage.backend_name() == "s3"
    assert storage._s3_target() == ("datalens-bucket", "prefix/sub/")
    uri = storage.object_uri_for("shares", "token.json")
    assert uri == "s3://datalens-bucket/prefix/sub/shares/token.json"


@pytest.mark.parametrize(
    "value",
    [
        "not-a-url",
        "http://bucket.example/path",
        "https://bucket.example/path",
        "file:///tmp/bucket",
        "gs://bucket",
        "s3://",
        "s3:///bucket",
        "s3://bucket?x=1",
        "s3://bucket#fragment",
        "s3://user:supersecret@bucket",
        "s3://bucket\\path",
        "s3://bucket/../escape",
        "s3://bucket/a//b",
        "s3://bucket//prefix",
        "S3://bucket",
    ],
)
def test_malformed_or_unsupported_storage_urls_fail_fast_without_echoing(clean_storage_env, value):
    clean_storage_env.setenv(storage.BUCKET_ENV, value)
    with pytest.raises(storage.StorageConfigurationError) as excinfo:
        storage.validate_configuration()
    message = str(excinfo.value)
    assert storage.BUCKET_ENV in message
    assert "supersecret" not in message
    if "supersecret" in value or "private" in value:
        assert value not in message
    # Every storage operation also refuses to silently use local disk.
    with pytest.raises(storage.StorageConfigurationError):
        storage.backend_name()


@pytest.mark.parametrize(
    "bucket",
    [
        "ab",
        "Uppercase",
        "bucket_name",
        "-leading",
        "trailing-",
        "a..b",
        "127.0.0.1",
        "a" * 64,
    ],
)
def test_invalid_bucket_components_fail_fast(clean_storage_env, bucket):
    clean_storage_env.setenv(storage.BUCKET_ENV, f"s3://{bucket}/prefix")
    with pytest.raises(storage.StorageConfigurationError) as excinfo:
        storage.validate_configuration()
    assert "invalid S3 bucket" in str(excinfo.value)
    assert bucket not in str(excinfo.value)


@pytest.mark.parametrize(
    "endpoint",
    [
        "ftp://s3.example.test",
        "not-a-url",
        "https://user:endpoint-secret@s3.example.test",
        "https://s3.example.test:notaport",
        "https://s3.example.test?x=1",
        "https://s3.example.test#frag",
    ],
)
def test_invalid_endpoint_components_fail_fast(clean_storage_env, endpoint):
    clean_storage_env.setenv(storage.BUCKET_ENV, "s3://datalens-bucket")
    clean_storage_env.setenv(storage.ENDPOINT_ENV, endpoint)
    with pytest.raises(storage.StorageConfigurationError) as excinfo:
        storage.validate_configuration()
    message = str(excinfo.value)
    assert storage.ENDPOINT_ENV in message
    assert endpoint not in message
    assert "endpoint-secret" not in message


def test_api_startup_rejects_invalid_storage_configuration(clean_storage_env):
    clean_storage_env.setenv(
        storage.BUCKET_ENV, "s3://user:api-secret@datalens-bucket"
    )
    with pytest.raises(storage.StorageConfigurationError) as excinfo:
        with TestClient(app):
            pass
    assert "api-secret" not in str(excinfo.value)


def test_api_startup_accepts_unset_and_valid_storage_configuration(clean_storage_env):
    with TestClient(app):
        pass
    clean_storage_env.setenv(storage.BUCKET_ENV, "s3://datalens-bucket/prefix")
    with TestClient(app):
        pass


def _subprocess_env(monkeypatch, value: str) -> dict[str, str]:
    env = dict(os.environ)
    env.pop(storage.BUCKET_ENV, None)
    env.pop(storage.ENDPOINT_ENV, None)
    if value:
        env[storage.BUCKET_ENV] = value
    return env


def test_worker_startup_rejects_invalid_storage_configuration(clean_storage_env):
    secret_value = "s3://user:worker-secret@datalens-bucket"
    result = subprocess.run(
        [sys.executable, "-c", "import app.worker"],
        cwd=PROJECT_ROOT,
        env=_subprocess_env(clean_storage_env, secret_value),
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    combined = result.stdout + result.stderr
    assert "worker-secret" not in combined
    assert secret_value not in combined


def test_worker_startup_accepts_valid_storage_configuration(clean_storage_env):
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import app.worker; from app import storage; print(storage.backend_name())",
        ],
        cwd=PROJECT_ROOT,
        env=_subprocess_env(clean_storage_env, "s3://datalens-bucket"),
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "s3"


def test_migration_process_rejects_invalid_storage_configuration(clean_storage_env):
    secret_value = "s3://user:migrate-secret@datalens-bucket"
    result = subprocess.run(
        [sys.executable, "-m", "app.migrate", "history"],
        cwd=PROJECT_ROOT,
        env=_subprocess_env(clean_storage_env, secret_value),
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1
    combined = result.stdout + result.stderr
    assert "migrate-secret" not in combined
    assert secret_value not in combined


def test_backend_selection_is_consistent_across_api_worker_and_migration_entry_points(
    clean_storage_env,
):
    for value, expected in (("", "local"), ("s3://datalens-bucket", "s3")):
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                "import app.main, app.worker, app.migrate; "
                "from app import storage; storage.validate_configuration(); "
                "print(storage.backend_name())",
            ],
            cwd=PROJECT_ROOT,
            env=_subprocess_env(clean_storage_env, value),
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip().splitlines()[-1] == expected


def test_storage_readiness_local_requires_writable_directory(clean_storage_env, tmp_path):
    clean_storage_env.setenv(storage.DATA_DIR_ENV, str(tmp_path / "missing"))
    assert storage.check_storage_ready(0.2) == (False, "unavailable")

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    clean_storage_env.setenv(storage.DATA_DIR_ENV, str(data_dir))
    assert storage.check_storage_ready(0.2) == (True, "ok")


def test_storage_readiness_s3_reports_safe_categories_and_probes_once(clean_storage_env):
    clean_storage_env.setenv(
        storage.BUCKET_ENV, "s3://user:readiness-secret@bad_bucket"
    )
    ready, category = storage.check_storage_ready(0.2)
    assert (ready, category) == (False, "configuration")
    assert "readiness-secret" not in category
