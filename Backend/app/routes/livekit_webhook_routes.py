
import hashlib

from fastapi import APIRouter, Request, HTTPException, status
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError

from livekit import api

from app.db.database import SessionLocal
from app.db.models.call import Call, CallParticipant
from app.db.models.call_reliability import (
    LiveKitWebhookEvent,
    CallCleanupJob,
)
from app.core.config import settings
from app.utils.timezone import now_ist, to_ist_iso
from app.realtime.socketio_app import emit_call_event
from app.routes.call_routes import cancel_ringing_timeout
from app.services.call_chat_log import emit_call_chat_event, persist_call_chat_event


router = APIRouter(
    prefix="/webhooks",
    tags=["LiveKit Webhooks"],
)

TERMINAL_STATUSES = ("ended", "rejected", "missed")
ACTIVE_STATUSES = ("ringing", "active")


# ============================================================
# LIVEKIT WEBHOOK VERIFICATION
# ============================================================

def _verify_livekit_webhook(body: str, authorization: str):
    if not (
        settings.LIVEKIT_API_KEY
        and settings.LIVEKIT_API_SECRET
    ):
        raise HTTPException(
            status_code=503,
            detail="LiveKit webhook verification is not configured",
        )

    try:
        verifier = api.TokenVerifier(
            settings.LIVEKIT_API_KEY,
            settings.LIVEKIT_API_SECRET,
        )

        receiver = api.WebhookReceiver(verifier)
        return receiver.receive(body, authorization)

    except Exception as exc:
        print("LiveKit webhook verification failed:", repr(exc))

        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid LiveKit webhook signature",
        )


# ============================================================
# WEBHOOK HELPERS
# ============================================================

def _get_user_id(event):
    participant = getattr(event, "participant", None)
    identity = (
        getattr(participant, "identity", None)
        if participant
        else None
    )

    if not identity:
        return None

    try:
        return int(identity)
    except (TypeError, ValueError):
        return None


def _get_participant_ids(db: Session, call_id: int):
    return [
        row[0]
        for row in (
            db.query(CallParticipant.user_id)
            .filter(CallParticipant.call_id == call_id)
            .all()
        )
    ]


async def _emit_to_users(user_ids, event_name: str, payload: dict):
    for user_id in set(user_ids):
        try:
            await emit_call_event(
                user_id,
                event_name,
                payload,
            )
        except Exception as exc:
            print(
                f"Webhook event emit failed: "
                f"{event_name}, user={user_id}:",
                repr(exc),
            )


def _get_webhook_event_id(event, raw_body: bytes) -> str:
    """
    Use LiveKit event ID for idempotency.
    If the SDK payload does not expose an ID, use a stable
    SHA-256 hash of the signed request body.
    """
    event_id = getattr(event, "id", None)

    if event_id:
        return str(event_id)

    return "body-sha256-" + hashlib.sha256(raw_body).hexdigest()


def _queue_room_cleanup_in_transaction(
    db: Session,
    room_name: str,
):
    """
    Persist room deletion in the same transaction as the webhook
    state change. Avoid adding another pending deletion job for
    the same room.
    """
    existing_job = (
        db.query(CallCleanupJob)
        .filter(
            CallCleanupJob.job_type == "delete_room",
            CallCleanupJob.room_name == room_name,
            CallCleanupJob.status == "pending",
        )
        .with_for_update()
        .first()
    )

    if existing_job:
        return

    db.add(
        CallCleanupJob(
            job_type="delete_room",
            room_name=room_name,
            user_id=None,
            status="pending",
            attempts=0,
            next_retry_at=now_ist(),
        )
    )


def _mark_pending_participants_missed(
    participants,
    current_time,
):
    for participant in participants:
        if participant.status in ("invited", "accepted"):
            participant.status = "missed"
            participant.left_at = current_time


