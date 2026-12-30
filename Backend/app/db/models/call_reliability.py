
from sqlalchemy import Column, Integer, String, DateTime, Text, Index

from app.db.database import Base
from app.utils.timezone import now_ist


class LiveKitWebhookEvent(Base):
    __tablename__ = "livekit_webhook_events"

    id = Column(Integer, primary_key=True, autoincrement=True)
    event_id = Column(String(255), nullable=False, unique=True)
    event_type = Column(String(100), nullable=False)
    room_name = Column(String(255), nullable=True)
    processed_at = Column(DateTime, nullable=False, default=now_ist)
    created_at = Column(DateTime, nullable=False, default=now_ist)


class CallCleanupJob(Base):
    __tablename__ = "call_cleanup_jobs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    job_type = Column(String(50), nullable=False)
    room_name = Column(String(255), nullable=False)
    user_id = Column(Integer, nullable=True)

    status = Column(String(20), nullable=False, default="pending")
    attempts = Column(Integer, nullable=False, default=0)
    next_retry_at = Column(DateTime, nullable=False, default=now_ist)
    last_error = Column(Text, nullable=True)

    created_at = Column(DateTime, nullable=False, default=now_ist)
    updated_at = Column(
        DateTime,
        nullable=False,
        default=now_ist,
        onupdate=now_ist,
    )

    __table_args__ = (
        Index(
            "ix_call_cleanup_status_retry",
            "status",
            "next_retry_at",
        ),
    )
