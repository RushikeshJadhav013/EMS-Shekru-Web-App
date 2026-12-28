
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
    is_sharing: bool
    message: str
