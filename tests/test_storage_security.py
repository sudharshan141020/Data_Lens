"""Regression tests for the Phase 2/3 reliability and security review.

Each test pins one defect found while reviewing the Docker/persistence work, so
the same mistake cannot come back silently:

- a stored storage URI is data and must not be able to name a path outside
  ``DATALENS_DATA_DIR`` (or a different S3 bucket);
- the S3 logical namespace (``shares``, ``exports``) is part of the key, not a
  bucket name;
- a database password containing URL metacharacters still parses;
- migration output does not print the password.
"""

from __future__ import annotations

import pytest
from sqlalchemy.engine import make_url

from app import database, migrate, storage


@pytest.fixture(autouse=True)
def local_data_dir(tmp_path, monkeypatch):
    monkeypatch.setenv(storage.DATA_DIR_ENV, str(tmp_path))
    monkeypatch.delenv(storage.BUCKET_ENV, raising=False)
    monkeypatch.setattr(storage, "_S3_CLIENT", None)
    return tmp_path


def test_local_uri_cannot_escape_the_data_directory():
    for uri in (
        "datalens:///etc/passwd",
        "datalens://../secrets.json",
        "datalens://shares/../../secrets.json",
        "datalens://",
    ):
        with pytest.raises(ValueError):
            storage.read_object(uri)


def test_upload_uri_is_confined_for_a_hostile_owner_and_filename(local_data_dir):
    uri = storage.storage_uri_for_upload("../../etc/passwd", "../../root", "../../../etc")
    assert uri.startswith("datalens://")
    path = storage._local_path_for(uri)
    assert local_data_dir.resolve() in path.parents
    assert ".." not in path.parts


def test_store_object_with_dot_dot_key_stays_inside(local_data_dir):
    uri = storage.store_object("shares", "../../escape.json", b"{}", "application/json")
    assert ".." not in storage._local_path_for(uri).parts
    assert storage.read_object(uri) == b"{}"
    assert storage.object_exists(uri)


def test_dataset_file_round_trip_with_a_stream(local_data_dir):
    import io

    uri = storage.storage_uri_for_upload("orders.csv", "owner-1", "dataset-1")
    storage.write_dataset_file(uri, io.BytesIO(b"a,b\n1,2\n"), 8)
    assert storage.read_dataset_file(uri) == b"a,b\n1,2\n"
    assert storage.storage_info(uri)["size"] == 8


def test_s3_logical_namespace_is_a_key_prefix_not_a_bucket(monkeypatch):
    monkeypatch.setenv(storage.BUCKET_ENV, "s3://datalens-bucket/prefix")
    calls: dict = {}

    class FakeClient:
        def put_object(self, **kwargs):
            calls.update(kwargs)
            return {}

    monkeypatch.setattr(
        storage,
        "_S3_CLIENT",
        {"client": FakeClient(), "bucket": "datalens-bucket", "prefix": "prefix/"},
    )

    uri = storage.store_object("shares", "tok.json", b"{}", "application/json")

    assert uri == "s3://datalens-bucket/prefix/shares/tok.json"
    assert calls["Bucket"] == "datalens-bucket"
    assert calls["Key"] == "prefix/shares/tok.json"


def test_s3_read_refuses_an_unrelated_bucket(monkeypatch):
    monkeypatch.setenv(storage.BUCKET_ENV, "s3://datalens-bucket")
    monkeypatch.setattr(
        storage, "_S3_CLIENT", {"client": object(), "bucket": "datalens-bucket", "prefix": ""}
    )
    with pytest.raises(ValueError):
        storage.read_object("s3://someone-elses-bucket/secret.json")


def test_database_url_keeps_url_metacharacters_in_the_password(monkeypatch):
    monkeypatch.delenv("DATALENS_DB_URL", raising=False)
    monkeypatch.setenv("DATALENS_DB_PASSWORD", "p@ss:w/rd#1")

    parsed = make_url(database.db_url())

    assert parsed.password == "p@ss:w/rd#1"
    assert parsed.host == "localhost"
    assert parsed.port == 5432


def test_migration_output_hides_the_password(monkeypatch):
    monkeypatch.setenv(
        "DATALENS_DB_URL", "postgresql+psycopg2://datalens:supersecret@db:5432/datalens"
    )

    redacted = database.redacted_db_url()

    assert "supersecret" not in redacted
    assert migrate.redacted_db_url is database.redacted_db_url
