import uuid
from datetime import date, datetime, timezone
from typing import List, Optional, TYPE_CHECKING
from sqlalchemy import CheckConstraint, Date, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.types import Uuid

from app.db.base import Base

if TYPE_CHECKING:
    from app.models.profile import Profile
    from app.models.symptom_log import SymptomLog


class DailyLog(Base):
    """
    One daily log per user per calendar day.
    Captures pain, mood, discharge, flow, notes, and child symptoms.
    """
    __tablename__ = "daily_logs"
    __table_args__ = (
        UniqueConstraint("user_id", "log_date", name="uq_user_log_date"),
        CheckConstraint("daily_impact IN ('none', 'some', 'major')", name="ck_daily_logs_daily_impact"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("profiles.user_id", ondelete="CASCADE"),
        index=True,
        nullable=False,
    )
    log_date: Mapped[date] = mapped_column(Date, index=True, nullable=False)
    # Nullable pain (Step 5 semantics): None = user did not provide a pain
    # value; 0 = user intentionally logged no pain. Historical rows keep
    # their stored 0 (never reinterpreted as missing).
    pain: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    daily_impact: Mapped[Optional[str]] = mapped_column(String(8), nullable=True)
    # Multi-select moods serialized as a JSON array string (e.g.
    # '["happy", "calm"]'); NULL = none logged. Legacy bare strings
    # ("happy") remain readable via the tolerant response parser.
    mood: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    discharge: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    flow: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
        nullable=False,
    )

    user: Mapped["Profile"] = relationship("Profile", back_populates="daily_logs")
    symptoms: Mapped[List["SymptomLog"]] = relationship(
        "SymptomLog", back_populates="daily_log", cascade="all, delete-orphan", lazy="selectin"
    )
