
import json
import uuid
import asyncio
import logging
from datetime import timedelta
from typing import Optional

from fastapi import APIRouter, Body, Depends, HTTPException, Query, status
from sqlalchemy import func, or_
from sqlalchemy.orm import Session
from livekit import api

from app.dependencies import get_current_user, get_tenant_scope
from app.db.database import get_db, SessionLocal
from app.db.models.user import User
from app.db.models.chat import ChatSession, ChatMember
from app.db.models.call import Call, CallParticipant
from app.schemas.call_schema import (
    ActiveCallInfoOut,
    ActiveCallResponse,
    CallHistoryDeleteRequest,
    CallStartRequest,
    CallTokenResponse,
    MuteAllResponse,
    ParticipantMuteResponse,
    ScreenShareResponse,
)
from app.core.config import settings
from app.enums import RoleEnum
from app.utils.employee_status import is_ex_employee
from app.utils.tenant_scope import user_in_tenant_scope_clauses
from app.utils.timezone import now_ist, to_ist_iso
from app.realtime.socketio_app import emit_call_event, emit_incoming_call
from app.services.call_chat_log import emit_call_chat_event, persist_call_chat_event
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
_mute_locks: dict[tuple[int, int], asyncio.Lock] = {}


def _get_mute_lock(call_id: int, user_id: int) -> asyncio.Lock:
    key = (int(call_id), int(user_id))
    lock = _mute_locks.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _mute_locks[key] = lock
    return lock


def _find_microphone_tracks(participant_info) -> list:
    tracks = getattr(participant_info, "tracks", None) or []
    return [
        t
        for t in tracks
        if getattr(t, "source", None) == api.TrackSource.MICROPHONE and getattr(t, "sid", None)
    ]


def _is_livekit_not_found(exc: Exception) -> bool:
    status_code = getattr(exc, "status", None)
    code = str(getattr(exc, "code", "") or "").lower()
    msg = str(exc).lower()
    return status_code == 404 or "not_found" in code or "not found" in msg or "does not exist" in msg


