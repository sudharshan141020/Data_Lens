"""
Persistent DataLens models.

These are the tables the Phase 3 migration creates and that the Phase 4+ API
and worker use:

- ``User`` — accounts (registration/login). Passwords are hashed; see
  ``app.auth`` (added with authentication in Phase 7).
- ``Dataset`` — a dataset a user uploaded: metadata, ownership, file location,
  lifecycle timestamps. The actual file bytes live in object storage (Phase 3
  storage interface) or, in dev with no object storage, on the API container's
  disk under ``DATALENS_DATA_DIR``.
- ``AnalysisJob`` — an asynchronous analysis job: its type, status, progress,
  stage, timestamps, error info and a reference to where its result is stored.
- ``ShareLink`` — a persistent share link: an unguessable token, optional
  owner, expiration, explicit public/private behavior, a reference to the
  result it exposes, and a revoke secret stored as a hash. This is the
  persistent replacement for ``app.share_cache`` for the share-link feature.
- ``SecretEntry`` -- an operator-provided secret (a provider API key, a token
  for object storage) stored AES-256-GCM sealed. The master key lives only in
  the ``DATALENS_SECRET_KEY`` environment variable, never in the database; see
  ``app.secrets``.

Nothing here stores full datasets or full analysis result payloads — those go
to object storage, and the models only keep a reference (a URI / path) plus
enough metadata to serve them.

The share endpoints write these rows only when ``DATALENS_SHARE_STORE=database``
is set (``app.share_store``); the default is still the in-memory cache, so the
same endpoints behave identically on a laptop with no PostgreSQL.
"""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    ForeignKey,
    Integer,
    Numeric,
    String,
    Text,
    func,
    true,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship, validates

from app.database import Base

# JSONB where the database has it (PostgreSQL, the production target) and plain
# JSON elsewhere, so the same models run against SQLite in tests without a
# separate model definition.
JSON_VALUE = JSON().with_variant(JSONB(), "postgresql")


def _now() -> datetime:
    return datetime.now(tz=UTC)


def _default_expiry() -> datetime:
    return _now() + timedelta(hours=24)


# ---------------------------------------------------------------------------
# User
# ---------------------------------------------------------------------------


class User(Base):
    __tablename__ = "users"

    id: Mapped[uuid.UUID] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    email: Mapped[str] = mapped_column(String(254), unique=True, nullable=False, index=True)
    # Hashed password (argon2id in Phase 7). Stored as Text for now; the auth
    # module owns the hashing scheme.
    password_hash: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now, server_default=func.now()
    )
    # Soft-delete / account lifecycle. A "deleted" account still owns its
    # datasets/jobs/share links until cleanup removes them.
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())

    # Relationships
    datasets = relationship("Dataset", back_populates="owner", lazy="selectin")
    jobs = relationship("AnalysisJob", back_populates="owner", lazy="selectin")
    share_links = relationship("ShareLink", back_populates="owner", lazy="selectin")

    def __repr__(self) -> str:
        return f"<User id={self.id} email={self.email}>"


# ---------------------------------------------------------------------------
# Dataset
# ---------------------------------------------------------------------------


class Dataset(Base):
    __tablename__ = "datasets"

    id: Mapped[uuid.UUID] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    owner_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="cascade"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(512), nullable=False)
    # Original filename the user saw on their machine.
    original_filename: Mapped[str] = mapped_column(String(512), nullable=False)
    # Content type the upload was parsed as (csv, xlsx, parquet, ...).
    file_format: Mapped[str] = mapped_column(String(64), nullable=False)
    # Where the canonical file bytes live. In dev (no object storage) this is a
    # path under DATALENS_DATA_DIR; in production it is an S3 URI the storage
    # module knows how to fetch.
    storage_uri: Mapped[str] = mapped_column(Text, nullable=False)
    # Snapshot of the parsed frame's shape at upload time, kept lightweight.
    row_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    column_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # Optional free-form metadata (detected columns, domain, size on disk, ...)
    # kept small; large structured payload is not a model field.
    metadata_: Mapped[dict | None] = mapped_column(JSON_VALUE, nullable=True, name="metadata")
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now, server_default=func.now()
    )
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    owner = relationship("User", back_populates="datasets")
    jobs = relationship("AnalysisJob", back_populates="dataset")
    share_links = relationship("ShareLink", back_populates="dataset")

    def __repr__(self) -> str:
        return f"<Dataset id={self.id} name={self.name!r} rows={self.row_count}>"


# ---------------------------------------------------------------------------
# AnalysisJob
# ---------------------------------------------------------------------------


class JobStatus:
    """Known job statuses. Matches the API contract in the architecture brief."""

    CREATED = "created"
    VALIDATING = "validating"
    QUEUED = "queued"
    PROCESSING = "processing"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"

    CHOICES = {
        CREATED,
        VALIDATING,
        QUEUED,
        PROCESSING,
        COMPLETED,
        FAILED,
        CANCELLED,
    }


class JobType:
    """Known analysis job types. Extensible; the worker dispatches on this."""

    ANALYZE = "analyze"
    COMPARE = "compare"
    ANALYZE_COMBINED = "analyze_combined"
    ANALYZE_JOINED = "analyze_joined"
    EXPORT_CLEANED_CSV = "export_cleaned_csv"
    EXPORT_PDF = "export_pdf"
    EXPORT_HTML = "export_html"
    EXPORT_CODE = "export_code"

    CHOICES = {
        ANALYZE,
        COMPARE,
        ANALYZE_COMBINED,
        ANALYZE_JOINED,
        EXPORT_CLEANED_CSV,
        EXPORT_PDF,
        EXPORT_HTML,
        EXPORT_CODE,
    }


