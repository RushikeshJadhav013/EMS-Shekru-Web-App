
"""
Socket.IO server for realtime chat and audio/video calling.
JWT in handshake auth matches REST: Authorization: Bearer <token> semantics.

Uses AsyncServer with async_mode='asgi'.
"""

import asyncio
import socketio
from jose import jwt, JWTError
from sqlalchemy import func

from app.core.config import settings
from app.db.database import SessionLocal
from app.db.models.user import User
from app.db.models.chat import ChatSession, ChatMember
from app.utils.employee_status import is_ex_employee
from app.utils.timezone import now_ist, to_ist_iso


def _chat_room(chat_type: str, chat_id: str) -> str:
    return f"{chat_type}:{chat_id}"


def _user_room(user_id: int) -> str:
    return f"user:{user_id}"


def _company_room(company_id: int) -> str:
    return f"company:{int(company_id)}"


_user_sids: dict[int, set[str]] = {}
_company_online_users: dict[int, set[int]] = {}


# FastAPI's CORSMiddleware in app/main.py already sets CORS headers for /socket.io.
# Passing cors_allowed_origins=[] disables python-socketio's duplicate CORS headers.

# ---------------- AUTHENTICATION ----------------

def _parse_socket_token(token: str):
    if not isinstance(token, str) or not token.strip():
        raise JWTError("Invalid token")

    if token.startswith("Bearer "):
        token = token.split(" ", 1)[1]

    payload = jwt.decode(
        token,
        settings.JWT_SECRET,
        algorithms=[settings.JWT_ALGORITHM],
    )

    email = payload.get("sub")

    if not email:
        raise JWTError("Missing sub in token")

    normalized_email = str(email).strip().lower()

    with SessionLocal() as db:
        user = db.query(User).filter(func.lower(User.email) == normalized_email).first()

        if (
            not user
            or not user.is_active
            or is_ex_employee(user)
        ):
            raise JWTError("User not found, inactive or resigned")

        user_data = {
            "user_id": user.user_id,
            "email": user.email,
            "company_id": user.company_id,
        }

    return user_data



def _is_chat_member(user_id: int, chat_type: str, chat_id: str) -> bool:
    with SessionLocal() as db:
        chat = (
            db.query(ChatSession)
            .filter(
                ChatSession.chat_id == chat_id,
                ChatSession.chat_type == chat_type,
                ChatSession.is_deleted.is_(False),
            )
            .first()
        )

        if not chat:
            return False

        user = (
            db.query(User)
            .filter(
                User.user_id == user_id,
                User.is_active.is_(True),
            )
            .first()
        )

        if not user or is_ex_employee(user):
            return False

        membership = (
            db.query(ChatMember)
            .filter(
                ChatMember.chat_id == chat_id,
                ChatMember.user_id == user_id,
            )
            .first()
        )

        return membership is not None

# ---------------- SOCKET.IO SERVER ----------------

_client_manager = (
    socketio.AsyncRedisManager(settings.REDIS_URL)
    if getattr(settings, "REDIS_URL", "")
    else None
)

sio = socketio.AsyncServer(
    async_mode="asgi",
    client_manager=_client_manager,
    cors_allowed_origins=[],
    ping_interval=25,
    ping_timeout=60,
    logger=False,
    engineio_logger=False,
)


# ---------------- CONNECTION ----------------

@sio.event
async def connect(sid, environ, auth):
    if not isinstance(auth, dict):
        return False

    token = auth.get("token")

    if not token:
        return False

    try:
        user_data = _parse_socket_token(token)
    except (JWTError, TypeError, ValueError):
        return False

    await sio.save_session(sid, user_data)

    # Personal room for call notifications
    user_id = int(user_data["user_id"])
    company_id = user_data.get("company_id")
    await sio.enter_room(sid, _user_room(user_id))

    sids = _user_sids.setdefault(user_id, set())
    was_offline = len(sids) == 0
    sids.add(sid)

    if company_id is not None:
        cid = int(company_id)
        await sio.enter_room(sid, _company_room(cid))
        _company_online_users.setdefault(cid, set()).add(user_id)
        if was_offline:
            await sio.emit(
                "user:online",
                {
                    "user_id": user_id,
                    "is_online": True,
                    "timestamp": to_ist_iso(now_ist()),
                },
                room=_company_room(cid),
                skip_sid=sid,
            )

    return True


@sio.event
async def disconnect(sid):
    session = await sio.get_session(sid)
    if not session:
        return

    user_id = int(session["user_id"])
    company_id = session.get("company_id")
    sids = _user_sids.get(user_id)
    if sids is not None:
        sids.discard(sid)
        if not sids:
            _user_sids.pop(user_id, None)
            if company_id is not None:
                cid = int(company_id)
                online_set = _company_online_users.get(cid)
                if online_set is not None:
                    online_set.discard(user_id)
                await sio.emit(
                    "user:offline",
                    {
                        "user_id": user_id,
                        "is_online": False,
                        "timestamp": to_ist_iso(now_ist()),
                    },
                    room=_company_room(cid),
                )
    return


