from sqlalchemy import (
    Column,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.sql import func

from app.db.database import Base


class PerformanceReportEmailLog(Base):
    """Tracks monthly performance-report emails so the job does not send twice."""

    __tablename__ = "performance_report_email_logs"
    __table_args__ = (
        UniqueConstraint(
            "company_id",
            "user_id",
            "report_year",
            "report_month",
            name="uq_perf_report_email_company_user_month",
        ),
    )

    log_id = Column(Integer, primary_key=True, autoincrement=True)
    company_id = Column(
        Integer,
        ForeignKey("companies.company_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    user_id = Column(
        Integer,
        ForeignKey("users.user_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    report_year = Column(Integer, nullable=False)
    report_month = Column(Integer, nullable=False)
    status = Column(String(20), nullable=False, default="sent")
    error_message = Column(Text, nullable=True)
    sent_at = Column(DateTime, server_default=func.now(), nullable=False)