def _is_livekit_rate_limited(exc: Exception) -> bool:
    status_code = getattr(exc, "status", None)
    return status_code == 429 or "429" in str(exc) or "rate limit" in str(exc).lower()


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
        call.presenter_user_id = None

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
                    call.presenter_user_id = None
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

            chat_event = persist_call_chat_event(db, call) if call_ended else None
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
            await emit_call_chat_event(chat_event)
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
            call.presenter_user_id = None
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
                if item.status in ("joined", "accepted") or (
                    call.started_at is not None and item.user_id == call.initiated_by
                ):
                    item.status = "left"
                    item.left_at = current_time

                elif item.status == "invited":
                    item.status = "missed"
                    item.left_at = current_time

            chat_event = persist_call_chat_event(db, call)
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

        await emit_call_chat_event(chat_event)
        await _notify_all_participants(
            participant_ids,
            "call:ended",
            {
                "call_id": call_id,
                "status": final_status,
                "source": "stale_cleanup",
                "timestamp": to_ist_iso(now_ist()),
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

    # Reconcile any lingering active/ringing participation for caller so back-to-back calls never stall.
    cleanup_notifications: list[tuple[list[int], str, dict]] = []
    cleanup_chat_events: list[tuple[str, str, dict]] = []
    cleanup_rooms: list[str] = []

    prior_rows = (
        db.query(Call, CallParticipant)
        .join(CallParticipant, CallParticipant.call_id == Call.call_id)
        .filter(
            Call.company_id == scope.get("company_id"),
            Call.status.in_(ACTIVE_CALL_STATUSES),
            CallParticipant.user_id == current_user.user_id,
            CallParticipant.status.in_(["invited", "accepted", "joined"]),
        )
        .with_for_update()
        .all()
    )
    for prev_call, prev_part in prior_rows:
        if prev_call.status == "active" and prev_part.status == "joined":
            raise HTTPException(
                status_code=409,
                detail="You are already in an active call. Leave or end it before starting a new call.",
            )

    recon_now = now_ist()
    for prev_call, prev_part in prior_rows:
        if prev_part.status == "joined":
            prev_part.status = "left"
            prev_part.left_at = recon_now
            if prev_call.presenter_user_id == current_user.user_id:
                prev_call.presenter_user_id = None
        elif int(prev_call.initiated_by) == int(current_user.user_id):
            prev_part.status = "left" if prev_call.started_at else "missed"
            prev_part.left_at = recon_now
            if prev_call.status == "ringing":
                pending_others = (
                    db.query(CallParticipant)
                    .filter(
                        CallParticipant.call_id == prev_call.call_id,
                        CallParticipant.status.in_(["invited", "accepted"]),
                    )
                    .with_for_update()
                    .all()
                )
                for p in pending_others:
                    p.status = "missed"
                    p.left_at = recon_now

        prev_ended = _finalize_if_no_invitees(
            db,
            prev_call,
            final_status="ended" if prev_call.started_at else "missed",
        )
        if prev_ended:
            prev_call.presenter_user_id = None
            cancel_ringing_timeout(prev_call.call_id)
            cleanup_rooms.append(prev_call.room_name)
            evt = persist_call_chat_event(db, prev_call)
            if evt:
                cleanup_chat_events.append(evt)
            cleanup_notifications.append(
                (
                    _get_call_participant_ids(db, prev_call.call_id),
                    "call:ended",
                    {
                        "call_id": prev_call.call_id,
                        "status": prev_call.status,
                        "timestamp": to_ist_iso(recon_now),
                    },
                )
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

    async def _send_ring(pid: int):
        try:
            await emit_incoming_call(
                pid,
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
                pid,
            )

    for prev_room in cleanup_rooms:
        await _delete_livekit_room(prev_room)
    for prev_pids, prev_evt_name, prev_payload in cleanup_notifications:
        await _notify_all_participants(prev_pids, prev_evt_name, prev_payload)
    for prev_chat_evt in cleanup_chat_events:
        await emit_call_chat_event(prev_chat_evt)

    await asyncio.gather(*(_send_ring(pid) for pid in participant_ids))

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

    chat_event = persist_call_chat_event(db, call) if call_ended else None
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
        await emit_call_chat_event(chat_event)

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

    current_time = now_ist()
    if not is_initiator and call.started_at is None:
        call.started_at = current_time
        if call.status == "ringing":
            call.status = "active"

    if participant.status != "joined":
        participant.status = "joined"
    if participant.joined_at is None:
        participant.joined_at = current_time
    participant.left_at = None
    participant.intentional_leave = False

    has_other_invited = _has_pending_invited_invitees(db, call)
    db.commit()
    db.refresh(call)

    if not is_initiator and not has_other_invited:
        cancel_ringing_timeout(call.call_id)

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
    participant.intentional_leave = True

    presenter_cleared = False
    cleared_lock_generation = int(getattr(call, "screen_share_generation", 0) or 0)
    if call.presenter_user_id is not None and int(call.presenter_user_id) == int(current_user.user_id):
        call.presenter_user_id = None
        presenter_cleared = True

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

        for item in pending:
            if item.status == "accepted" or (
                call.started_at is not None and item.user_id == call.initiated_by
            ):
                item.status = "left"
            else:
                item.status = "missed"
            item.left_at = current_time

    participant_ids = _get_call_participant_ids(
        db,
        call_id,
    )

    call_status = call.status
    chat_event = persist_call_chat_event(db, call) if call_ended else None

    db.commit()

    if presenter_cleared:
        await _notify_all_participants(
            participant_ids,
            "call:screen_share_stopped",
            {
                "call_id": call_id,
                "presenter_user_id": None,
                "lock_generation": cleared_lock_generation,
                "stopped_by": current_user.user_id,
                "timestamp": to_ist_iso(current_time),
            },
        )

    if call_ended:
        cancel_ringing_timeout(call_id)
        await _delete_livekit_room(room_name)
        await emit_call_chat_event(chat_event)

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

    if int(call.initiated_by) != int(current_user.user_id):
        raise HTTPException(
            status_code=403,
            detail="Only the call creator can end the call for everyone. Use /leave to exit.",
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
    call.presenter_user_id = None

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
        if item.status in ("joined", "accepted") or (
            call.started_at is not None and item.user_id == call.initiated_by
        ):
            item.status = "left"
            item.left_at = current_time

        elif item.status == "invited":
            item.status = "missed"
            item.left_at = current_time

    room_name = call.room_name
    chat_event = persist_call_chat_event(db, call)

    db.commit()

    cancel_ringing_timeout(call_id)

    await _delete_livekit_room(room_name)
    await emit_call_chat_event(chat_event)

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

    chat_event = persist_call_chat_event(db, call) if call_ended else None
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
        await emit_call_chat_event(chat_event)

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
# SCREEN SHARING (SINGLE PRESENTER LOCK)
# ============================================================

@router.post("/{call_id}/screen-share/start", response_model=ScreenShareResponse)
async def start_screen_share(
    call_id: int,
    current_user: User = Depends(get_current_user),
    scope: dict = Depends(get_tenant_scope),
    db: Session = Depends(get_db),
):
    call, participant = _get_call_for_user(db, call_id, current_user, scope)
    if call.status not in ACTIVE_CALL_STATUSES:
        raise HTTPException(status_code=400, detail="Call has already ended")
    is_initiator = int(call.initiated_by) == int(current_user.user_id)
    allowed_statuses = ("invited", "accepted", "joined") if is_initiator else ("accepted", "joined")
    if participant.status not in allowed_statuses:
        raise HTTPException(status_code=403, detail="Join or accept the call before sharing your screen")

    # Atomic lock acquisition from presenter_user_id IS NULL so concurrent requests serialize cleanly.
    updated_rows = (
        db.query(Call)
        .filter(
            Call.call_id == call_id,
            Call.status.in_(ACTIVE_CALL_STATUSES),
            Call.presenter_user_id.is_(None),
        )
        .update(
            {
                "presenter_user_id": int(current_user.user_id),
                "screen_share_generation": func.coalesce(Call.screen_share_generation, 0) + 1,
            },
            synchronize_session=False,
        )
    )
    if updated_rows == 0:
        db.expire_all()
        fresh_call = db.query(Call).filter(Call.call_id == call_id).first()
        if (
            fresh_call
            and fresh_call.status in ACTIVE_CALL_STATUSES
            and fresh_call.presenter_user_id is not None
            and int(fresh_call.presenter_user_id) == int(current_user.user_id)
        ):
            current_gen = int(getattr(fresh_call, "screen_share_generation", 0) or 0)
            return ScreenShareResponse(
                call_id=call_id,
                presenter_user_id=current_user.user_id,
                lock_generation=current_gen,
                is_sharing=True,
                message="Screen sharing already active",
            )
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail="Another participant is already sharing their screen",
        )

    db.commit()
    db.expire_all()
    fresh_call = db.query(Call).filter(Call.call_id == call_id).first()
    lock_gen = int(getattr(fresh_call, "screen_share_generation", 0) or 0) if fresh_call else 1
    participant_ids = _get_call_participant_ids(db, call_id)

    await _notify_all_participants(
        participant_ids,
        "call:screen_share_started",
        {
            "call_id": call_id,
            "presenter_user_id": current_user.user_id,
            "presenter_name": current_user.name,
            "lock_generation": lock_gen,
            "timestamp": to_ist_iso(now_ist()),
        },
    )

    return ScreenShareResponse(
        call_id=call_id,
        presenter_user_id=current_user.user_id,
        lock_generation=lock_gen,
        is_sharing=True,
        message="Screen sharing started",
    )


@router.post("/{call_id}/screen-share/stop", response_model=ScreenShareResponse)
async def stop_screen_share(
    call_id: int,
    lock_generation: Optional[int] = Query(None, ge=0, description="Optional screen-share generation to guard against stale stop events"),
    current_user: User = Depends(get_current_user),
    scope: dict = Depends(get_tenant_scope),
    db: Session = Depends(get_db),
):
    call, _ = _get_call_for_user(db, call_id, current_user, scope)
    current_gen = int(getattr(call, "screen_share_generation", 0) or 0)

    if lock_generation is not None and current_gen != lock_generation:
        return ScreenShareResponse(
            call_id=call_id,
            presenter_user_id=call.presenter_user_id,
            lock_generation=current_gen,
            is_sharing=call.presenter_user_id is not None,
            message="Stale screen share stop ignored",
        )

    if call.presenter_user_id is None:
        return ScreenShareResponse(
            call_id=call_id,
            presenter_user_id=None,
            lock_generation=current_gen,
            is_sharing=False,
            message="No active screen share",
        )

    if (
        int(call.presenter_user_id) != int(current_user.user_id)
        and int(call.initiated_by) != int(current_user.user_id)
    ):
        raise HTTPException(
            status_code=403,
            detail="Only the active presenter or call creator can stop screen sharing",
        )

    call.presenter_user_id = None
    participant_ids = _get_call_participant_ids(db, call_id)
    db.commit()

    await _notify_all_participants(
        participant_ids,
        "call:screen_share_stopped",
        {
            "call_id": call_id,
            "presenter_user_id": None,
            "lock_generation": current_gen,
            "stopped_by": current_user.user_id,
            "timestamp": to_ist_iso(now_ist()),
        },
    )

    return ScreenShareResponse(
        call_id=call_id,
        presenter_user_id=None,
        lock_generation=current_gen,
        is_sharing=False,
        message="Screen sharing stopped",
    )


# ============================================================
# HOST PARTICIPANT MICROPHONE MODERATION (MUTE ONLY)
# ============================================================

async def _emit_participant_muted(call_id: int, target_user_id: int, host_user_id: int) -> None:
    await _safe_emit(
        int(target_user_id),
        "call:participant_muted",
        {
            "event_id": str(uuid.uuid4()),
            "call_id": int(call_id),
            "target_user_id": int(target_user_id),
            "muted_by_user_id": int(host_user_id),
            "track_source": "microphone",
            "reason": "host_mute",
            "timestamp_ist": to_ist_iso(now_ist()),
        },
    )


@router.post("/{call_id}/participants/{user_id}/mute", response_model=ParticipantMuteResponse)
async def mute_call_participant(
    call_id: int,
    user_id: int,
    current_user: User = Depends(get_current_user),
    scope: dict = Depends(get_tenant_scope),
    db: Session = Depends(get_db),
):
    """Allow the call creator/host to mute another participant's microphone track server-side."""
    _check_livekit_config()
    call, _ = _get_call_for_user(db, call_id, current_user, scope)

    if int(call.initiated_by) != int(current_user.user_id):
        raise HTTPException(
            status_code=403,
            detail="Only the call creator can mute participants",
        )

    if call.status not in ACTIVE_CALL_STATUSES:
        raise HTTPException(
            status_code=409,
            detail="Call is no longer active",
        )

    if int(user_id) == int(current_user.user_id):
        raise HTTPException(
            status_code=400,
            detail="Host cannot mute themselves via this endpoint",
        )

    target_participant = (
        db.query(CallParticipant)
        .filter(
            CallParticipant.call_id == call_id,
            CallParticipant.user_id == int(user_id),
        )
        .first()
    )
    if not target_participant:
        raise HTTPException(
            status_code=404,
            detail="Target user is not a participant in this call",
        )

    if target_participant.status != "joined":
        raise HTTPException(
            status_code=409,
            detail="Target participant is not currently connected in this call",
        )

    room_name = call.room_name
    mute_lock = _get_mute_lock(call_id, int(user_id))
    async with mute_lock:
        lkapi = None
        try:
            lkapi = api.LiveKitAPI(
                settings.LIVEKIT_URL,
                settings.LIVEKIT_API_KEY,
                settings.LIVEKIT_API_SECRET,
            )
            try:
                p_info = await lkapi.room.get_participant(
                    api.RoomParticipantIdentity(
                        room=room_name,
                        identity=str(int(user_id)),
                    )
                )
            except Exception as exc:
                if _is_livekit_not_found(exc):
                    raise HTTPException(
                        status_code=409,
                        detail="Target participant is not connected to the LiveKit room",
                    ) from exc
                if _is_livekit_rate_limited(exc):
                    raise HTTPException(
                        status_code=429,
                        detail="Calling moderation service is rate limited; try again shortly",
                    ) from exc
                logger.exception("LiveKit get_participant failed: call_id=%s user_id=%s", call_id, user_id)
                raise HTTPException(
                    status_code=502,
                    detail="Unable to query participant tracks from LiveKit",
                ) from exc

            mic_tracks = _find_microphone_tracks(p_info)
            if not mic_tracks:
                raise HTTPException(
                    status_code=409,
                    detail="Target participant does not have an active published microphone track",
                )

            unmuted_tracks = [t for t in mic_tracks if not bool(getattr(t, "muted", False))]
            if not unmuted_tracks:
                return ParticipantMuteResponse(
                    call_id=call_id,
                    target_user_id=int(user_id),
                    muted=True,
                    already_muted=True,
                    track_source="microphone",
                )

            for track in unmuted_tracks:
                try:
                    await lkapi.room.mute_published_track(
                        api.MuteRoomTrackRequest(
                            room=room_name,
                            identity=str(int(user_id)),
                            track_sid=track.sid,
                            muted=True,
                        )
                    )
                except Exception as exc:
                    if _is_livekit_rate_limited(exc):
                        raise HTTPException(
                            status_code=429,
                            detail="Calling moderation service is rate limited; try again shortly",
                        ) from exc
                    if _is_livekit_not_found(exc):
                        raise HTTPException(
                            status_code=409,
                            detail="Target microphone track is no longer available",
                        ) from exc
                    logger.exception("LiveKit mute_published_track failed: call_id=%s user_id=%s", call_id, user_id)
                    raise HTTPException(
                        status_code=502,
                        detail="Failed to mute participant microphone in LiveKit",
                    ) from exc
        finally:
            await _close_livekit_client(lkapi)

    await _emit_participant_muted(call_id, int(user_id), int(current_user.user_id))

    return ParticipantMuteResponse(
        call_id=call_id,
        target_user_id=int(user_id),
        muted=True,
        already_muted=False,
        track_source="microphone",
    )


@router.post("/{call_id}/mute-all", response_model=MuteAllResponse)
async def mute_all_call_participants(
    call_id: int,
    current_user: User = Depends(get_current_user),
    scope: dict = Depends(get_tenant_scope),
    db: Session = Depends(get_db),
):
    """Allow the group call creator/host to mute all connected non-host participants' microphone tracks."""
    _check_livekit_config()
    call, _ = _get_call_for_user(db, call_id, current_user, scope)

    if int(call.initiated_by) != int(current_user.user_id):
        raise HTTPException(
            status_code=403,
            detail="Only the call creator can mute all participants",
        )

    if call.status not in ACTIVE_CALL_STATUSES:
        raise HTTPException(
            status_code=409,
            detail="Call is no longer active",
        )

    chat = db.query(ChatSession).filter(ChatSession.chat_id == call.chat_id).first()
    if not chat or chat.chat_type != "group":
        raise HTTPException(
            status_code=400,
            detail="Mute all is only available for group calls",
        )

    non_host_participants = (
        db.query(CallParticipant)
        .filter(
            CallParticipant.call_id == call_id,
            CallParticipant.user_id != current_user.user_id,
        )
        .all()
    )

    muted_user_ids: list[int] = []
    skipped_user_ids: list[int] = []
    failed_user_ids: list[int] = []

    room_name = call.room_name
    lkapi = None
    try:
        lkapi = api.LiveKitAPI(
            settings.LIVEKIT_URL,
            settings.LIVEKIT_API_KEY,
            settings.LIVEKIT_API_SECRET,
        )
        try:
            room_resp = await lkapi.room.list_participants(
                api.ListParticipantsRequest(room=room_name)
            )
        except Exception as exc:
            if _is_livekit_rate_limited(exc):
                raise HTTPException(
                    status_code=429,
                    detail="Calling moderation service is rate limited; try again shortly",
                ) from exc
            logger.exception("LiveKit list_participants failed during mute-all: call_id=%s", call_id)
            raise HTTPException(
                status_code=502,
                detail="Unable to list connected participants from LiveKit",
            ) from exc

        connected_by_uid: dict[int, object] = {}
        for p in getattr(room_resp, "participants", None) or []:
            ident = str(getattr(p, "identity", "") or "").strip()
            if ident.isdigit():
                connected_by_uid[int(ident)] = p

        for part in non_host_participants:
            uid = int(part.user_id)
            if part.status != "joined" or uid not in connected_by_uid:
                skipped_user_ids.append(uid)
                continue

            mic_tracks = _find_microphone_tracks(connected_by_uid[uid])
            unmuted_tracks = [t for t in mic_tracks if not bool(getattr(t, "muted", False))]
            if not mic_tracks or not unmuted_tracks:
                skipped_user_ids.append(uid)
                continue

            mute_ok = True
            for track in unmuted_tracks:
                try:
                    await lkapi.room.mute_published_track(
                        api.MuteRoomTrackRequest(
                            room=room_name,
                            identity=str(uid),
                            track_sid=track.sid,
                            muted=True,
                        )
                    )
                except Exception:
                    mute_ok = False
                    logger.exception("Mute-all track mute failed: call_id=%s user_id=%s", call_id, uid)
                    break

            if mute_ok:
                muted_user_ids.append(uid)
            else:
                failed_user_ids.append(uid)
    finally:
        await _close_livekit_client(lkapi)

    if muted_user_ids:
        await asyncio.gather(
            *(
                _emit_participant_muted(call_id, uid, int(current_user.user_id))
                for uid in muted_user_ids
            ),
            return_exceptions=True,
        )

    return MuteAllResponse(
        call_id=call_id,
        muted_user_ids=sorted(muted_user_ids),
        skipped_user_ids=sorted(skipped_user_ids),
        failed_user_ids=sorted(failed_user_ids),
    )


# ============================================================
# ACTIVE CALL RECOVERY
# ============================================================

@router.get("/active", response_model=ActiveCallResponse)
def get_active_call_for_recovery(
    current_user: User = Depends(get_current_user),
    scope: dict = Depends(get_tenant_scope),
    db: Session = Depends(get_db),
):
    """Return the authenticated user's latest active/ringing call eligibility for browser refresh recovery."""
    if not current_user.is_active or is_ex_employee(current_user):
        raise HTTPException(
            status_code=403,
            detail="Your account cannot access active calls",
        )

    query = (
        db.query(Call, CallParticipant)
        .join(CallParticipant, CallParticipant.call_id == Call.call_id)
        .filter(
            CallParticipant.user_id == current_user.user_id,
            CallParticipant.deleted_at.is_(None),
            CallParticipant.status != "rejected",
            Call.company_id == scope.get("company_id"),
            Call.status.in_(ACTIVE_CALL_STATUSES),
        )
    )
    if scope.get("branch_id") is not None:
        query = query.filter(
            or_(
                Call.branch_id == scope.get("branch_id"),
                Call.branch_id.is_(None),
            )
        )

    row = query.order_by(Call.created_at.desc()).first()
    if not row:
        return ActiveCallResponse(has_active_call=False, call=None)

    call, participant = row
    initiator = db.query(User).filter(User.user_id == call.initiated_by).first()
    chat = db.query(ChatSession).filter(ChatSession.chat_id == call.chat_id).first()
    is_initiator = int(call.initiated_by) == int(current_user.user_id)
    has_connected_or_accepted = is_initiator or participant.status in ("accepted", "joined", "left")
    can_rejoin = is_initiator or participant.status in ("accepted", "joined", "left", "missed")
    is_intentional_leave = bool(getattr(participant, "intentional_leave", False))

    return ActiveCallResponse(
        has_active_call=True,
        call=ActiveCallInfoOut(
            call_id=call.call_id,
            chat_id=call.chat_id,
            chat_type=chat.chat_type if chat else None,
            group_name=chat.name if (chat and chat.chat_type == "group") else None,
            call_type=call.call_type,
            call_status=call.status,
            room_name=call.room_name,
            initiated_by=call.initiated_by,
            initiator_name=initiator.name if initiator else str(call.initiated_by),
            is_creator=is_initiator,
            participant_status=participant.status,
            can_rejoin=can_rejoin,
            can_auto_rejoin=bool(has_connected_or_accepted and not is_intentional_leave),
            is_intentional_leave=is_intentional_leave,
            presenter_user_id=call.presenter_user_id,
            lock_generation=int(getattr(call, "screen_share_generation", 0) or 0),
            started_at=call.started_at,
            connected_at=call.started_at,
            created_at=call.created_at,
        ),
    )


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
            CallParticipant.deleted_at.is_(None),
            Call.company_id == scope.get("company_id"),
        )
    )

    if scope.get("branch_id") is not None:
        query = query.filter(
            or_(
                Call.branch_id == scope.get("branch_id"),
                Call.branch_id.is_(None),
            )
        )

    records = (
        query
        .order_by(Call.created_at.desc())
        .limit(100)
        .all()
    )

    if not records:
        return []

    call_ids = [c.call_id for c, _ in records]
    chat_ids = list({c.chat_id for c, _ in records})

    all_participants = (
        db.query(CallParticipant)
        .filter(CallParticipant.call_id.in_(call_ids))
        .all()
    )
    user_ids = {p.user_id for p in all_participants} | {c.initiated_by for c, _ in records}
    users_by_id = {
        u.user_id: u
        for u in db.query(User).filter(User.user_id.in_(user_ids)).all()
    }
    chats_by_id = {
        cs.chat_id: cs
        for cs in db.query(ChatSession).filter(ChatSession.chat_id.in_(chat_ids)).all()
    }
    participants_by_call: dict[int, list[dict]] = {}
    for p in all_participants:
        usr = users_by_id.get(p.user_id)
        participants_by_call.setdefault(p.call_id, []).append(
            {
                "user_id": p.user_id,
                "name": usr.name if usr else str(p.user_id),
                "profile_photo": _normalize_profile_photo(getattr(usr, "profile_photo", None)) if usr else None,
                "status": p.status,
            }
        )

    result = []
    for call, participant in records:
        initiator = users_by_id.get(call.initiated_by)
        chat = chats_by_id.get(call.chat_id)
        group_name = chat.name if (chat and chat.chat_type == "group") else None
        result.append(
            {
                "call_id": call.call_id,
                "chat_id": call.chat_id,
                "chat_type": chat.chat_type if chat else None,
                "group_name": group_name,
                "initiated_by": call.initiated_by,
                "initiator_name": initiator.name if initiator else str(call.initiated_by),
                "initiator_profile_photo": _normalize_profile_photo(getattr(initiator, "profile_photo", None)) if initiator else None,
                "call_type": call.call_type,
                "call_status": call.status,
                "participant_status": participant.status,
                "participants": participants_by_call.get(call.call_id, []),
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
        )
    return result


@router.delete("/history/{call_id}")
def delete_call_history_item(
    call_id: int,
    current_user: User = Depends(get_current_user),
    scope: dict = Depends(get_tenant_scope),
    db: Session = Depends(get_db),
):
    """Hide a single terminal call record from the current user's call history."""
    row = (
        db.query(CallParticipant, Call)
        .join(Call, Call.call_id == CallParticipant.call_id)
        .filter(
            CallParticipant.call_id == call_id,
            CallParticipant.user_id == current_user.user_id,
            CallParticipant.deleted_at.is_(None),
            Call.company_id == scope.get("company_id"),
        )
        .first()
    )
    if not row:
        raise HTTPException(status_code=404, detail="Call history entry not found")
    participant, call = row
    if scope.get("branch_id") is not None and call.branch_id is not None and call.branch_id != scope.get("branch_id"):
        raise HTTPException(status_code=403, detail="Call is outside your branch scope")
    if call.status in ACTIVE_CALL_STATUSES:
        raise HTTPException(status_code=400, detail="Cannot delete an active call from history")

    participant.deleted_at = now_ist()
    db.commit()
    return {"message": "Call history item deleted", "call_id": call_id}


@router.delete("/history")
def delete_call_history_bulk(
    payload: Optional[CallHistoryDeleteRequest] = Body(None),
    current_user: User = Depends(get_current_user),
    scope: dict = Depends(get_tenant_scope),
    db: Session = Depends(get_db),
):
    """Hide selected (or all terminal) call history records for the current user."""
    query = (
        db.query(CallParticipant)
        .join(Call, Call.call_id == CallParticipant.call_id)
        .filter(
            CallParticipant.user_id == current_user.user_id,
            CallParticipant.deleted_at.is_(None),
            Call.company_id == scope.get("company_id"),
            Call.status.in_(TERMINAL_CALL_STATUSES),
        )
    )
    if scope.get("branch_id") is not None:
        query = query.filter(
            or_(
                Call.branch_id == scope.get("branch_id"),
                Call.branch_id.is_(None),
            )
        )
    if payload and payload.call_ids:
        query = query.filter(CallParticipant.call_id.in_(payload.call_ids))

    rows = query.all()
    deleted_time = now_ist()
    for p in rows:
        p.deleted_at = deleted_time
    db.commit()
    return {"message": "Call history deleted", "deleted_count": len(rows)}
