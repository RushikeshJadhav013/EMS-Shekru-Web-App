
from datetime import datetime
from typing import List, Literal, Optional

from pydantic import BaseModel, Field, ConfigDict


class CallStartRequest(BaseModel):
    chat_id: str
    call_type: Literal["audio", "video"]
    participant_ids: List[int] = Field(..., min_length=1)


class CallParticipantResponse(BaseModel):
    user_id: int
    status: str
    joined_at: Optional[datetime] = None
    left_at: Optional[datetime] = None

    model_config = ConfigDict(from_attributes=True)


class CallResponse(BaseModel):
    call_id: int
    chat_id: str
    initiated_by: int
    call_type: str
    status: str
    room_name: str
    started_at: Optional[datetime] = None
    ended_at: Optional[datetime] = None
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class CallTokenResponse(BaseModel):
    call_id: int
    room_name: str
    livekit_url: str
    token: str