# Human-readable processing stages the frontend can show as progress.
STAGES = {
    JobStatus.CREATED: "Created",
    JobStatus.VALIDATING: "Validating dataset",
    JobStatus.QUEUED: "Queued",
    JobStatus.PROCESSING: "Processing",
    JobStatus.COMPLETED: "Completed",
    JobStatus.FAILED: "Failed",
    JobStatus.CANCELLED: "Cancelled",
}


class AnalysisJob(Base):
    __tablename__ = "analysis_jobs"

    id: Mapped[uuid.UUID] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    owner_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="cascade"), nullable=False, index=True
    )
    dataset_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("datasets.id", ondelete="set null"), nullable=True, index=True
    )
    job_type: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, default=JobStatus.CREATED, server_default=JobStatus.CREATED
    )
    # 0-100 percentage, updated by the worker as it moves through stages.
    progress: Mapped[float] = mapped_column(Numeric(5, 2), nullable=False, default=0)
    # Free-text current stage label (mirrored from STAGES for convenience).
    current_stage: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Configuration the worker needs to run the job (serializable, kept small).
    config: Mapped[dict] = mapped_column(JSON_VALUE, nullable=False, default=dict)
    # Result reference: where the finished analysis result lives (object storage
    # URI, or a path in dev). Empty until the job completes.
    result_reference: Mapped[dict | None] = mapped_column(JSON_VALUE, nullable=True)
    # User-safe error information. Empty until the job fails or is cancelled.
    error_info: Mapped[dict | None] = mapped_column(JSON_VALUE, nullable=True)
    retry_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, server_default=func.now())
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # When the job was last touched (status change, progress update).
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now, server_default=func.now()
    )

    owner = relationship("User", back_populates="jobs")
    dataset = relationship("Dataset", back_populates="jobs")

    def __repr__(self) -> str:
        return f"<AnalysisJob id={self.id} type={self.job_type} status={self.status}>"


# ---------------------------------------------------------------------------
# ShareLink — persistent replacement for the in-memory share cache
# ---------------------------------------------------------------------------


class ShareLink(Base):
    __tablename__ = "share_links"

    id: Mapped[uuid.UUID] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    # The public token in the share URL (unguessable). This is what people paste.
    token: Mapped[str] = mapped_column(String(128), unique=True, nullable=False, index=True)
    owner_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="set null"), nullable=True, index=True
    )
    # The dataset this share link exposes (optional — a share link can expose a
    # saved result that is not tied to a dataset row, e.g. a comparison).
    dataset_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("datasets.id", ondelete="set null"), nullable=True, index=True
    )
    # Reference to the serialized result the link serves (object storage URI or
    # dev path). This is the persistent equivalent of the in-memory cached payload.
    result_reference: Mapped[dict] = mapped_column(JSON_VALUE, nullable=False, default=dict)
    # Secrets: revoke_token_hash is what revoke_share verifies. Stored as a hash
    # (sha256) so the plaintext revoke token is never persisted — same design as
    # the in-memory cache's revoke_hash.
    revoke_token_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    # Per-caller budget, enforced by app.share_store the same way the in-memory
    # cache enforces it. Hashed so the caller's address is not persisted just to
    # count its links.
    creator_key_hash: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # Expiration: a link that is past this is treated as expired.
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    # Explicit access behavior. "public" = anyone with the link; "private" =
    # only the owner (or an allowed list, added later).
    access: Mapped[str] = mapped_column(String(32), nullable=False, default="public")
    # Lifecycle timestamps.
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, server_default=func.now())
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now, server_default=func.now()
    )

    owner = relationship("User", back_populates="share_links")
    dataset = relationship("Dataset", back_populates="share_links")

    @validates("access")
    def _validate_access(self, key, value):
        if value not in {"public", "private"}:
            raise ValueError("ShareLink.access must be 'public' or 'private'")
        return value

    def __repr__(self) -> str:
        return f"<ShareLink token={self.token[:8]}... owner_id={self.owner_id}>"


# ---------------------------------------------------------------------------
# SecretEntry — operator credentials sealed at rest
# ---------------------------------------------------------------------------


class SecretEntry(Base):
    """A named secret sealed with the key from ``DATALENS_SECRET_KEY``.

    The row holds only the envelope -- the plaintext is never written here, and
    the master key is never stored at all. ``app.secrets`` owns sealing and
    opening; nothing else should read ``ciphertext`` directly. The name is
    authenticated as associated data, so copying a ciphertext to another row
    does not make it readable under that name.

    The namespace is global until Phase 7 adds owners: authentication is what
    gives a secret a user to belong to.
    """

    __tablename__ = "secret_values"

    name: Mapped[str] = mapped_column(String(128), primary_key=True)
    ciphertext: Mapped[str] = mapped_column(Text, nullable=False)
    description: Mapped[str | None] = mapped_column(String(512), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now, server_default=func.now()
    )

    def __repr__(self) -> str:
        return f"<SecretEntry name={self.name!r}>"
