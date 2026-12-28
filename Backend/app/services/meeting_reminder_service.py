"""Meeting IST normalization and background reminder scheduler."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta
from typing import Optional

from sqlalchemy.orm import Session

from app.db.database import SessionLocal
from app.db.models.meeting import Meeting, MeetingParticipant
from app.db.models.notification import MeetingNotification
from app.utils.timezone import ensure_ist_aware, now_ist, to_ist_iso

logger = logging.getLogger(__name__)

REMINDER_POLL_INTERVAL_SECONDS = 30
REMINDER_GRACE_PAST_MINUTES = 5


def normalize_meeting_datetime_ist(dt: Optional[datetime]) -> Optional[datetime]:
    """Normalize naive/aware datetime to naive IST wall-clock independently of server OS timezone."""
    if dt is None:
        return None
    aware_ist = ensure_ist_aware(dt)
    return aware_ist.replace(tzinfo=None) if aware_ist is not None else None


def dispatch_due_meeting_reminders(
    db: Session,
    current_time: Optional[datetime] = None,
) -> int:
    """
    Create MeetingNotification reminders for any meetings whose
    (start_time - reminder_minutes) has arrived and has not yet been dispatched.
    Returns count of notifications created.
    """
    now = current_time or now_ist()
    min_start_window = now - timedelta(minutes=REMINDER_GRACE_PAST_MINUTES)

    candidates = (
        db.query(Meeting)
        .filter(
            Meeting.start_time.isnot(None),
            Meeting.reminder_minutes.isnot(None),
            Meeting.reminder_minutes > 0,
            Meeting.reminder_sent_at.is_(None),
            Meeting.start_time >= min_start_window,
        )
        .with_for_update()
        .all()
    )

    notifications_created = 0
    for meeting in candidates:
        trigger_at = meeting.start_time - timedelta(minutes=int(meeting.reminder_minutes))
        if trigger_at > now:
            continue

        participant_ids = {
            uid
            for (uid,) in (
                db.query(MeetingParticipant.user_id)
                .filter(MeetingParticipant.meeting_id == meeting.id)
                .all()
            )
        }
        if meeting.created_by_id is not None:
            participant_ids.add(meeting.created_by_id)

        start_str = to_ist_iso(meeting.start_time) or ""
        mins = int(meeting.reminder_minutes)
        for uid in sorted(participant_ids):
            db.add(
                MeetingNotification(
                    user_id=uid,
                    meeting_id=meeting.id,
                    notification_type="Meeting Reminder",
                    title="Meeting Reminder",
                    message=(
                        f"Reminder: Meeting '{meeting.title}' starts in {mins} minute(s) "
                        f"at {start_str}."
                    ),
                    is_read=False,
                    created_at=now,
                )
            )
            notifications_created += 1

        meeting.reminder_sent_at = now

    if candidates:
        db.commit()

    return notifications_created


async def meeting_reminder_loop() -> None:
    """Periodic background loop dispatching due meeting reminders."""
    while True:
        db: Session = SessionLocal()
        try:
            dispatch_due_meeting_reminders(db)
        except asyncio.CancelledError:
            raise
        except Exception:
            db.rollback()
            logger.exception("Meeting reminder scheduler iteration failed")
        finally:
            db.close()

        await asyncio.sleep(REMINDER_POLL_INTERVAL_SECONDS)
