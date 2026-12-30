"""Idempotent persistence and realtime broadcast for structured in-chat call log cards."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy.orm import Session

from app.db.models.call import Call, CallParticipant
from app.db.models.chat import ChatMember, ChatMessage, ChatSession
from app.db.models.user import User
from app.realtime.socketio_app import emit_chat_new_message, emit_chat_user_notification
from app.utils.timezone import IST, now_ist, to_ist_iso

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


def build_call_log_metadata(
    call: Call,
    *,
    chat_type: Optional[str] = None,
    initiator_name: Optional[str] = None,
    participant_status: Optional[str] = None,
) -> dict:
    """Build structured call-log metadata shared across REST and Socket.IO payloads."""
    duration_seconds: Optional[int] = None
    if call.started_at and call.ended_at:
        duration_seconds = max(0, int((call.ended_at - call.started_at).total_seconds()))

    started_iso = to_ist_iso(call.started_at)
    ended_iso = to_ist_iso(call.ended_at)
    return {
        "call_id": call.call_id,
        "call_type": call.call_type,
        "call_mode": chat_type,
        "call_status": call.status,
        "participant_status": participant_status,
        "initiator_name": initiator_name,
        "duration_seconds": duration_seconds,
        "started_at": started_iso,
        "connected_at": started_iso,
        "ended_at": ended_iso,
        "can_rejoin": call.status in ("ringing", "active"),
    }


def persist_call_chat_event(
    db: Session,
    call: Call,
) -> Optional[tuple]:
    """
    Create a single idempotent ChatMessage for a finished/missed/rejected call.
    Returns (chat_type, chat_id, room_payload, per_user_notifications) to broadcast after db.commit().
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

    initiator = db.query(User).filter(User.user_id == call.initiated_by).first()
    initiator_name = initiator.name if initiator else str(call.initiated_by)

    ts_utc = datetime.now(timezone.utc).replace(tzinfo=None)
    ts_aware_utc = ts_utc.replace(tzinfo=timezone.utc)
    ts_ist = ts_aware_utc.astimezone(IST)
    created_ist_iso = ts_ist.isoformat()
    content = _format_call_summary(call)

    msg_row = ChatMessage(
        msg_id=msg_id,
        chat_id=call.chat_id,
        sender_id=call.initiated_by,
        content=content,
        timestamp=ts_utc,
        read_by=[call.initiated_by],
        message_type="call_log",
        is_system_message=True,
        call_id=call.call_id,
    )
    db.add(msg_row)
    chat.last_message_at = now_ist()

    base_meta = build_call_log_metadata(
        call,
        chat_type=chat.chat_type,
        initiator_name=initiator_name,
        participant_status=None,
    )
    payload = {
        "id": msg_id,
        "message_id": msg_id,
        "sender_id": call.initiated_by,
        "content": content,
        "timestamp": ts_aware_utc.timestamp(),
        "timestamp_ist": created_ist_iso,
        "read_by": [call.initiated_by],
        "time_ist": ts_ist.strftime("%H:%M:%S"),
        "message_type": "call_log",
        "is_system_message": True,
        "is_editable": False,
        **base_meta,
    }

    part_status_by_uid = {
        int(row.user_id): row.status
        for row in db.query(CallParticipant).filter(CallParticipant.call_id == call.call_id).all()
    }
    chat_member_ids = [
        int(uid)
        for (uid,) in db.query(ChatMember.user_id).filter(ChatMember.chat_id == chat.chat_id).all()
    ]
    per_user_notifications: list[tuple[int, dict]] = []
    for uid in sorted(set(chat_member_ids)):
        user_msg = {
            **payload,
            "participant_status": part_status_by_uid.get(uid),
        }
        per_user_notifications.append(
            (
                uid,
                {
                    "chat_id": chat.chat_id,
                    "chat_type": chat.chat_type,
                    "msg_id": msg_id,
                    "message_id": msg_id,
                    "sender_id": int(call.initiated_by),
                    "sender_name": initiator_name,
                    "notification_type": "call_log",
                    "message_type": "call_log",
                    "is_system_message": True,
                    "is_editable": False,
                    "title": f"{initiator_name}",
                    "message": content,
                    "created_at": created_ist_iso,
                    "message_data": user_msg,
                },
            )
        )

    return (chat.chat_type, chat.chat_id, payload, per_user_notifications)


async def emit_call_chat_event(event_info: Optional[tuple]) -> None:
    if not event_info:
        return
    if len(event_info) == 3:
        chat_type, chat_id, payload = event_info
        per_user_notifications = []
    else:
        chat_type, chat_id, payload, per_user_notifications = event_info

    try:
        await emit_chat_new_message(chat_type, chat_id, payload)
        for uid, notif_payload in per_user_notifications:
            await emit_chat_user_notification([uid], notif_payload)
    except Exception:
        logger.exception("Failed emitting call chat record: chat_id=%s", chat_id)