@sio.on("presence:list")
async def get_online_presence(sid, data=None):
    session = await sio.get_session(sid)
    if not session:
        return {"ok": False, "error": "Not authenticated"}
    company_id = session.get("company_id")
    if company_id is None:
        return {"ok": True, "online_user_ids": []}
    return {
        "ok": True,
        "online_user_ids": sorted(_company_online_users.get(int(company_id), set())),
    }


# ---------------- CHAT EVENTS ----------------

@sio.on("chat:join")
async def chat_join(sid, data):
    session = await sio.get_session(sid)

    if not session:
        return {"ok": False, "error": "Not authenticated"}

    if not isinstance(data, dict):
        return {"ok": False, "error": "Invalid request"}

    chat_type = data.get("chat_type")
    chat_id = str(data.get("chat_id", "")).strip()

    if chat_type not in ("group", "private") or not chat_id:
        return {"ok": False, "error": "Invalid chat details"}

    if not _is_chat_member(
        session["user_id"],
        chat_type,
        chat_id,
    ):
        return {
            "ok": False,
            "error": "You are not authorized to access this chat",
        }

    room = _chat_room(chat_type, chat_id)

    await sio.enter_room(sid, room)

    return {"ok": True, "room": room}


@sio.on("chat:typing")
async def chat_typing_socket(sid, data):
    session = await sio.get_session(sid)

    if not session or not isinstance(data, dict):
        return

    chat_type = data.get("chat_type")
    chat_id = str(data.get("chat_id", "")).strip()

    if chat_type not in ("group", "private") or not chat_id:
        return

    if not _is_chat_member(
        session["user_id"],
        chat_type,
        chat_id,
    ):
        return

    room = _chat_room(chat_type, chat_id)

    await sio.emit(
        "chat:typing",
        {
            "user_id": session["user_id"],
            "chat_type": chat_type,
            "chat_id": chat_id,
            "is_typing": bool(data.get("is_typing")),
        },
        room=room,
        skip_sid=sid,
    )


# ---------------- CHAT EMIT FUNCTIONS ----------------

async def emit_chat_new_message(
    chat_type: str,
    chat_id: str,
    msg: dict,
) -> None:
    room = _chat_room(chat_type, chat_id)
    envelope = {
        "chat_id": chat_id,
        "chat_type": chat_type,
        **msg,
    }
    await sio.emit("chat:new_message", envelope, room=room)


async def emit_chat_user_notification(
    recipient_ids: list[int],
    notification_payload: dict,
) -> None:
    """Deliver background incoming message notifications directly to each recipient's personal user room."""
    unique_ids = sorted({int(uid) for uid in recipient_ids if uid is not None})
    if not unique_ids:
        return
    await asyncio.gather(
        *(
            sio.emit(
                "chat:notification",
                notification_payload,
                room=_user_room(uid),
            )
            for uid in unique_ids
        ),
        return_exceptions=True,
    )


async def emit_chat_typing(
    chat_type: str,
    chat_id: str,
    user_id: int,
    is_typing: bool,
) -> None:
    room = _chat_room(chat_type, chat_id)

    await sio.emit(
        "chat:typing",
        {
            "user_id": user_id,
            "chat_type": chat_type,
            "chat_id": chat_id,
            "is_typing": is_typing,
        },
        room=room,
    )


async def emit_chat_read_receipt(
    chat_type: str,
    chat_id: str,
    msg_id: str,
    read_by: list,
) -> None:
    room = _chat_room(chat_type, chat_id)

    await sio.emit(
        "chat:read_receipt",
        {
            "msg_id": msg_id,
            "read_by": read_by,
        },
        room=room,
    )


async def emit_chat_message_edited(
    chat_type: str,
    chat_id: str,
    msg_id: str,
    content: str,
) -> None:
    room = _chat_room(chat_type, chat_id)

    await sio.emit(
        "chat:message_edited",
        {
            "id": msg_id,
            "content": content,
        },
        room=room,
    )


async def emit_chat_message_deleted(
    chat_type: str,
    chat_id: str,
    msg_id: str,
) -> None:
    room = _chat_room(chat_type, chat_id)

    await sio.emit(
        "chat:message_deleted",
        {"id": msg_id},
        room=room,
    )


# ---------------- CALL EVENTS ----------------

async def emit_incoming_call(
    user_id: int,
    call_data: dict,
) -> None:
    await sio.emit(
        "call:incoming",
        call_data,
        room=_user_room(user_id),
    )


async def emit_call_event(
    user_id: int,
    event: str,
    call_data: dict,
) -> None:
    await sio.emit(
        event,
        call_data,
        room=_user_room(user_id),
    )


# ---------------- ASGI APPLICATION ----------------

socket_app = socketio.ASGIApp(
    sio,
    socketio_path="socket.io",
)
