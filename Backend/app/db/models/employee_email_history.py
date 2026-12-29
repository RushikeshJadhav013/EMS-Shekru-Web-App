from sqlalchemy import Column, Integer, String, Text, DateTime, ForeignKey, Index
from app.db.database import Base
from app.utils.timezone import now_ist


class EmployeeEmailHistory(Base):
    __tablename__ = "employee_email_history"

    id = Column(Integer, primary_key=True, index=True, autoincrement=True)

    company_id = Column(
        Integer,
        ForeignKey("companies.company_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )

    sender_id = Column(
        Integer,
        ForeignKey("users.user_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )

    recipient_id = Column(
        Integer,
        ForeignKey("users.user_id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )

    recipient_email = Column(String(255), nullable=False)
    subject = Column(String(500), nullable=False)
    message = Column(Text, nullable=False)
    status = Column(String(20), nullable=False)

    batch_id = Column(String(36), nullable=False, index=True)

    sent_at = Column(DateTime, default=now_ist, nullable=False)

    __table_args__ = (
        Index("ix_email_history_sender_company", "sender_id", "company_id"),
    )