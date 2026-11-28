import uuid
from datetime import datetime, timezone
from typing import List, Optional

from sqlalchemy import Boolean, DateTime, ForeignKey, JSON, String
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import Uuid

from app.db.base import Base


class CareConsent(Base):
    """Authoritative server-side Care AI data-sharing consent per user."""

    __tablename__ = "care_consents"

    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("profiles.user_id", ondelete="CASCADE"),
        primary_key=True,
    )
    consent_granted: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False
    )
    allowed_categories: Mapped[List[str]] = mapped_column(
        JSON, nullable=False, default=list
    )
    consent_version: Mapped[str] = mapped_column(
        String(32), nullable=False, default="v1"
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )
    revoked_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
