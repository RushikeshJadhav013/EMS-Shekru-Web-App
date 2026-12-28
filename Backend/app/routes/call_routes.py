
import json
import uuid
import asyncio
import logging
from datetime import timedelta

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session
from livekit import api

from app.dependencies import get_current_user, get_tenant_scope
from app.db.database import get_db, SessionLocal
from app.db.models.user import User
from app.db.models.chat import ChatSession, ChatMember
from app.db.models.call import Call, CallParticipant
from app.schemas.call_schema import CallStartRequest, CallTokenResponse
from app.core.config import settings
from app.enums import RoleEnum
from app.utils.employee_status import is_ex_employee
from app.utils.tenant_scope import user_in_tenant_scope_clauses
from app.utils.timezone import now_ist, to_ist_iso
from app.realtime.socketio_app import emit_call_event, emit_incoming_call
from app.services.call_reliability import (
    enqueue_room_cleanup,
    enqueue_participant_cleanup,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/calls", tags=["Calls"])

TERMINAL_CALL_STATUSES = ("ended", "rejected", "missed")
ACTIVE_CALL_STATUSES = ("ringing", "active")

RINGING_TIMEOUT_SECONDS = 90
RINGING_CALL_TIMEOUT = 90

LIVEKIT_TOKEN_TTL_MINUTES = 60
LIVEKIT_ROOM_EMPTY_TIMEOUT_SECONDS = 300
LIVEKIT_ROOM_DEPARTURE_TIMEOUT_SECONDS = 30

STALE_CALL_CHECK_INTERVAL_SECONDS = 60
STALE_CALL_MIN_AGE_MINUTES = 5
STALE_CALL_HARD_MAX_AGE_HOURS = 24

_ringing_timeout_tasks: dict[int, asyncio.Task] = {}


# ============================================================
# TIMEOUT HELPERS
# ============================================================

def _schedule_ringing_timeout(
    call_id: int,
    timeout_seconds: int = RINGING_TIMEOUT_SECONDS,
) -> asyncio.Task:
    cancel_ringing_timeout(call_id)

    task = asyncio.create_task(
        _mark_call_missed_after_timeout(call_id, timeout_seconds)
    )

    _ringing_timeout_tasks[call_id] = task
    return task


def cancel_ringing_timeout(call_id: int) -> None:
    task = _ringing_timeout_tasks.pop(call_id, None)

    if task is not None and not task.done():
        try:
            current_task = asyncio.current_task()
        except RuntimeError:
            current_task = None

        if task is not current_task:
            task.cancel()


def _has_pending_invited_invitees(db: Session, call: Call) -> bool:
    db.flush()

    return (
        db.query(CallParticipant.id)
        .filter(
            CallParticipant.call_id == call.call_id,
            CallParticipant.user_id != call.initiated_by,
            CallParticipant.status == "invited",
        )
        .first()
        is not None
    )


# ============================================================
# COMMON HELPERS
# ============================================================

def _user_scope_filters(scope: dict):
    return user_in_tenant_scope_clauses(
        company_id=scope.get("company_id"),
        branch_id=scope.get("branch_id"),
        user_alias=User,
        include_assigned_admins=True,
    )


def _get_active_user_in_scope(
    db: Session,
    user_id: int,
    scope: dict,
):
    user = (
        db.query(User)
        .filter(
            User.user_id == user_id,
            User.is_active.is_(True),
            *_user_scope_filters(scope),
        )
        .first()
    )

    if user and is_ex_employee(user):
        return None

    return user


def _assert_chat_membership(
    db: Session,
    chat_id: str,
    user_id: int,
):
    membership = (
        db.query(ChatMember)
        .filter(
            ChatMember.chat_id == chat_id,
            ChatMember.user_id == user_id,
        )
        .first()
    )

    if not membership:
        raise HTTPException(
            status_code=403,
            detail="You are no longer a member of this chat",
        )

    return membership


def _get_call_for_user(
    db: Session,
    call_id: int,
    current_user: User,
    scope: dict,
):
    call = (
        db.query(Call)
        .filter(
            Call.call_id == call_id,
            Call.company_id == scope.get("company_id"),
        )
        .with_for_update()
        .first()
    )

    if not call:
        raise HTTPException(
            status_code=404,
            detail="Call not found",
        )

    if (
        scope.get("branch_id") is not None
        and call.branch_id is not None
        and call.branch_id != scope.get("branch_id")
    ):
        raise HTTPException(
            status_code=403,
            detail="Call is outside your branch scope",
        )

    participant = (
        db.query(CallParticipant)
        .filter(
            CallParticipant.call_id == call_id,
            CallParticipant.user_id == current_user.user_id,
        )
        .with_for_update()
        .first()
    )

    if not participant:
        raise HTTPException(
            status_code=403,
            detail="You are not a participant in this call",
        )

    if not current_user.is_active or is_ex_employee(current_user):
        raise HTTPException(
            status_code=403,
            detail="Your account cannot access calls",
        )

    return call, participant


def _get_call_participant_ids(db: Session, call_id: int):
    return [
        row[0]
        for row in (
            db.query(CallParticipant.user_id)
            .filter(CallParticipant.call_id == call_id)
            .all()
        )
    ]


async def _safe_emit(
    user_id: int,
    event: str,
    payload: dict,
):
    try:
        await emit_call_event(user_id, event, payload)
    except Exception:
        logger.exception(
            "Socket event failed: event=%s user=%s",
            event,
            user_id,
        )


async def _notify_all_participants(
    user_ids: list,
    event: str,
    payload: dict,
):
    for user_id in set(user_ids):
        await _safe_emit(user_id, event, payload)


# ============================================================
# LIVEKIT HELPERS
# ============================================================

def _check_livekit_config():
    if not (
        settings.LIVEKIT_URL
        and settings.LIVEKIT_API_KEY
        and settings.LIVEKIT_API_SECRET
    ):
        raise HTTPException(
            status_code=503,
            detail="Calling service is not configured",
        )


def _normalize_profile_photo(
    photo_path: str | None,
) -> str | None:
    if not photo_path:
        return None

    normalized = str(photo_path).strip().replace("\\", "/")
    return normalized or None


def _create_livekit_token(
    room_name: str,
    user: User | int,
):
    _check_livekit_config()

    if isinstance(user, int):
        user_id = int(user)
        display_name = str(user_id)
        employee_id = None
        role_str = None
        profile_photo = None
    else:
        user_id = int(user.user_id)

        display_name = (
            getattr(user, "name", None) or str(user_id)
        ).strip()

        employee_id = getattr(user, "employee_id", None)

        role_val = getattr(user, "role", None)

        role_str = (
            role_val.value
            if hasattr(role_val, "value")
            else (str(role_val) if role_val else None)
        )

        profile_photo = _normalize_profile_photo(
            getattr(user, "profile_photo", None)
        )

    metadata_dict = {
        "user_id": user_id,
        "name": display_name,
        "display_name": display_name,
        "employee_id": employee_id,
        "role": role_str,
        "profile_photo": profile_photo,
    }

    token = (
        api.AccessToken(
            settings.LIVEKIT_API_KEY,
            settings.LIVEKIT_API_SECRET,
        )
        .with_identity(str(user_id))
        .with_name(display_name)
        .with_metadata(json.dumps(metadata_dict))
        .with_ttl(
            timedelta(minutes=LIVEKIT_TOKEN_TTL_MINUTES)
        )
        .with_grants(
            api.VideoGrants(
                room_join=True,
                room=room_name,
                can_publish=True,
                can_subscribe=True,
                can_publish_data=True,
            )
        )
    )

    return token.to_jwt()


async def _close_livekit_client(lkapi):
    if lkapi is not None:
        try:
            await lkapi.aclose()
        except Exception:
            logger.exception("LiveKit client close failed")


async def _delete_livekit_room(room_name: str):
    if room_name:
        enqueue_room_cleanup(room_name)


async def _remove_livekit_participant(
    room_name: str,
    user_id: int,
):
    if room_name and user_id is not None:
        enqueue_participant_cleanup(room_name, user_id)


# ============================================================
# CALL FINALIZATION
# ============================================================

def _finalize_if_no_invitees(
    db: Session,
    call: Call,
    final_status: str,
):
    db.flush()

    remaining_invitees = (
        db.query(CallParticipant)
        .filter(
            CallParticipant.call_id == call.call_id,
            CallParticipant.user_id != call.initiated_by,
            CallParticipant.status.in_(
                ["invited", "accepted", "joined"]
            ),
        )
        .count()
    )

    joined_count = (
        db.query(CallParticipant)
        .filter(
            CallParticipant.call_id == call.call_id,
            CallParticipant.status == "joined",
        )
        .count()
    )

    if remaining_invitees == 0 and joined_count == 0:
        current_time = now_ist()

        call.status = final_status
        call.ended_at = call.ended_at or current_time

        initiator = (
            db.query(CallParticipant)
            .filter(
                CallParticipant.call_id == call.call_id,
                CallParticipant.user_id == call.initiated_by,
            )
            .with_for_update()
            .first()
        )

        if initiator and initiator.status in ("invited", "accepted"):
            initiator.status = "missed"
            initiator.left_at = current_time

        return True

    return False


# ============================================================
# AUTOMATIC MISSED CALL TIMEOUT
# ============================================================

async def _mark_call_missed_after_timeout(
    call_id: int,
    timeout_seconds: int = RINGING_TIMEOUT_SECONDS,
):
    try:
        if timeout_seconds > 0:
            await asyncio.sleep(timeout_seconds)

        db = SessionLocal()

        room_name = None
        call_ended = False
        missed_user_ids = []
        participant_ids = []
        initiator_id = None
        final_status = None

        try:
            call = (
                db.query(Call)
                .filter(Call.call_id == call_id)
                .with_for_update()
                .first()
            )

            if not call or call.status not in ACTIVE_CALL_STATUSES:
                return

            current_time = now_ist()

            pending_participants = (
                db.query(CallParticipant)
                .filter(
                    CallParticipant.call_id == call_id,
                    CallParticipant.user_id != call.initiated_by,
                    CallParticipant.status == "invited",
                )
                .with_for_update()
                .all()
            )

            if not pending_participants:
                return

            for participant in pending_participants:
                participant.status = "missed"
                participant.left_at = current_time
                missed_user_ids.append(participant.user_id)

            db.flush()

            joined_count = (
                db.query(CallParticipant)
                .filter(
                    CallParticipant.call_id == call_id,
                    CallParticipant.status == "joined",
                )
                .count()
            )

            if joined_count == 0:
                remaining_invitees = (
                    db.query(CallParticipant)
                    .filter(
                        CallParticipant.call_id == call_id,
                        CallParticipant.user_id != call.initiated_by,
                        CallParticipant.status.in_(
                            ["invited", "accepted", "joined"]
                        ),
                    )
                    .count()
                )

                if remaining_invitees == 0:
                    final_status = (
                        "ended"
                        if call.started_at is not None
                        else "missed"
                    )

                    call.status = final_status
                    call.ended_at = call.ended_at or current_time
                    call_ended = True
                    room_name = call.room_name

                    initiator = (
                        db.query(CallParticipant)
                        .filter(
                            CallParticipant.call_id == call_id,
                            CallParticipant.user_id == call.initiated_by,
                        )
                        .with_for_update()
                        .first()
                    )

                    if initiator:
                        if (
                            final_status == "missed"
                            and initiator.status in ("invited", "accepted")
                        ):
                            initiator.status = "missed"
                            initiator.left_at = current_time

                        elif (
                            final_status == "ended"
                            and initiator.status == "joined"
                        ):
                            initiator.status = "left"
                            initiator.left_at = current_time

            db.commit()

            initiator_id = call.initiated_by
            participant_ids = _get_call_participant_ids(
                db,
                call_id,
            )

        except Exception:
            db.rollback()
            logger.exception(
                "Automatic missed-call processing failed: call_id=%s",
                call_id,
            )
            return

        finally:
            db.close()

        for user_id in set(missed_user_ids):
            await _safe_emit(
                user_id,
                "call:missed",
                {
                    "call_id": call_id,
                    "status": "missed",
                    "timestamp": to_ist_iso(now_ist()),
                },
            )

        if (
            initiator_id
            and missed_user_ids
            and initiator_id not in missed_user_ids
        ):
            await _safe_emit(
                initiator_id,
                "call:missed",
                {
                    "call_id": call_id,
                    "missed_user_ids": missed_user_ids,
                    "status": final_status or "active",
                    "timestamp": to_ist_iso(now_ist()),
                },
            )

        if call_ended and room_name:
            await _delete_livekit_room(room_name)

        if call_ended:
            await _notify_all_participants(
                participant_ids,
                "call:ended",
                {
                    "call_id": call_id,
                    "status": final_status,
                    "timestamp": to_ist_iso(now_ist()),
                },
            )

    except asyncio.CancelledError:
        raise

    except Exception:
        logger.exception(
            "Missed-call timeout task failed: call_id=%s",
            call_id,
        )

    finally:
        task = _ringing_timeout_tasks.get(call_id)

        if task is asyncio.current_task():
            _ringing_timeout_tasks.pop(call_id, None)


# ============================================================
# TIMEOUT RECOVERY AFTER SERVER RESTART
# ============================================================

async def _cleanup_stale_active_calls():
    """
    Reconcile calls stuck in ringing or active status
    when LiveKit room_finished webhooks were missed.
    """

    now = now_ist()

    min_age_cutoff = now - timedelta(
        minutes=STALE_CALL_MIN_AGE_MINUTES
    )

    hard_age_cutoff = now - timedelta(
        hours=STALE_CALL_HARD_MAX_AGE_HOURS
    )

    db = SessionLocal()

    try:
        candidates = (
            db.query(
                Call.call_id,
                Call.room_name,
                Call.created_at,
            )
            .filter(
                Call.status.in_(ACTIVE_CALL_STATUSES),
                Call.created_at <= min_age_cutoff,
                ~Call.call_id.in_(
                    db.query(CallParticipant.call_id).filter(
                        CallParticipant.user_id != Call.initiated_by,
                        CallParticipant.status == "invited",
                    )
                ),
            )
            .all()
        )

    except Exception:
        logger.exception("Stale call query failed")
        candidates = []

    finally:
        db.close()

    if not candidates:
        return

    livekit_rooms_by_name: dict[str, int] | None = None

    if (
        settings.LIVEKIT_URL
        and settings.LIVEKIT_API_KEY
        and settings.LIVEKIT_API_SECRET
    ):
        lkapi = None

        try:
            lkapi = api.LiveKitAPI(
                settings.LIVEKIT_URL,
                settings.LIVEKIT_API_KEY,
                settings.LIVEKIT_API_SECRET,
            )

            room_names = [
                row[1]
                for row in candidates
                if row[1]
            ]

            if room_names:
                resp = await lkapi.room.list_rooms(
                    api.ListRoomsRequest(names=room_names)
                )

                livekit_rooms_by_name = {
                    room.name: getattr(
                        room,
                        "num_participants",
                        0,
                    )
                    for room in getattr(resp, "rooms", [])
                }

        except Exception:
            logger.exception("LiveKit stale room check failed")
            livekit_rooms_by_name = None

        finally:
            await _close_livekit_client(lkapi)

    stale_call_ids = []

    for call_id, room_name, created_at in candidates:
        if created_at <= hard_age_cutoff:
            stale_call_ids.append(call_id)

        elif livekit_rooms_by_name is not None:
            num_participants = livekit_rooms_by_name.get(room_name)

            if num_participants is None or (
                num_participants == 0
                and created_at <= now - timedelta(
                    minutes=STALE_CALL_MIN_AGE_MINUTES * 2
                )
            ):
                stale_call_ids.append(call_id)

    for call_id in stale_call_ids:
        db = SessionLocal()

        participant_ids = []
        final_status = None
        room_name = None

        try:
            call = (
                db.query(Call)
                .filter(Call.call_id == call_id)
                .with_for_update()
                .first()
            )

            if not call or call.status in TERMINAL_CALL_STATUSES:
                continue

            final_status = (
                "ended"
                if call.started_at is not None
                else "missed"
            )

            current_time = now_ist()

            call.status = final_status
            call.ended_at = call.ended_at or current_time
            room_name = call.room_name

            participants = (
                db.query(CallParticipant)
                .filter(CallParticipant.call_id == call_id)
                .with_for_update()
                .all()
            )

            participant_ids = [
                participant.user_id
                for participant in participants
            ]

            for item in participants:
                if item.status == "joined":
                    item.status = "left"
                    item.left_at = current_time

                elif item.status in ("invited", "accepted"):
                    item.status = "missed"
                    item.left_at = current_time

            db.commit()

        except Exception:
            db.rollback()
            logger.exception(
                "Stale call cleanup failed: call_id=%s",
                call_id,
            )
            continue

        finally:
            db.close()

        cancel_ringing_timeout(call_id)

        if (
            room_name
            and livekit_rooms_by_name is not None
            and room_name in livekit_rooms_by_name
        ):
            await _delete_livekit_room(room_name)

        await _notify_all_participants(
            participant_ids,
            "call:ended",
            {
                "call_id": call_id,
                "status": final_status,
                "source": "stale_cleanup",
            },
        )


async def call_timeout_recovery_loop():
    stale_check_tick = 0

    while True:
        db = SessionLocal()

        try:
            ringing_cutoff = now_ist() - timedelta(
                seconds=RINGING_CALL_TIMEOUT
            )

            stale_ringing_ids = [
                row[0]
                for row in (
                    db.query(Call.call_id)
                    .filter(
                        Call.status == "ringing",
                        Call.created_at <= ringing_cutoff,
                        Call.call_id.in_(
                            db.query(CallParticipant.call_id).filter(
                                CallParticipant.user_id != Call.initiated_by,
                                CallParticipant.status == "invited",
                            )
                        ),
                    )
                    .all()
                )
            ]

        except Exception:
            logger.exception(
                "Call timeout recovery query failed"
            )
            stale_ringing_ids = []

        finally:
            db.close()

        for call_id in stale_ringing_ids:
            try:
                await _mark_call_missed_after_timeout(
                    call_id,
                    timeout_seconds=0,
                )
            except Exception:
                logger.exception(
                    "Ringing call cleanup failed: call_id=%s",
                    call_id,
                )

        stale_check_tick += 5

        if stale_check_tick >= STALE_CALL_CHECK_INTERVAL_SECONDS:
            stale_check_tick = 0

            try:
                await _cleanup_stale_active_calls()

            except Exception:
                logger.exception(
                    "Stale call cleanup loop error"
                )

        await asyncio.sleep(5)


# ============================================================
# START CALL
# ============================================================

@router.post(
    "/start",
    response_model=CallTokenResponse,
    status_code=status.HTTP_201_CREATED,
)
async def start_call(
    payload: CallStartRequest,
    current_user: User = Depends(get_current_user),
    scope: dict = Depends(get_tenant_scope),
    db: Session = Depends(get_db),
):
    _check_livekit_config()

    if not current_user.is_active or is_ex_employee(current_user):
        raise HTTPException(
            status_code=403,
            detail="Your account cannot start calls",
        )

    if current_user.role != RoleEnum.ADMIN:
        caller = _get_active_user_in_scope(
            db,
            int(current_user.user_id),
            scope,
        )

        if not caller:
            raise HTTPException(
                status_code=403,
                detail="You are outside the selected tenant scope",
            )

    chat = (
        db.query(ChatSession)
        .filter(
            ChatSession.chat_id == payload.chat_id,
            ChatSession.company_id == scope.get("company_id"),
            ChatSession.is_deleted.is_(False),
        )
        .first()
    )

    if not chat:
        raise HTTPException(
            status_code=404,
            detail="Chat not found",
        )

    if (
        scope.get("branch_id") is not None
        and chat.branch_id is not None
        and chat.branch_id != scope.get("branch_id")
    ):
        raise HTTPException(
            status_code=403,
            detail="Chat is outside your branch scope",
        )

    _assert_chat_membership(
        db,
        payload.chat_id,
        int(current_user.user_id),
    )

    participant_ids = list(
        dict.fromkeys(payload.participant_ids)
    )

    if int(current_user.user_id) in participant_ids:
        participant_ids.remove(int(current_user.user_id))

    if not participant_ids:
        raise HTTPException(
            status_code=400,
            detail="At least one other participant is required",
        )

    if chat.chat_type == "private" and len(participant_ids) != 1:
        raise HTTPException(
            status_code=400,
            detail="Private chats support only one other participant",
        )

    participant_scope = {
        "company_id": scope["company_id"],
        "branch_id": chat.branch_id,
    }

    for participant_id in participant_ids:
        participant_user = _get_active_user_in_scope(
            db,
            participant_id,
            participant_scope,
        )

        if not participant_user:
            raise HTTPException(
                status_code=403,
                detail=(
                    f"Participant {participant_id} is inactive "
                    "or outside tenant scope"
                ),
            )

        _assert_chat_membership(
            db,
            payload.chat_id,
            participant_id,
        )

    room_name = f"staffly-call-{uuid.uuid4().hex}"

    call = Call(
        chat_id=payload.chat_id,
        company_id=scope["company_id"],
        branch_id=chat.branch_id,
        initiated_by=current_user.user_id,
        call_type=payload.call_type,
        room_name=room_name,
        status="ringing",
    )

    lkapi = None
    room_created = False

    try:
        db.add(call)
        db.flush()

        call_id = call.call_id

        db.add(
            CallParticipant(
                call_id=call_id,
                user_id=current_user.user_id,
                status="invited",
            )
        )

        for participant_id in participant_ids:
            db.add(
                CallParticipant(
                    call_id=call_id,
                    user_id=participant_id,
                    status="invited",
                )
            )

        lkapi = api.LiveKitAPI(
            settings.LIVEKIT_URL,
            settings.LIVEKIT_API_KEY,
            settings.LIVEKIT_API_SECRET,
        )

        await lkapi.room.create_room(
            api.CreateRoomRequest(
                name=room_name,
                empty_timeout=LIVEKIT_ROOM_EMPTY_TIMEOUT_SECONDS,
                departure_timeout=LIVEKIT_ROOM_DEPARTURE_TIMEOUT_SECONDS,
            )
        )

        room_created = True

        token = _create_livekit_token(
            room_name,
            current_user,
        )

        db.commit()

    except Exception as exc:
        db.rollback()

        if room_created:
            enqueue_room_cleanup(room_name)

        logger.exception("Call start failed")

        if isinstance(exc, HTTPException):
            raise

        raise HTTPException(
            status_code=502,
            detail="Unable to start the calling service",
        )

    finally:
        await _close_livekit_client(lkapi)

    for participant_id in participant_ids:
        try:
            await emit_incoming_call(
                participant_id,
                {
                    "call_id": call_id,
                    "chat_id": payload.chat_id,
                    "initiated_by": current_user.user_id,
                    "caller_name": current_user.name,
                    "caller_profile_photo": _normalize_profile_photo(
                        getattr(current_user, "profile_photo", None)
                    ),
                    "call_type": payload.call_type,
                    "room_name": room_name,
                    "status": "ringing",
                    "timestamp": to_ist_iso(now_ist()),
                },
            )

        except Exception:
            logger.exception(
                "Incoming call notification failed: user_id=%s",
                participant_id,
            )

    _schedule_ringing_timeout(
        call_id,
        RINGING_TIMEOUT_SECONDS,
    )

    return CallTokenResponse(
        call_id=call_id,
        room_name=room_name,
        livekit_url=settings.LIVEKIT_URL,
        token=token,
        connected_at=call.started_at,
    )


# ============================================================
# ACCEPT CALL
# ============================================================

@router.put("/{call_id}/accept")
async def accept_call(
    call_id: int,
    current_user: User = Depends(get_current_user),
    scope: dict = Depends(get_tenant_scope),
    db: Session = Depends(get_db),
):
    call, participant = _get_call_for_user(
        db,
        call_id,
        current_user,
        scope,
    )

    if call.status not in ACTIVE_CALL_STATUSES:
        raise HTTPException(
            status_code=400,
            detail="Call is no longer available",
        )

    if participant.status != "invited":
        raise HTTPException(
            status_code=400,
            detail="Call invitation is not pending",
        )

    _assert_chat_membership(
        db,
        call.chat_id,
        int(current_user.user_id),
    )

    participant.status = "accepted"

    has_other_invited = _has_pending_invited_invitees(
        db,
        call,
    )

    db.commit()

    if not has_other_invited:
        cancel_ringing_timeout(call.call_id)

    await _safe_emit(
        call.initiated_by,
        "call:accepted",
        {
            "call_id": call.call_id,
            "accepted_by": current_user.user_id,
            "status": "accepted",
            "connected_at": to_ist_iso(call.started_at),
            "timestamp": to_ist_iso(now_ist()),
        },
    )

    return {
        "message": "Call accepted successfully",
        "call_id": call.call_id,
    }


# ============================================================
# REJECT CALL
# ============================================================

@router.put("/{call_id}/reject")
async def reject_call(
    call_id: int,
    current_user: User = Depends(get_current_user),
    scope: dict = Depends(get_tenant_scope),
    db: Session = Depends(get_db),
):
    call, participant = _get_call_for_user(
        db,
        call_id,
        current_user,
        scope,
    )

    if call.status not in ACTIVE_CALL_STATUSES:
        raise HTTPException(
            status_code=400,
            detail="Call is no longer available",
        )

    if participant.status != "invited":
        raise HTTPException(
            status_code=400,
            detail="Call invitation is not pending",
        )

    _assert_chat_membership(
        db,
        call.chat_id,
        int(current_user.user_id),
    )

    participant.status = "rejected"
    participant.left_at = now_ist()

    call_ended = _finalize_if_no_invitees(
        db,
        call,
        final_status="rejected",
    )

    has_other_invited = _has_pending_invited_invitees(
        db,
        call,
    )

    room_name = call.room_name
    call_status = call.status
    participant_ids = _get_call_participant_ids(
        db,
        call_id,
    )

    db.commit()

    if call_ended or not has_other_invited:
        cancel_ringing_timeout(call_id)

    await _notify_all_participants(
        participant_ids,
        "call:rejected",
        {
            "call_id": call_id,
            "rejected_by": current_user.user_id,
            "status": call_status,
            "timestamp": to_ist_iso(now_ist()),
        },
    )

    if call_ended:
        cancel_ringing_timeout(call_id)

        await _delete_livekit_room(room_name)

        await _notify_all_participants(
            participant_ids,
            "call:ended",
            {
                "call_id": call_id,
                "status": "rejected",
                "timestamp": to_ist_iso(now_ist()),
            },
        )

    return {
        "message": "Call rejected successfully",
        "call_id": call_id,
        "call_status": call_status,
    }


# ============================================================
# JOIN / REJOIN CALL
# ============================================================

@router.post(
    "/{call_id}/join",
    response_model=CallTokenResponse,
)
async def join_call(
    call_id: int,
    current_user: User = Depends(get_current_user),
    scope: dict = Depends(get_tenant_scope),
    db: Session = Depends(get_db),
):
    call, participant = _get_call_for_user(
        db,
        call_id,
        current_user,
        scope,
    )

    if call.status not in ACTIVE_CALL_STATUSES:
        raise HTTPException(
            status_code=400,
            detail="Call is not available",
        )

    _assert_chat_membership(
        db,
        call.chat_id,
        int(current_user.user_id),
    )

    is_initiator = (
        int(current_user.user_id) == int(call.initiated_by)
    )

    allowed_statuses = (
        ("invited", "accepted", "joined", "left", "missed")
        if is_initiator
        else ("accepted", "joined", "left", "missed")
    )

    if participant.status not in allowed_statuses:
        raise HTTPException(
            status_code=403,
            detail="Accept the call before joining",
        )

    token = _create_livekit_token(
        call.room_name,
        current_user,
    )

    updated_call = False
    if not is_initiator and call.started_at is None:
        call.started_at = now_ist()
        if call.status == "ringing":
            call.status = "active"
        updated_call = True

    if participant.status in ("left", "missed"):
        participant.status = (
            "invited" if is_initiator else "accepted"
        )
        participant.left_at = None
        updated_call = True

    if updated_call:
        db.commit()
        db.refresh(call)

    return CallTokenResponse(
        call_id=call.call_id,
        room_name=call.room_name,
        livekit_url=settings.LIVEKIT_URL,
        token=token,
        connected_at=call.started_at,
    )


# ============================================================
# LEAVE CALL
# ============================================================

@router.put("/{call_id}/leave")
async def leave_call(
    call_id: int,
    current_user: User = Depends(get_current_user),
    scope: dict = Depends(get_tenant_scope),
    db: Session = Depends(get_db),
):
    call, participant = _get_call_for_user(
        db,
        call_id,
        current_user,
        scope,
    )

    if call.status in TERMINAL_CALL_STATUSES:
        raise HTTPException(
            status_code=400,
            detail="Call has already ended",
        )

    if participant.status == "left":
        return {
            "message": "You have already left this call",
            "call_id": call_id,
            "call_status": call.status,
        }

    if participant.status != "joined":
        raise HTTPException(
            status_code=400,
            detail="You are not currently in this call",
        )

    current_time = now_ist()
    room_name = call.room_name

    participant.status = "left"
    participant.left_at = current_time

    db.flush()

    remaining_joined = (
        db.query(CallParticipant)
        .filter(
            CallParticipant.call_id == call_id,
            CallParticipant.status == "joined",
        )
        .count()
    )

    remaining_invitees = (
        db.query(CallParticipant)
        .filter(
            CallParticipant.call_id == call_id,
            CallParticipant.user_id != call.initiated_by,
            CallParticipant.status.in_(
                ["invited", "accepted"]
            ),
        )
        .count()
    )

    call_ended = (
        remaining_joined == 0
        and remaining_invitees == 0
    )

    if call_ended:
        call.status = "ended"
        call.ended_at = call.ended_at or current_time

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

        for item in pending:
            item.status = "missed"
            item.left_at = current_time

    participant_ids = _get_call_participant_ids(
        db,
        call_id,
    )

    call_status = call.status

    db.commit()

    if call_ended:
        cancel_ringing_timeout(call_id)
        await _delete_livekit_room(room_name)

    else:
        await _remove_livekit_participant(
            room_name,
            int(current_user.user_id),
        )

    await _notify_all_participants(
        participant_ids,
        "call:left",
        {
            "call_id": call_id,
            "left_by": current_user.user_id,
            "status": "left",
            "timestamp": to_ist_iso(now_ist()),
        },
    )

    if call_ended:
        await _notify_all_participants(
            participant_ids,
            "call:ended",
            {
                "call_id": call_id,
                "ended_by": current_user.user_id,
                "status": "ended",
                "timestamp": to_ist_iso(now_ist()),
            },
        )

    return {
        "message": (
            "Call ended successfully"
            if call_ended
            else "You left the call successfully"
        ),
        "call_id": call_id,
        "call_status": call_status,
    }


# ============================================================
# END CALL
# ============================================================

@router.put("/{call_id}/end")
async def end_call(
    call_id: int,
    current_user: User = Depends(get_current_user),
    scope: dict = Depends(get_tenant_scope),
    db: Session = Depends(get_db),
):
    call, participant = _get_call_for_user(
        db,
        call_id,
        current_user,
        scope,
    )

    if call.status in TERMINAL_CALL_STATUSES:
        return {
            "message": "Call has already ended",
            "call_id": call_id,
            "call_status": call.status,
        }

    current_time = now_ist()

    call.status = "ended"
    call.ended_at = current_time

    participants = (
        db.query(CallParticipant)
        .filter(CallParticipant.call_id == call_id)
        .with_for_update()
        .all()
    )

    participant_ids = [
        item.user_id
        for item in participants
    ]

    for item in participants:
        if item.status == "joined":
            item.status = "left"
            item.left_at = current_time

        elif item.status in ("invited", "accepted"):
            item.status = "missed"
            item.left_at = current_time

    room_name = call.room_name

    db.commit()

    cancel_ringing_timeout(call_id)

    await _delete_livekit_room(room_name)

    await _notify_all_participants(
        participant_ids,
        "call:ended",
        {
            "call_id": call_id,
            "ended_by": current_user.user_id,
            "status": "ended",
            "timestamp": to_ist_iso(now_ist()),
        },
    )

    return {
        "message": "Call ended successfully",
        "call_id": call_id,
    }


# ============================================================
# MANUAL MISSED CALL
# ============================================================

@router.put("/{call_id}/missed")
async def mark_missed_call(
    call_id: int,
    current_user: User = Depends(get_current_user),
    scope: dict = Depends(get_tenant_scope),
    db: Session = Depends(get_db),
):
    call, participant = _get_call_for_user(
        db,
        call_id,
        current_user,
        scope,
    )

    if call.status not in ACTIVE_CALL_STATUSES:
        raise HTTPException(
            status_code=400,
            detail="Call is no longer available",
        )

    if participant.status != "invited":
        raise HTTPException(
            status_code=400,
            detail="This call is not a pending invitation",
        )

    _assert_chat_membership(
        db,
        call.chat_id,
        int(current_user.user_id),
    )

    participant.status = "missed"
    participant.left_at = now_ist()

    call_ended = _finalize_if_no_invitees(
        db,
        call,
        final_status="missed",
    )

    has_other_invited = _has_pending_invited_invitees(
        db,
        call,
    )

    room_name = call.room_name
    call_status = call.status

    participant_ids = _get_call_participant_ids(
        db,
        call_id,
    )

    db.commit()

    if call_ended or not has_other_invited:
        cancel_ringing_timeout(call_id)

    await _notify_all_participants(
        participant_ids,
        "call:missed",
        {
            "call_id": call_id,
            "missed_by": current_user.user_id,
            "status": call_status,
            "timestamp": to_ist_iso(now_ist()),
        },
    )

    if call_ended:
        cancel_ringing_timeout(call_id)

        await _delete_livekit_room(room_name)

        await _notify_all_participants(
            participant_ids,
            "call:ended",
            {
                "call_id": call_id,
                "status": "missed",
                "timestamp": to_ist_iso(now_ist()),
            },
        )

    return {
        "message": "Missed call updated successfully",
        "call_id": call_id,
        "status": call_status,
    }


# ============================================================
# CALL HISTORY
# ============================================================

@router.get("/history")
def get_call_history(
    current_user: User = Depends(get_current_user),
    scope: dict = Depends(get_tenant_scope),
    db: Session = Depends(get_db),
):
    if not current_user.is_active or is_ex_employee(current_user):
        raise HTTPException(
            status_code=403,
            detail="Your account cannot access call history",
        )

    query = (
        db.query(Call, CallParticipant)
        .join(
            CallParticipant,
            CallParticipant.call_id == Call.call_id,
        )
        .filter(
            CallParticipant.user_id == current_user.user_id,
            Call.company_id == scope.get("company_id"),
        )
    )

    if scope.get("branch_id") is not None:
        query = query.filter(
            Call.branch_id == scope.get("branch_id")
        )

    records = (
        query
        .order_by(Call.created_at.desc())
        .limit(100)
        .all()
    )

    return [
        {
            "call_id": call.call_id,
            "chat_id": call.chat_id,
            "initiated_by": call.initiated_by,
            "call_type": call.call_type,
            "call_status": call.status,
            "participant_status": participant.status,
            "room_name": call.room_name,
            "started_at": to_ist_iso(call.started_at),
            "connected_at": to_ist_iso(call.started_at),
            "ended_at": to_ist_iso(call.ended_at),
            "duration_seconds": (
                max(
                    0,
                    int(
                        (
                            call.ended_at - call.started_at
                        ).total_seconds()
                    ),
                )
                if call.started_at and call.ended_at
                else None
            ),
            "created_at": to_ist_iso(call.created_at),
        }
        for call, participant in records
    ]
