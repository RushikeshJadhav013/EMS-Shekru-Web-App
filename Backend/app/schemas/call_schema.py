
from datetime import datetime
from typing import List, Literal, Optional

from pydantic import BaseModel, Field, ConfigDict
from app.utils.timezone import ISTDateTime


class CallStartRequest(BaseModel):
    chat_id: str
    call_type: Literal["audio", "video"]
    participant_ids: List[int] = Field(..., min_length=1)


class CallParticipantResponse(BaseModel):
    user_id: int
    status: str
    joined_at: Optional[ISTDateTime] = None
    left_at: Optional[ISTDateTime] = None

    model_config = ConfigDict(from_attributes=True)


class CallResponse(BaseModel):
    call_id: int
    chat_id: str
    initiated_by: int
    call_type: str
    status: str
    room_name: str
    started_at: Optional[ISTDateTime] = None
    connected_at: Optional[ISTDateTime] = None
    ended_at: Optional[ISTDateTime] = None
    created_at: ISTDateTime

    model_config = ConfigDict(from_attributes=True)


class CallTokenResponse(BaseModel):
    call_id: int
    room_name: str
    livekit_url: str
    token: str
    connected_at: Optional[ISTDateTime] = None


class CallHistoryParticipantOut(BaseModel):
    user_id: int
    name: str
    profile_photo: Optional[str] = None
    status: str


class CallHistoryDeleteRequest(BaseModel):
    call_ids: Optional[List[int]] = None


class ScreenShareResponse(BaseModel):
    call_id: int
    presenter_user_id: Optional[int] = None
    lock_generation: int = 0
    is_sharing: bool
    message: str


class ActiveCallInfoOut(BaseModel):
    call_id: int
    chat_id: str
    chat_type: Optional[str] = None
    group_name: Optional[str] = None
    call_type: str
    call_status: str
    room_name: str
    initiated_by: int
    initiator_name: Optional[str] = None
    is_creator: bool
    participant_status: str
    can_rejoin: bool
    can_auto_rejoin: bool
    is_intentional_leave: bool
    presenter_user_id: Optional[int] = None
    lock_generation: int = 0
    started_at: Optional[ISTDateTime] = None
    connected_at: Optional[ISTDateTime] = None
    created_at: ISTDateTime


class ActiveCallResponse(BaseModel):
    has_active_call: bool
    call: Optional[ActiveCallInfoOut] = None


class ParticipantMuteResponse(BaseModel):
    call_id: int
    target_user_id: int
    muted: bool = True
    already_muted: bool = False
    track_source: str = "microphone"


class MuteAllResponse(BaseModel):
    call_id: int
    muted_user_ids: List[int] = Field(default_factory=list)
    skipped_user_ids: List[int] = Field(default_factory=list)
    failed_user_ids: List[int] = Field(default_factory=list)