def _get_call_for_room(db: Session, room_name: str):
    return (
        db.query(Call)
        .filter(Call.room_name == room_name)
        .with_for_update()
        .first()
    )


def _count_joined_participants(db: Session, call_id: int):
    return (
        db.query(CallParticipant)
        .filter(
            CallParticipant.call_id == call_id,
            CallParticipant.status == "joined",
        )
        .count()
    )


def _count_pending_participants(db: Session, call_id: int):
    return (
        db.query(CallParticipant)
        .filter(
            CallParticipant.call_id == call_id,
            CallParticipant.status.in_(["invited", "accepted"]),
        )
        .count()
    )


# ============================================================
# LIVEKIT WEBHOOK ENDPOINT
# ============================================================

@router.post("/livekit")
async def receive_livekit_webhook(request: Request):
    raw_body = await request.body()

    try:
        body = raw_body.decode("utf-8")
    except UnicodeDecodeError:
        raise HTTPException(
            status_code=400,
            detail="Invalid webhook request body",
        )

    authorization = request.headers.get("Authorization")

    if not authorization:
        raise HTTPException(
            status_code=401,
            detail="Missing webhook authorization header",
        )

    event = _verify_livekit_webhook(body, authorization)

    event_type = getattr(event, "event", None)

    if not event_type:
        raise HTTPException(
            status_code=400,
            detail="Webhook event type is missing",
        )

    event_id = _get_webhook_event_id(event, raw_body)

    room = getattr(event, "room", None)
    room_name = getattr(room, "name", None) if room else None

    db: Session = SessionLocal()

    notification_users = []
    notifications = []
    room_cleanup_required = False
    cancel_timeout_call_id = None
    chat_event = None

    try:
        # ----------------------------------------------------
        # 1. REGISTER EVENT FOR DUPLICATE PROTECTION
        # ----------------------------------------------------

        db.add(
            LiveKitWebhookEvent(
                event_id=event_id,
                event_type=event_type,
                room_name=room_name,
            )
        )

        try:
            db.flush()
        except IntegrityError:
            db.rollback()

            return {
                "message": "Duplicate webhook event ignored",
                "event": event_type,
                "event_id": event_id,
            }

        # ----------------------------------------------------
        # 2. ACKNOWLEDGE EVENTS WITHOUT ROOM INFORMATION
        # ----------------------------------------------------

        if not room_name:
            db.commit()

        if cancel_timeout_call_id is not None or call.status in TERMINAL_STATUSES:
            cancel_ringing_timeout(call_id)

            return {
                "message": "Webhook acknowledged; room information missing",
                "event": event_type,
                "event_id": event_id,
            }

        # ----------------------------------------------------
        # 3. FIND CALL
        # ----------------------------------------------------

        call = _get_call_for_room(db, room_name)

        if not call:
            db.commit()

        if cancel_timeout_call_id is not None or call.status in TERMINAL_STATUSES:
            cancel_ringing_timeout(call_id)

            return {
                "message": "Room not found; event ignored",
                "event": event_type,
                "room_name": room_name,
            }

        call_id = call.call_id
        current_time = now_ist()

        # ----------------------------------------------------
        # 4. PARTICIPANT JOINED
        # ----------------------------------------------------

        if event_type == "participant_joined":
            user_id = _get_user_id(event)

            if user_id is not None and call.status in ACTIVE_STATUSES:
                participant = (
                    db.query(CallParticipant)
                    .filter(
                        CallParticipant.call_id == call_id,
                        CallParticipant.user_id == user_id,
                    )
                    .with_for_update()
                    .first()
                )

                if participant and participant.status in (
                    "invited",
                    "accepted",
                    "left",
                ):
                    participant.status = "joined"

                    if participant.joined_at is None:
                        participant.joined_at = current_time

                    participant.left_at = None

                    if call.status == "ringing":
                        call.status = "active"

                    if call.started_at is None:
                        call.started_at = current_time

                    has_pending_invited = (
                        db.query(CallParticipant.id)
                        .filter(
                            CallParticipant.call_id == call_id,
                            CallParticipant.user_id != call.initiated_by,
                            CallParticipant.status == "invited",
                        )
                        .first()
                        is not None
                    )
                    if not has_pending_invited:
                        cancel_timeout_call_id = call_id

                    notification_users = [
                        uid
                        for uid in _get_participant_ids(db, call_id)
                        if uid != user_id
                    ]

                    notifications.append(
                        (
                            "call:joined",
                            {
                                "call_id": call_id,
                                "joined_by": user_id,
                                "status": "joined",
                                "connected_at": to_ist_iso(call.started_at),
                                "timestamp": to_ist_iso(current_time),
                                "source": "livekit_webhook",
                            },
                        )
                    )

        # ----------------------------------------------------
        # 5. PARTICIPANT LEFT
        # ----------------------------------------------------

        elif event_type == "participant_left":
            user_id = _get_user_id(event)

            if user_id is not None and call.status in ACTIVE_STATUSES:
                participant = (
                    db.query(CallParticipant)
                    .filter(
                        CallParticipant.call_id == call_id,
                        CallParticipant.user_id == user_id,
                    )
                    .with_for_update()
                    .first()
                )

                if participant and participant.status == "joined":
                    participant.status = "left"
                    participant.left_at = current_time

                    if call.presenter_user_id is not None and int(call.presenter_user_id) == int(user_id):
                        call.presenter_user_id = None
                        notifications.append(
                            (
                                "call:screen_share_stopped",
                                {
                                    "call_id": call_id,
                                    "presenter_user_id": None,
                                    "lock_generation": int(getattr(call, "screen_share_generation", 0) or 0),
                                    "stopped_by": user_id,
                                    "timestamp": to_ist_iso(current_time),
                                    "source": "livekit_webhook",
                                },
                            )
                        )

                    notification_users = _get_participant_ids(
                        db,
                        call_id,
                    )

                    notifications.append(
                        (
                            "call:left",
                            {
                                "call_id": call_id,
                                "left_by": user_id,
                                "status": "left",
                                "timestamp": to_ist_iso(current_time),
                                "source": "livekit_webhook",
                            },
                        )
                    )

                    remaining_joined = _count_joined_participants(
                        db,
                        call_id,
                    )

                    remaining_pending = _count_pending_participants(
                        db,
                        call_id,
                    )

                    # End only when nobody is joined and nobody
                    # is still invited or accepted.
                    if remaining_joined == 0 and remaining_pending == 0:
                        final_status = (
                            "ended"
                            if call.started_at is not None
                            else "missed"
                        )

                        call.status = final_status
                        call.ended_at = call.ended_at or current_time
                        call.presenter_user_id = None

                        pending = (
                            db.query(CallParticipant)
                            .filter(
                                CallParticipant.call_id == call_id,
                                CallParticipant.status.in_(
                                    ["invited", "accepted"]
                                ),
                            )
                            .with_for_update()
                            .all()
                        )

                        _mark_pending_participants_missed(
                            pending,
                            current_time,
                        )

                        room_cleanup_required = True
                        chat_event = persist_call_chat_event(db, call)

                        notifications.append(
                            (
                                "call:ended",
                                {
                                    "call_id": call_id,
                                    "status": final_status,
                                    "timestamp": to_ist_iso(current_time),
                                    "source": "livekit_webhook",
                                },
                            )
                        )

        # ----------------------------------------------------
        # 6. PARTICIPANT CONNECTION ABORTED
        # ----------------------------------------------------

        elif event_type == "participant_connection_aborted":
            user_id = _get_user_id(event)

            if user_id is not None and call.status in ACTIVE_STATUSES:
                participant = (
                    db.query(CallParticipant)
                    .filter(
                        CallParticipant.call_id == call_id,
                        CallParticipant.user_id == user_id,
                    )
                    .with_for_update()
                    .first()
                )

                if participant and participant.status in (
                    "invited",
                    "accepted",
                ):
                    participant.status = "missed"
                    participant.left_at = current_time

                    notification_users = _get_participant_ids(
                        db,
                        call_id,
                    )

                    notifications.append(
                        (
                            "call:missed",
                            {
                                "call_id": call_id,
                                "missed_user_id": user_id,
                                "status": "missed",
                                "timestamp": to_ist_iso(current_time),
                                "source": "livekit_webhook",
                            },
                        )
                    )

                    remaining_joined = _count_joined_participants(
                        db,
                        call_id,
                    )

                    remaining_pending = _count_pending_participants(
                        db,
                        call_id,
                    )

                    if remaining_joined == 0 and remaining_pending == 0:
                        call.status = "missed"
                        call.ended_at = call.ended_at or current_time
                        call.presenter_user_id = None

                        room_cleanup_required = True
                        chat_event = persist_call_chat_event(db, call)

                        notifications.append(
                            (
                                "call:ended",
                                {
                                    "call_id": call_id,
                                    "status": "missed",
                                    "timestamp": to_ist_iso(current_time),
                                    "source": "livekit_webhook",
                                },
                            )
                        )

        # ----------------------------------------------------
        # 7. ROOM FINISHED
        # ----------------------------------------------------

        elif event_type == "room_finished":
            if call.status not in TERMINAL_STATUSES:
                participants = (
                    db.query(CallParticipant)
                    .filter(
                        CallParticipant.call_id == call_id
                    )
                    .with_for_update()
                    .all()
                )

                notification_users = [
                    participant.user_id
                    for participant in participants
                ]

                for participant in participants:
                    if participant.status in ("joined", "accepted") or (
                        call.started_at is not None and participant.user_id == call.initiated_by
                    ):
                        participant.status = "left"
                        participant.left_at = current_time

                    elif participant.status == "invited":
                        participant.status = "missed"
                        participant.left_at = current_time

                call.status = (
                    "ended"
                    if call.started_at is not None
                    else "missed"
                )
                call.ended_at = call.ended_at or current_time
                call.presenter_user_id = None
                cancel_timeout_call_id = call_id
                chat_event = persist_call_chat_event(db, call)

                notifications.append(
                    (
                        "call:ended",
                        {
                            "call_id": call_id,
                            "status": call.status,
                            "timestamp": to_ist_iso(current_time),
                            "source": "livekit_webhook",
                        },
                    )
                )

            # Do not queue room deletion here: LiveKit has already
            # reported that this room has finished.

        # ----------------------------------------------------
        # 8. OTHER VERIFIED LIVEKIT EVENTS
        # ----------------------------------------------------

        # Unknown but verified event types are recorded and acknowledged.
        # The event record is committed below.

        # ----------------------------------------------------
        # 9. SAVE CLEANUP JOB IN THE SAME TRANSACTION
        # ----------------------------------------------------

        if room_cleanup_required:
            _queue_room_cleanup_in_transaction(
                db,
                room_name,
            )

        # Event record, call state, participant state and cleanup
        # job are committed atomically.
        db.commit()

        if cancel_timeout_call_id is not None or call.status in TERMINAL_STATUSES:
            cancel_ringing_timeout(call_id)

    except Exception as exc:
        db.rollback()

        print(
            f"LiveKit webhook processing failed for room {room_name}:",
            repr(exc),
        )

        raise HTTPException(
            status_code=500,
            detail="Unable to process LiveKit webhook",
        )

    finally:
        db.close()

    # Emit Socket.IO events only after the database commit succeeds.
    await emit_call_chat_event(chat_event)
    for event_name, payload in notifications:
        await _emit_to_users(
            notification_users,
            event_name,
            payload,
        )

    return {
        "message": "Webhook processed successfully",
        "event": event_type,
        "event_id": event_id,
        "room_name": room_name,
    }
