
from sqlalchemy import (
    Boolean,
    Column,
    Integer,
    String,
    DateTime,
    ForeignKey,
    UniqueConstraint,
    Index,
)

from app.db.database import Base
from app.utils.timezone import now_ist

from app.db.models.chat import ChatSession
from app.db.models.user import User

class Call(Base):
    __tablename__ = "calls"

    call_id = Column(Integer, primary_key=True, index=True, autoincrement=True)

    chat_id = Column(String(255), 
    ForeignKey("chat_sessions.chat_id", 
    ondelete="CASCADE"),
    nullable=False, 
    index=True)

    company_id = Column(
        Integer,
        ForeignKey("companies.company_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )

    branch_id = Column(
        Integer,
        ForeignKey("company_branches.branch_id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )

    initiated_by = Column(
        Integer,
        ForeignKey("users.user_id", ondelete="RESTRICT"),
        nullable=False,
    )

    call_type = Column(String(10), nullable=False)  # audio / video
    room_name = Column(String(255), nullable=False, unique=True)
    status = Column(String(20), nullable=False, default="ringing")
    presenter_user_id = Column(Integer, nullable=True)
    screen_share_generation = Column(Integer, nullable=False, default=0)

    started_at = Column(DateTime, nullable=True)
    ended_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=now_ist, nullable=False)

  

class CallParticipant(Base):
    __tablename__ = "call_participants"

    id = Column(Integer, primary_key=True, index=True, autoincrement=True)

    call_id = Column(
        Integer,
        ForeignKey("calls.call_id", ondelete="CASCADE"),
        nullable=False,
    )

    user_id = Column(
        Integer,
        ForeignKey("users.user_id", ondelete="CASCADE"),
        nullable=False,
    )

    status = Column(String(20), nullable=False, default="invited")
    joined_at = Column(DateTime, nullable=True)
    left_at = Column(DateTime, nullable=True)
    intentional_leave = Column(Boolean, nullable=False, default=False)
    deleted_at = Column(DateTime, nullable=True)

    __table_args__ = (
        UniqueConstraint("call_id", "user_id", name="uq_call_participant"),
        Index("ix_call_participants_user_id", "user_id"),
    )

    