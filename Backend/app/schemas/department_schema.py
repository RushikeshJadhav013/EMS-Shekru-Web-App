from pydantic import BaseModel, Field, field_validator
from typing import Optional
from datetime import datetime
from app.utils.timezone import ISTDateTime


def _require_non_blank_text(value: str, field_label: str) -> str:
    """Trim whitespace and reject empty values for mandatory text fields."""
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{field_label} is required and cannot be empty")
    return cleaned


class DepartmentBase(BaseModel):
    name: str
    code: str
    manager_id: Optional[int] = None
    description: Optional[str] = None
    status: str = "active"
    employee_count: Optional[int] = None
    location: Optional[str] = None


class DepartmentCreate(DepartmentBase):
    name: str = Field(..., min_length=1, max_length=255)
    code: str = Field(..., min_length=1, max_length=50)

    @field_validator("name")
    @classmethod
    def validate_name(cls, v: str) -> str:
        return _require_non_blank_text(v, "Department name")

    @field_validator("code")
    @classmethod
    def validate_code(cls, v: str) -> str:
        return _require_non_blank_text(v, "Department code")


class DepartmentUpdate(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=255)
    code: Optional[str] = Field(None, min_length=1, max_length=50)
    manager_id: Optional[int] = None
    description: Optional[str] = None
    # status: Optional[str] = None
    employee_count: Optional[int] = None
    location: Optional[str] = None

    @field_validator("name")
    @classmethod
    def validate_name(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        return _require_non_blank_text(v, "Department name")

    @field_validator("code")
    @classmethod
    def validate_code(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        return _require_non_blank_text(v, "Department code")


class DepartmentStatusUpdate(BaseModel):
    status: str


class DepartmentOut(DepartmentBase):
    id: int
    company_id: int
    created_at: Optional[ISTDateTime] = None
    updated_at: Optional[ISTDateTime] = None

    model_config = {"from_attributes": True}


