"""Idempotent persistence and realtime broadcast for in-chat call event records."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy.orm import Session

from app.db.models.call import Call
from app.db.models.chat import ChatMessage, ChatSession
from app.realtime.socketio_app import emit_chat_new_message
from app.utils.timezone import now_ist

logger = logging.getLogger(__name__)


def _format_call_summary(call: Call) -> str:
    label = "Video call" if str(call.call_type).lower() == "video" else "Audio call"
    if call.status == "ended" and call.started_at and call.ended_at:
        seconds = max(0, int((call.ended_at - call.started_at).total_seconds()))
        mins, rem = divmod(seconds, 60)
        hours, mins = divmod(mins, 60)
        duration = f"{hours}:{mins:02d}:{rem:02d}" if hours else f"{mins:02d}:{rem:02d}"
        return f"{label} ended • {duration}"
    if call.status == "rejected":
        return f"{label} declined"
    if call.status == "missed":
        return f"Missed {label.lower()}"
    return f"{label} ended"


def persist_call_chat_event(
    db: Session,
    call: Call,
) -> Optional[tuple[str, str, dict]]:
    """
    Create a single idempotent ChatMessage for a finished/missed/rejected call.
    Returns (chat_type, chat_id, message_dict) to broadcast after db.commit().
    """
    if call.status not in ("ended", "rejected", "missed"):
        return None

    msg_id = f"call-event-{call.call_id}"
    existing = (
        db.query(ChatMessage.msg_id)
        .filter(ChatMessage.msg_id == msg_id)
        .first()
    )
    if existing:
        return None

    chat = (
        db.query(ChatSession)
        .filter(ChatSession.chat_id == call.chat_id)
        .first()
    )
    if not chat or chat.is_deleted:
        return None

    ts_utc = datetime.now(timezone.utc).replace(tzinfo=None)
    ts_aware_utc = ts_utc.replace(tzinfo=timezone.utc)
    from app.utils.timezone import IST

    ts_ist = ts_aware_utc.astimezone(IST)
    content = _format_call_summary(call)

    msg_row = ChatMessage(
        msg_id=msg_id,
        chat_id=call.chat_id,
        sender_id=call.initiated_by,
        content=content,
        timestamp=ts_utc,
        read_by=[call.initiated_by],
    )
    db.add(msg_row)
    chat.last_message_at = now_ist()

    payload = {
        "id": msg_id,
        "sender_id": call.initiated_by,
        "content": content,
        "timestamp": ts_aware_utc.timestamp(),
        "timestamp_ist": ts_ist.isoformat(),
        "read_by": [call.initiated_by],
        "time_ist": ts_ist.strftime("%H:%M:%S"),
    }
    return (chat.chat_type, chat.chat_id, payload)


async def emit_call_chat_event(event_info: Optional[tuple[str, str, dict]]) -> None:
    if not event_info:
        return
    chat_type, chat_id, payload = event_info
    try:
        await emit_chat_new_message(chat_type, chat_id, payload)
    except Exception:
        logger.exception("Failed emitting call chat record: chat_id=%s", chat_id)
