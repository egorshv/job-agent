"""Additive tables registered with JobNavigator's SQLAlchemy metadata and tenant filters."""

import uuid

from backend.models.db import AccountScoped, Base, utcnow
from sqlalchemy import (
    Column,
    Date,
    DateTime,
    ForeignKey,
    Integer,
    LargeBinary,
    String,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import deferred


class SearchProfile(AccountScoped, Base):
    __tablename__ = "agent_profiles"
    __table_args__ = (UniqueConstraint("account_id", "version"),)

    id = Column(UUID, primary_key=True, default=uuid.uuid4)
    account_id = Column(UUID, ForeignKey("accounts.id", ondelete="CASCADE"), nullable=False)
    version = Column(Integer, nullable=False)
    criteria = Column(JSONB, nullable=False)
    created_at = Column(DateTime(timezone=True), default=utcnow, nullable=False)


class ResumeVersion(AccountScoped, Base):
    __tablename__ = "agent_resume_versions"

    id = Column(UUID, primary_key=True, default=uuid.uuid4)
    account_id = Column(
        UUID, ForeignKey("accounts.id", ondelete="CASCADE"), nullable=False, index=True
    )
    resume_id = Column(
        UUID, ForeignKey("resumes.id", ondelete="RESTRICT"), nullable=False, unique=True
    )
    role = Column(String(120), nullable=False)
    language = Column(String(2), nullable=False)
    original = deferred(Column(LargeBinary, nullable=False))
    sha256 = Column(String(64), nullable=False)
    facts = deferred(Column(JSONB, nullable=False))
    created_at = Column(DateTime(timezone=True), default=utcnow, nullable=False)
    approved_at = Column(DateTime(timezone=True))
    revoked_at = Column(DateTime(timezone=True))

    @property
    def status(self):
        if self.revoked_at:
            return "revoked"
        return "approved" if self.approved_at else "pending"


class Listing(AccountScoped, Base):
    """Latest observation. JobNavigator remains the owner of the job itself."""

    __tablename__ = "agent_listings"
    __table_args__ = (UniqueConstraint("account_id", "source", "external_id"),)

    id = Column(UUID, primary_key=True, default=uuid.uuid4)
    account_id = Column(UUID, ForeignKey("accounts.id", ondelete="CASCADE"), nullable=False)
    job_id = Column(UUID, ForeignKey("jobs.id", ondelete="CASCADE"), nullable=False, index=True)
    source = Column(String(40), nullable=False)
    external_id = Column(String, nullable=False)
    market = Column(String(20), nullable=False)
    url = Column(String, nullable=False)
    content_hash = Column(String(64), nullable=False)
    version = Column(Integer, default=1, nullable=False)
    first_seen = Column(DateTime(timezone=True), default=utcnow, nullable=False)
    attributes = Column(JSONB, nullable=False, default=dict, server_default="{}")
    last_seen = Column(DateTime(timezone=True), default=utcnow, nullable=False)


class SourceState(AccountScoped, Base):
    __tablename__ = "agent_source_states"
    __table_args__ = (UniqueConstraint("account_id", "source"),)

    id = Column(UUID, primary_key=True, default=uuid.uuid4)
    account_id = Column(UUID, ForeignKey("accounts.id", ondelete="CASCADE"), nullable=False)
    source = Column(String(40), nullable=False)
    status = Column(String(40), nullable=False)
    cursor = Column(JSONB, nullable=False, default=dict)
    last_attempt = Column(DateTime(timezone=True), nullable=False)
    last_success = Column(DateTime(timezone=True))
    stats = Column(JSONB, nullable=False, default=dict)
    run_id = Column(UUID, nullable=False)


class Digest(AccountScoped, Base):
    __tablename__ = "agent_digests"
    __table_args__ = (UniqueConstraint("account_id", "local_date"),)

    id = Column(UUID, primary_key=True, default=uuid.uuid4)
    account_id = Column(UUID, ForeignKey("accounts.id", ondelete="CASCADE"), nullable=False)
    local_date = Column(Date, nullable=False)
    snapshot = Column(JSONB, nullable=False)
    status = Column(String(24), nullable=False)
    message_id = Column(String(256), nullable=False)
    attempts = Column(Integer, nullable=False, default=1, server_default="1")
    created_at = Column(DateTime(timezone=True), nullable=False, default=utcnow)
    updated_at = Column(DateTime(timezone=True), nullable=False, default=utcnow)
