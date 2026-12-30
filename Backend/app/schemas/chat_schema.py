from pydantic import BaseModel, Field, constr, field_validator
from typing import List, Optional
from datetime import datetime
from app.utils.timezone import ISTDateTime

class ChatUserSchema(BaseModel):
    user_id: int
    name: str
    role: str
    profile_photo: Optional[str] = None


class GroupChatMemberOut(BaseModel):
    """Group member with display fields for chat UI (any group member may view)."""
    user_id: int
    name: str
    role: str
    group_role: str
    joined_at: Optional[ISTDateTime] = None
    profile_photo: Optional[str] = None

    @field_validator("role", "group_role", mode="before")
    @classmethod
    def _coerce_role(cls, v):
        if hasattr(v, "value"):
            return v.value
        return str(v)


class MessageSchema(BaseModel):
    id: str
    message_id: Optional[str] = None
    sender_id: int
    content: str
    timestamp: float
    timestamp_ist: Optional[str] = None
    read_by: Optional[List[int]] = []
    # Display-only: message time in IST (HH:MM:SS)
    time_ist: Optional[str] = None
    message_type: str = "text"
    is_system_message: bool = False
    is_editable: bool = True
    # Optional attachment metadata for documents shared in chat
    file_url: Optional[str] = None
    file_name: Optional[str] = None
    file_type: Optional[str] = None
    file_size: Optional[int] = None
    # Structured call log metadata (present when message_type == "call_log")
    call_id: Optional[int] = None
    call_type: Optional[str] = None
    call_mode: Optional[str] = None
    call_status: Optional[str] = None
    participant_status: Optional[str] = None
    initiator_name: Optional[str] = None
    duration_seconds: Optional[int] = None
    started_at: Optional[str] = None
    connected_at: Optional[str] = None
    ended_at: Optional[str] = None
    can_rejoin: Optional[bool] = None

class CreateMessagePayload(BaseModel):
    content: constr(strip_whitespace=True, min_length=1)
    message_type: Optional[str] = None
    is_system_message: Optional[bool] = None
    call_id: Optional[int] = None

class EditMessagePayload(BaseModel):
    content: constr(strip_whitespace=True, min_length=1)

class CreateGroupPayload(BaseModel):
    name: constr(strip_whitespace=True, min_length=1)
    member_ids: List[int]

class AddRemoveMemberPayload(BaseModel):
    user_id: int

class BulkMembersPayload(BaseModel):
    user_ids: List[int]

class TypingStatusPayload(BaseModel):
    is_typing: bool


class ChatMemberSchema(BaseModel):
    user_id: int
    role: str
    joined_at: Optional[ISTDateTime] = None
    display_name: Optional[str] = None
    profile_photo: Optional[str] = None

    @field_validator("role", mode="before")
    @classmethod
    def _coerce_role(cls, v):
        if hasattr(v, "value"):
            return v.value
        return str(v)

    class Config:
        from_attributes = True

class ChatSessionSchema(BaseModel):
    chat_id: str
    chat_type: str
    name: Optional[str] = None
    created_by_id: Optional[int] = None
    created_at: Optional[ISTDateTime] = None
    member_count: Optional[int] = None
    last_message_at: Optional[ISTDateTime] = None
    members: List[ChatMemberSchema] = Field(default_factory=list)

    class Config:
        from_attributes = True

class ChangeGroupNamePayload(BaseModel):
    name: constr(strip_whitespace=True, min_length=1)


class ChatNotificationOut(BaseModel):
    notification_id: int
    user_id: int
    chat_id: str
    msg_id: Optional[str] = None
    sender_id: Optional[int] = None
    notification_type: str
    title: str
    message: str
    is_read: bool
    created_at: ISTDateTime

    class Config:
        from_attributes = True
